"""Reconstruct signal predictions and finite publisher timing from portable raw evidence."""
# Exact numeric types distinguish JSON booleans from protocol counters and scores.
# pylint: disable=unidiomatic-typecheck

from dataclasses import asdict, dataclass
import math

from applications.signal_classification.src import protocol
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.knative_image_classification import measurements as timing


@dataclass(frozen=True)
class References:
    """Checksum-admitted offline predictions, separate from measured completions."""

    fixture: protocol.Fixture
    rows: tuple
    payload: bytes


def load_references(path, sha256):
    """Verify explicit external bytes and every offline score/class before extracting runs."""
    fixture = protocol.load_fixture(path, sha256)
    payload = protocol.verified_file(path, sha256, 1024**2)
    document = protocol.decode_json(payload, 1024**2)
    rows = tuple(document["fixture"])
    for row in rows:
        probability = row.get("probability")
        protocol.require(type(probability) in (int, float) and math.isfinite(probability)
            and 0 <= probability <= 1 and type(row.get("predicted_label")) is int
            and row["predicted_label"] == int(probability >= .5),
            "Invalid offline reference score or class")
    return References(fixture, rows, payload)


def _same(row, expected):
    # JSON true must never impersonate integer one or a protocol version/count.
    for key, value in expected.items():
        actual = row.get(key)
        if type(value) in (int, bool):
            valid = type(actual) is type(value) and actual == value
        elif type(value) is float:
            valid = type(actual) in (int, float) and actual == value
        else:
            valid = actual == value
        protocol.require(valid, "Publisher field differs: " + key)


def _integer(value):
    protocol.require(type(value) is int and 0 <= value < 2**63,
                     "Expected a bounded nonnegative publisher integer")
    return value


def extract(raw, *, references, run_id, publisher_id, count, frequency_hz, route, host_header):
    """Verify exact ordered identities, model agreement, dataset accuracy and local clocks."""
    # Keep the full evidence accounting visible at the workload boundary.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    protocol.require(type(count) is int and 1 <= count <= 10000
        and type(frequency_hz) in (int, float) and math.isfinite(frequency_hz)
        and .1 <= frequency_hz <= 1000, "Invalid finite publisher expectations")
    protocol.require(type(raw) is bytes and len(raw) <= 32 * 1024**2,
                     "Publisher evidence exceeds its byte bound")
    rows = [protocol.decode_json(line, 65536) for line in raw.splitlines()]
    protocol.require(len(rows) == 2 * count + 2, "Incomplete publisher evidence")
    for row in rows:
        _same(row, {"schema_version": 1})
    fixture = references.fixture
    scope = {"run_id": run_id, "publisher_id": publisher_id,
             "reference_sha256": fixture.reference_sha256}
    start, summary = rows[0], rows[-1]
    _same(start, {**scope, "kind": "start", "input_set": "r06-tomato-v1",
        "requested": count, "model_sha256": fixture.model_sha256,
        "frequency_hz": float(frequency_hz), "route": route, "host_header": host_header,
        "connection_policy":
            "one fresh HTTP connection and one in-flight request per invocation",
        "request_deadline_seconds": 30})
    started = _integer(start["started_ns"])
    _integer(start["wall_start_ns"])
    numerator, denominator = float(frequency_hz).as_integer_ratio()
    previous_end, correct = started, 0
    round_trips, durations = [], []
    for sequence in range(count):
        attempt, completion = rows[1 + sequence * 2:3 + sequence * 2]
        sample = fixture.samples[sequence % len(fixture.samples)]
        reference = references.rows[sequence % len(fixture.samples)]
        identity = protocol.Identity(f"{run_id}:{publisher_id}:{sequence}", sample.sample_id,
                                     fixture.model_sha256, sample.tensor_sha256)
        scheduled = started + sequence * 1000000000 * denominator // numerator
        expected = {**scope, **asdict(identity), "sequence": sequence,
                    "scheduled_start_ns": scheduled}
        _same(attempt, {**expected, "kind": "attempt"})
        _same(completion, {**expected, "kind": "completion", "reference_agrees": True})
        response = {"schema_version": 1, **asdict(identity), **{key: completion[key]
            for key in ("probability", "probability_f32le", "predicted_label",
                        "service_duration_ns")}}
        result = protocol.decode_response(canonical_json(response),
                                          protocol.Request(identity, b""), fixture)
        protocol.compare_reference(result, reference)
        agrees = result.predicted_label == reference["dataset_label"]
        _same(completion, {"dataset_label_correct": agrees})
        correct += agrees
        # The clocks are endpoint-local; no cross-host one-way latency is inferred.
        admitted = _integer(attempt["admitted_ns"])
        actual, end, interval, lag = (_integer(completion[key]) for key in
            ("actual_start_ns", "completed_ns", "round_trip_ns", "schedule_lag_ns"))
        protocol.require(previous_end <= admitted <= actual <= end and admitted >= scheduled
            and interval == end - actual and lag == max(0, actual - scheduled),
            "Inconsistent publisher timing or single-flight sequence")
        previous_end = end
        round_trips.append(interval)
        durations.append(result.service_duration_ns)
    _same(summary, {**scope, "kind": "summary", "requested": count, "attempted": count,
        "matched": count, "reference_agreement": count, "dataset_label_correct": correct})
    elapsed = _integer(summary["elapsed_ns"])
    protocol.require(elapsed > 0 and elapsed >= previous_end - started,
                     "Inconsistent publisher elapsed interval")
    for key, wanted in (("achieved_rate_hz", count * 1000000000 / elapsed),
                        ("invocation_dataset_label_accuracy", correct / count)):
        value = summary[key]
        protocol.require(type(value) in (int, float) and math.isfinite(value)
            and math.isclose(value, wanted, rel_tol=1e-12, abs_tol=1e-12),
            "Inconsistent publisher rate or accuracy")
    return {"matched": count, "attempted": count, "reference_agreement": count,
        "dataset_label_correct": correct, "invocation_dataset_label_accuracy": correct / count,
        "elapsed_ns": elapsed, "achieved_rate_hz": summary["achieved_rate_hz"],
        "round_trip_ns": round_trips, "service_duration_ns": durations}


def combine(publishers, *, endpoint_ids, count, controller_elapsed_ns):
    """Combine invocation counts without confusing offline agreement with label accuracy."""
    counts, metrics = timing.combine(publishers, endpoint_ids=endpoint_ids, count=count,
                                     controller_elapsed_ns=controller_elapsed_ns)
    counts.update(reference_agreement=0, dataset_label_correct=0)
    for vm_id in endpoint_ids:
        measured = publishers[vm_id]
        agreement, correct = (measured[key] for key in
                              ("reference_agreement", "dataset_label_correct"))
        protocol.require(type(agreement) is int and agreement == count
            and type(correct) is int and 0 <= correct <= count,
            "Invalid signal publisher counts")
        for key in ("reference_agreement", "dataset_label_correct"):
            counts[key] += measured[key]
            counts[f"publisher-{vm_id}.{key}"] = measured[key]
        metrics[f"publisher-{vm_id}.invocation_dataset_label_accuracy"] = correct / count
    metrics["invocation_dataset_label_accuracy"] = (
        counts["dataset_label_correct"] / counts["matched"])
    return counts, metrics
