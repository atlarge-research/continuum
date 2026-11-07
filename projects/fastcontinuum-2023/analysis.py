"""Offline FAST catalog and marginal analysis; never launches a benchmark."""
# Exact numeric types intentionally exclude JSON/Python booleans from measurements.
# pylint: disable=unidiomatic-typecheck

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import statistics

from modules.benchmarks.image_classification.measurements import extract
from modules.benchmarks.result_bundle import load_result_bundle


POLICY = "equal-weight component means; equal-weight run means; population std ddof=0"
METRICS = {"service_ms": "service", "queue_ms": "queue_wait",
           "rtt_ms": "source_stamp_reply", "one_way_ms": "one_way",
           "preparation_ms": "preparation", "payload_bytes": "payload"}


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON key: {key}")
        value[key] = item
    return value


def read_json(raw):
    """Reject duplicate keys and nonfinite constants before trusting a receipt."""
    def reject(value):
        raise ValueError(f"Nonfinite JSON constant: {value}")
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=reject)


def digest(raw):
    """Return the raw hexadecimal SHA-256 convention used by producer receipts."""
    return hashlib.sha256(raw).hexdigest()


def catalog():
    """Load the checked-in source catalog, which confers no runtime authority."""
    return read_json(Path(__file__).with_name("cases.json").read_bytes())


def _number(value, *, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
        or value < 0 or (positive and value == 0)):
        raise ValueError("Expected finite nonnegative number (positive where required)")
    return value


def summarize(values, *, worker=False):
    """Historical marginal trim; worker values round ns to ms before sorting."""
    values = [_number(value) for value in values]
    ordered = sorted(round(value / 1e6, 4) if worker else value for value in values)
    retained = ordered[len(ordered) * 5 // 100:len(ordered) * 90 // 100]
    if not retained:
        raise ValueError("Incomplete series: empty historical trim")
    return {"raw_count": len(values), "retained_count": len(retained),
            "mean": statistics.mean(retained), "std_ddof0": statistics.pstdev(retained)}


def historical_residual(one_way_ms, service_ms, rtt_ms, preparation_ms):
    """Retain the old integer residuals without mislabelling a direct queue."""
    arrival, service, reply, preparation = map(
        _number, (one_way_ms, service_ms, rtt_ms, preparation_ms))
    reverse = reply - preparation - service - arrival
    return {"derived_queue_residual_ms": int(arrival - reverse),
            "derived_communication_residual_ms": int(2 * reverse),
            "qualification": "historical-derived unpaired independent minima; may be negative"}


def load_percent(service_ms, processes, frequency, publishers):
    """Demand / wall-service capacity estimate; neither CPU use nor achieved rate."""
    service_ms = _number(service_ms, positive=True)
    if (type(processes) is not int or processes < 1
        or type(publishers) is not int or publishers < 1):
        raise ValueError("Process and publisher counts must be positive integers")
    return 100 * _number(frequency, positive=True) * publishers / (
        1000 / service_ms * processes)


def aggregate_runs(runs, expected):
    """Run identities, not endpoint samples, define independent repetitions."""
    if type(expected) is not int or expected < 1 or len(runs) != expected:
        raise ValueError("Incomplete repetition group")
    identities = [identity for identity, _ in runs]
    if any(not isinstance(identity, str) or not identity for identity in identities):
        raise ValueError("Missing run identity")
    if len(set(identities)) != len(identities):
        raise ValueError("Duplicate run identity")
    values = [_number(value) for _, value in runs]
    return {"runs": expected, "mean": statistics.mean(values),
            "std_ddof0": statistics.pstdev(values)}


def read_measurements(directory):
    """Re-extract exact native bytes after the existing portable loader verifies them."""
    directory = Path(directory)
    result = load_result_bundle(directory)
    if not result["acceptance"]["passed"]:
        raise ValueError("Failed or incomplete result bundle")
    if result["deployment_teardown"]["status"] != "succeeded":
        raise ValueError("Deployment teardown is incomplete")
    artifacts = result["artifacts"]

    def artifact(role):
        return (directory / artifacts[role]["path"]).read_bytes()

    metadata = read_json(artifact("measurement.json"))
    components = []
    images = {(image["role"], image["vm_id"]): image for image in result["observed_images"]}
    for name, binding in metadata["components"].items():
        image = images[(binding["role"], binding["vm_id"])]
        if binding["image"] != image or binding["component"] != name:
            raise ValueError("Measurement native image binding differs")
        path = binding["artifact"]
        if path not in {record["path"] for record in artifacts.values()}:
            raise ValueError("Measurement native artifact is outside the result")
        components.append({key: binding[key] for key in
                           ("role", "vm_id", "container_id", "image", "artifact")})
        components[-1].update(raw=(directory / path).read_bytes(), format=binding["native_format"])
    if set(images) != {(c["role"], c["vm_id"]) for c in components}:
        raise ValueError("Native components do not cover observed images")
    samples, regenerated, _ = extract(
        components, metadata["expected_component_counts"],
        configured_demand=metadata["configured_demand"])
    if regenerated != metadata or samples != artifact("samples.csv"):
        raise ValueError("Parsed measurements differ from exact native re-extraction")
    return result, metadata, list(csv.DictReader(io.StringIO(samples.decode("utf-8"))))


def metric_values(metadata, rows, metric, *, clock_evidence=None):
    """Independent component means, with availability evaluated per metric."""
    if metric not in METRICS:
        raise ValueError(f"Unknown metric: {metric}")
    if metric == "one_way_ms" and not clock_evidence:
        raise ValueError("One-way data require bound cross-host clock evidence")
    label = METRICS[metric]
    names = [name for name in metadata["series"] if name.endswith("." + label)]
    if not names or any(not metadata["series"][name]["complete"] for name in names):
        raise ValueError(f"Metric incomplete: {metric}")
    values = []
    for name in names:
        component = name[:-(len(label) + 1)]
        selected = [row for row in rows if row["component"] == component
                    and row["metric"] == label
                    and row["retained_by_historical_trim"] == "True"]
        if not selected:
            raise ValueError(f"Metric incomplete: {name}")
        key = "historical_value" if label in {"service", "one_way"} else "raw_value"
        mean = statistics.mean(_number(float(row[key])) for row in selected)
        if label not in {"service", "one_way", "payload"}:
            mean /= 1e6
        values.append(mean)
    return values


def _contained(root, relative):
    path = Path(relative)
    if (not isinstance(relative, str) or path.is_absolute() or ".." in path.parts
        or not path.parts or path.as_posix() != relative):
        raise ValueError("Selected path must be relative and contained")
    current = Path(root).absolute()
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Selected path symlinks are forbidden")
    return current


def pinned_json(root, reference):
    """A selection pins every external receipt; paths must be regular, never links."""
    current = _contained(root, reference["path"])
    if not current.is_file():
        raise ValueError("Receipt is not a regular file")
    raw = current.read_bytes()
    if digest(raw) != reference["sha256"]:
        raise ValueError("Receipt SHA-256 differs")
    return read_json(raw)


def producer_binding(root, references, observed_images):
    """Bind existing producer receipts to every actual image leaf/config."""
    # Receipt admission is one conjunctive identity check, not fallback alternatives.
    # pylint: disable=too-many-boolean-expressions
    if set(references) != {image["role"] for image in observed_images}:
        raise ValueError("Missing producer source/model/data receipt")
    for role, reference in references.items():
        expected = pinned_json(root, reference["expected"])
        observed = pinned_json(root, reference["observed"])
        if (expected["kind"] != "ContinuumClassificationBuildInputs"
            or observed["kind"] != "ContinuumClassificationBuildObservation"
            or expected["schema_version"] != 1 or observed["schema_version"] != 1
            or expected["role"] != role or observed["role"] != role
            or expected["platform"] != "linux/amd64"
            or observed["status"] != "observed"
            or observed["expected_sha256"] != reference["expected"]["sha256"]
            or expected["producer_git"]["revision"] != reference["producer_revision"]
            or expected["files"] != reference["files"]):
            raise ValueError("Producer source/model/data receipt differs")
        names = set(expected["files"])
        required = ({f"src/images/ILSVRC2012_val_{i:08d}.JPEG" for i in range(1, 61)}
                    if role == "publisher" else {"src/model.tflite", "src/labels.txt"})
        if not required <= names or f"src/{role}.py" not in names:
            raise ValueError("Producer model/data/source inventory is incomplete")
        for image in (image for image in observed_images if image["role"] == role):
            if any(observed["image"][key] != image[key]
                   for key in ("manifest_digest", "config_digest")):
                raise ValueError("Producer image differs from observed leaf/config")


def _run(root, selection, protocol, metrics, case):
    # Every independent field must agree with source and native observation counts.
    # pylint: disable=too-many-boolean-expressions
    directory = _contained(root, selection["directory"])
    if digest((directory / "result.json").read_bytes()) != selection["result_sha256"]:
        raise ValueError("Selected result SHA-256 differs")
    result, metadata, rows = read_measurements(directory)
    if result["run_id"] != selection["run_id"]:
        raise ValueError("Selected run identity differs")
    evidence = pinned_json(root, selection["evidence"])
    if (evidence["run_id"] != result["run_id"]
        or evidence["result_sha256"] != selection["result_sha256"]
        or evidence["lock_sha256"] != result["lock_sha256"]
        or evidence["protocol"] != protocol):
        raise ValueError("Case/protocol/run/lock evidence differs")
    for key in ("resolved_inputs", "placements", "observed_images"):
        if result[key] != protocol[key]:
            raise ValueError(f"Selected protocol differs: {key}")
    expected = metadata["expected_component_counts"]
    if expected != protocol["expected_component_counts"]:
        raise ValueError("Count protocol differs")
    demand = metadata["configured_demand"]
    if demand != protocol["configured_demand"] or demand is None:
        raise ValueError("Nominal demand protocol unavailable or differs")
    frequency = demand["frequency_hz_per_publisher"]
    duration = demand["duration_seconds"]
    publishers = [image for image in result["observed_images"] if image["role"] == "publisher"]
    workers = [image for image in result["observed_images"] if image["role"] == "subscriber"]
    if (type(frequency) is not int or frequency < 1
        or type(duration) is not int or duration < 1
        or demand["publisher_count"] != len(publishers)
        or frequency != case["target"]["frequency_hz"]
        or len(publishers) != case["target"]["publishers"]
        or len(workers) != case["target"]["workers"]
        or result["resolved_inputs"].get("frequency") != frequency
        or result["resolved_inputs"].get("duration") != duration):
        raise ValueError("Source case topology/frequency/duration differs")
    count = frequency * duration
    exact_counts = {"subscriber": count * len(publishers),
                    **{f"publisher.{image['vm_id']}": count for image in publishers}}
    if expected != exact_counts:
        raise ValueError("Native count expectations differ from nominal demand/duration")
    if (result["counts"].get("subscriber.processed") != count * len(publishers)
        or any(result["counts"].get(f"publisher.{image['vm_id']}.{direction}") != count
               for image in publishers for direction in ("sent", "received"))):
        raise ValueError("Functional completion counts differ")
    producer_binding(root, selection["producers"], result["observed_images"])
    values, unavailable = {}, {}
    for metric in metrics:
        try:
            # No current procedure receipt establishes appropriate cross-host clocks.
            # A new physical admission contract is required before accepting one-way data.
            if metric == "load_percent":
                service = statistics.mean(metric_values(metadata, rows, "service_ms"))
                values[metric] = load_percent(
                    service, protocol["worker_processes"], demand["frequency_hz_per_publisher"],
                    demand["publisher_count"])
            else:
                values[metric] = statistics.mean(metric_values(metadata, rows, metric))
        except ValueError as exc:
            unavailable[metric] = str(exc)
    return {"metrics": values, "unavailable": unavailable, "series": metadata["series"],
            "recorder_windows": {name: binding["recorder_windows"]
                                 for name, binding in metadata["components"].items()
                                 if "recorder_windows" in binding},
            "limitations": metadata["limitations"]}


def analyze(selection, root, *, case_catalog=None):
    """Account for every case; never turn missing or unsupported data into zero."""
    case_catalog = catalog() if case_catalog is None else case_catalog
    known = {case["case"]: case for case in case_catalog["cases"]}
    if selection["schema_version"] != 1:
        raise ValueError("Unknown selection schema")
    if set(selection["cases"]) - set(known):
        raise ValueError("Unknown selected cases")
    report = {"schema_version": 1, "study": case_catalog["study"], "policy": POLICY,
              "catalog_sha256": digest(json.dumps(case_catalog, sort_keys=True).encode()),
              "cases": []}
    seen = set()
    for identity, case in known.items():
        record = {"case": identity, "figure": case["figure"], "status": "missing",
                  "reasons": ["case_not_selected"], "metrics": {}}
        report["cases"].append(record)
        if identity not in selection["cases"]:
            continue
        chosen = selection["cases"][identity]
        record.update(status="incomplete", reasons=[])
        try:
            protocol = chosen["protocol"]
            canonical = json.dumps(protocol, sort_keys=True, separators=(",", ":")).encode()
            if digest(canonical) != chosen["protocol_sha256"]:
                raise ValueError("Protocol SHA-256 differs")
            if (protocol["case"] != identity
                or protocol["source_sha256"] != case["current_source_SHA256"]
                or protocol["decisions"] != case["required_decisions"]):
                raise ValueError("Case/source/explicit override policy differs")
            repetitions = chosen["repetitions"]
            if case.get("published_runs", repetitions) != repetitions:
                raise ValueError("Published repetition count differs")
            runs = chosen["runs"]
            aggregate_runs([(run["run_id"], 0) for run in runs], repetitions)
            ids = {run["run_id"] for run in runs}
            if ids & seen:
                raise ValueError("Duplicate run identity across cases")
            seen.update(ids)
            metrics = chosen["metrics"]
            if (not metrics or len(set(metrics)) != len(metrics)
                or set(metrics) - (set(METRICS) | {"load_percent"})):
                raise ValueError("Unknown, missing or duplicate selected metrics")
            values = [(run["run_id"], _run(root, run, protocol, metrics, case)) for run in runs]
            record["selected_runs"] = [{key: run[key] for key in
                                        ("run_id", "directory", "result_sha256", "evidence")}
                                       for run in runs]
            record["protocol_sha256"] = chosen["protocol_sha256"]
            record["native_series"] = {run_id: value["series"] for run_id, value in values}
            record["recorder_windows"] = {run_id: value["recorder_windows"]
                                          for run_id, value in values}
            record["unavailable_metrics"] = {
                metric: [run_id for run_id, value in values if metric in value["unavailable"]]
                for metric in metrics if any(metric in value["unavailable"] for _, value in values)}
            record["metric_unavailable_reasons"] = {
                run_id: value["unavailable"] for run_id, value in values if value["unavailable"]}
            record["metrics"] = {
                metric: aggregate_runs([(run_id, value["metrics"][metric])
                                        for run_id, value in values], repetitions)
                for metric in metrics if metric not in record["unavailable_metrics"]}
            record["observations_complete"] = not record["unavailable_metrics"]
            if record["unavailable_metrics"]:
                record["reasons"].append("selected_metrics_incomplete")
            # The current procedure does not qualify these entire paper cases.
            # Unreviewed opaque external proofs cannot override this catalog gate.
            if not case["runtime_ready"]:
                record["reasons"].append(
                    "whole_case_backend_and_effective_policy_qualification_held")
            elif record["observations_complete"]:
                record["status"] = "complete"
        except (ValueError, KeyError, TypeError, OSError) as exc:
            record["reasons"].append(str(exc))
    return report


def main(argv=None, *, case_catalog=None):
    """Write an offline completeness report; no benchmark or package side effects."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    selected = read_json(args.selection.read_bytes())
    report = analyze(selected, args.selection.parent, case_catalog=case_catalog)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return 0 if all(case["status"] == "complete" for case in report["cases"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
