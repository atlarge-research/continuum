"""Validate every finite HTTP publisher outcome before publishing portable metrics."""

from dataclasses import asdict
import json
import math

from application.image_classification.src import knative_protocol as protocol
from input.configuration.runtime_receipt import canonical_json


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate publisher evidence field")
        result[key] = value
    return result


def _nonfinite(_value):
    raise ValueError("Nonfinite publisher evidence value")


def _integer(value):
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 2**63:
        raise ValueError("Expected a bounded nonnegative publisher integer")
    return value


def extract(raw, *, fixture, run_id, publisher_id, count, frequency_hz, route, host_header):
    """Count exact single-flight completions with independent local timing intervals."""
    # Keep the individual timing/identity fields visible for independent validation.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    if not isinstance(raw, bytes) or len(raw) > 32 * 1024**2:
        raise ValueError("Publisher evidence exceeds its byte bound")
    rows = [json.loads(line, object_pairs_hook=_unique, parse_constant=_nonfinite)
            for line in raw.decode("utf-8").splitlines()]
    if (len(rows) != 2 * count + 2
        or any(not isinstance(row, dict) or not isinstance(row.get("schema_version"), int)
               or isinstance(row.get("schema_version"), bool)
               or row["schema_version"] != 1 for row in rows)):
        raise ValueError("Incomplete or unsupported publisher evidence")
    start, summary = rows[0], rows[-1]
    expected_start = {"kind": "start", "run_id": run_id, "publisher_id": publisher_id,
        "input_set": fixture.input_set, "manifest_sha256": fixture.manifest_sha256,
        "requested": count, "frequency_hz": frequency_hz, "route": route,
        "host_header": host_header, "connection_policy": "one fresh HTTP connection per invocation"}
    if any(start.get(key) != value for key, value in expected_start.items()):
        raise ValueError("Publisher start differs from the selected invocation")
    started = _integer(start["started_ns"])
    _integer(start["wall_start_ns"])
    numerator, denominator = float(frequency_hz).as_integer_ratio()
    round_trips, service_durations = [], []
    previous_end = started
    for sequence in range(count):
        attempt, completion = rows[1 + sequence * 2:3 + sequence * 2]
        if attempt.get("kind") != "attempt" or completion.get("kind") != "completion":
            raise ValueError("Publisher attempts/completions are missing, repeated or reordered")
        sample = fixture.samples[sequence % len(fixture.samples)]
        identity = protocol.RequestIdentity(
            run_id, publisher_id, sequence, sample.sample_id,
            fixture.input_set, fixture.manifest_sha256, sample.sha256)
        for row in (attempt, completion):
            if any(row.get(key) != value for key, value in asdict(identity).items()):
                raise ValueError("Publisher completion invocation or fixture identity differs")
            _integer(row["sequence"])
        response_fields = {key: completion[key] for key in
                           ("model_sha256", "labels_sha256", "predictions", "service_duration_ns")}
        response = {**asdict(identity), **response_fields, "schema_version": 1}
        validated = protocol.decode_response(
            canonical_json(response), protocol.ClassificationRequest(identity, b""), fixture)
        scheduled = started + sequence * 1000000000 * denominator // numerator
        if (attempt.get("scheduled_start_ns") != scheduled
            or completion.get("scheduled_start_ns") != scheduled):
            raise ValueError("Publisher offered schedule differs")
        admitted = _integer(attempt["admitted_ns"])
        actual, end = (_integer(completion[key]) for key in ("actual_start_ns", "completed_ns"))
        interval, lag = (_integer(completion[key]) for key in ("round_trip_ns", "schedule_lag_ns"))
        if (not previous_end <= admitted <= actual <= end or admitted < scheduled
            or interval != end - actual
            or lag != max(0, actual - scheduled)):
            raise ValueError("Publisher local timing or single-flight sequence is inconsistent")
        previous_end = end
        round_trips.append(interval)
        service_durations.append(validated.service_duration_ns)
    if any(summary.get(key) != value for key, value in {
        "kind": "summary", "run_id": run_id, "publisher_id": publisher_id,
        "requested": count, "attempted": count, "matched": count,
    }.items()):
        raise ValueError("Publisher summary does not account for every matched invocation")
    for key in ("requested", "attempted", "matched"):
        _integer(summary[key])
    elapsed = _integer(summary["elapsed_ns"])
    achieved = summary["achieved_rate_hz"]
    if (not elapsed or elapsed < previous_end - started
        or isinstance(achieved, bool) or not isinstance(achieved, (int, float))
        or not math.isfinite(achieved)
        or not math.isclose(achieved, count * 1000000000 / elapsed, rel_tol=1e-12, abs_tol=1e-12)):
        raise ValueError("Publisher achieved rate or elapsed interval is inconsistent")
    return {"matched": count, "attempted": count, "elapsed_ns": elapsed,
            "achieved_rate_hz": achieved, "round_trip_ns": round_trips,
            "service_duration_ns": service_durations}


def combine(publishers, *, endpoint_ids, count, controller_elapsed_ns):
    """Keep endpoint rates separate from the enclosing controller-monotonic group window."""
    if (not endpoint_ids or len(endpoint_ids) != len(set(endpoint_ids))
        or set(publishers) != set(endpoint_ids) or not _integer(count)
        or not _integer(controller_elapsed_ns)):
        raise ValueError("Incomplete publisher group or controller interval")
    counts = {"publishers": len(endpoint_ids), "requested": count * len(endpoint_ids),
              "attempted": 0, "matched": 0}
    metrics = {"controller_group_elapsed_ns": controller_elapsed_ns}
    for vm_id in endpoint_ids:
        measured = publishers[vm_id]
        if measured["matched"] != count or measured["attempted"] != count:
            raise ValueError("Incomplete publisher group")
        for key in ("matched", "attempted"):
            counts[key] += measured[key]
            counts[f"publisher-{vm_id}.{key}"] = measured[key]
        for key in ("elapsed_ns", "achieved_rate_hz"):
            metrics[f"publisher-{vm_id}.{key}"] = measured[key]
    for key in ("round_trip_ns", "service_duration_ns"):
        samples = []
        for measured in publishers.values():
            if len(measured[key]) != count:
                raise ValueError("Incomplete publisher timing series")
            samples.extend(measured[key])
        metrics[key + "_mean"] = sum(samples) / len(samples)
        metrics[key + "_max"] = max(samples)
    metrics["controller_group_achieved_rate_hz"] = (
        counts["matched"] * 1000000000 / controller_elapsed_ns)
    return counts, metrics
