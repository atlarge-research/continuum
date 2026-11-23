"""Pure bounded R12 raw consistency analysis, retaining runtime and scientific holds."""
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

FILE_CAP, TOTAL_CAP, LINE_CAP, ROW_CAP = 32, 16 * 1024**2, 1024**2, 100000
OUTPUT_CAP = 16 * 1024**2
MAX_NS = 9223372036854775807
SOURCE_COMMIT = "2e1d6ed1022b660beb5b859fb8d21e327d8e97c7"
PROVENANCE_SHA256 = "40eff6940bb80a16f7f7ebb49ba7700a433a2ce3ca3ad39bb9564d2ea0c255d7"
PLOT_RECOVERY_PROVENANCE_SHA256 = "e158d846357bd72ec5ceebbf4ca9b615f0dc78a299b29a715468d53e5ffd465e"
ARMS = ("crun-wamr", "crun-wasmtime", "crun-wasmer", "crun-wasmedge",
        "shim-wasmtime", "shim-wasmer", "shim-wasmedge", "crun-python", "runc-python")
SHAPE = {"provider": "qemu", "cloud_nodes": 2, "controller_nodes": 1, "worker_nodes": 1,
         "cores_per_VM": 8, "memory_GiB_per_VM": 100, "cloud_quota": "1.0", "cpu_pin": True,
         "Kubernetes": "1.27.0", "deployment": "pod", "containers_per_pod": 1,
         "historical_application_cpu": "0.015", "historical_application_memory": "0.2",
         "historical_sleep_seconds": 60}


def require(condition, message):
    """Reject unsupported input without repairing observations."""
    if not condition:
        raise ValueError(message)


def encode(value):
    """Canonical finite JSON bytes for pure input and output identities."""
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def sha(raw):
    """SHA-256 of supplied raw bytes."""
    return hashlib.sha256(raw).hexdigest()


def digest(value):
    """Check an explicit reference, whose authenticity requires later evidence review."""
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "missing proof digest")
    return value


def integer(value):
    """Require bounded integer nanoseconds or counts, excluding booleans."""
    require(type(value) is int and 0 <= value <= MAX_NS, "invalid integer")
    return value


def load_catalog(value):
    """Validate the exact selected matrix and return an independent plain copy."""
    try:
        require(value["schema_version"] == 1 and value["study"] == "R12"
                and value["project"] == "wasm-memory", "unsupported catalog")
        require(encode(value["shape"]) == encode(SHAPE), "selected shape or CPU pin differs")
        expected = [{"id": f"r12-{arm}-pods{pods:03d}", "arm": arm, "pods": pods}
                    for arm in ARMS for pods in (10, 100, 400)]
        require(encode(value["cases"]) == encode(expected), "exact 27-case matrix required")
        require(
            sha(encode(value["provenance"])) in {
                PROVENANCE_SHA256, PLOT_RECOVERY_PROVENANCE_SHA256,
            },
            "recovered provenance differs",
        )
        require(encode(value["qualification"]) == encode({"qualified": False, "runtime_ready": False,
                                                         "scientific_qualified": False}),
                "catalog qualification")
        return json.loads(encode(value))
    except (KeyError, TypeError) as error:
        raise ValueError("missing catalog contract") from error


def number(text, maximum=None):
    """Parse exact finite nonnegative numeric text without losing its raw representation."""
    require(type(text) is str and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text),
            "unsupported numeric cell")
    value = Decimal(text)
    require(value.is_finite() and value >= 0 and (maximum is None or value <= maximum),
            "numeric cell outside range")
    return value


def memory(text):
    """Convert only an explicit raw Mi/Gi suffix, retaining stripped cells as unknown."""
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(Mi|Gi)", text)
    if match is None:
        number(text)
        return None
    value = number(match[1]) * (1024**2 if match[2] == "Mi" else 1024**3)
    require(value == value.to_integral_value() and value <= MAX_NS, "invalid memory byte value")
    return int(value)


def parse_source(source, worker, remaining_rows):
    """Read one supplied CSV buffer with exact producer headers and preserved rows."""
    raw = source["raw"]
    require(type(raw) is bytes and type(source["bytes"]) is int and source["bytes"] == len(raw)
            and digest(source["sha256"]) == sha(raw), "raw bytes or SHA differs")
    require(source["role"] in ("legacy-kubernetes", "legacy-free"), "unsupported raw role")
    lines = raw.splitlines()
    require(lines and len(lines) - 1 <= remaining_rows, "row cap")
    require(all(len(line) <= LINE_CAP and b'"' not in line and line for line in lines),
            "line cap or unsupported quoted/empty row")
    rows = list(csv.reader([line.decode("utf-8") for line in lines], strict=True))
    header = rows[0]
    require(len(header) == len(set(header)), "duplicate CSV column")
    free = source["role"] == "legacy-free"
    if free:
        require(header == ["timestamp", "cpu-used (%)", "memory-used (%)", "free memory (KB)"],
                "unsupported free header")
    else:
        require(header[0] == "timestamp" and len(header) >= 3 and len(header) % 2 == 1,
                "unsupported Kubernetes header")
        for index in range(1, len(header), 2):
            require(re.fullmatch(r"[A-Za-z0-9_.-]+_cpu", header[index])
                    and header[index + 1] == header[index][:-4] + "_memory",
                    "unpaired node/component columns")
        require(worker + "_memory" in header, "selected worker column missing")
    result, times, holds = [], [], {"producer-sleeps-elapsed"}
    for line, cells in zip(lines[1:], rows[1:]):
        require(len(cells) == len(header) and re.fullmatch("[0-9]+", cells[0]),
                "CSV shape or timestamp differs")
        timestamp = integer(int(cells[0]))
        require(not times or timestamp > times[-1], "nonmonotonic timestamp")
        times.append(timestamp)
        row = {"timestamp_ns": timestamp, "raw": line.decode("utf-8"),
               "raw_sha256": sha(line), "cells": cells}
        if free:
            number(cells[1], 100)
            number(cells[2], 100)
            number(cells[3])
            row["free_memory_bytes"] = None
            holds.add("free-unit-unproved")
        else:
            for index in range(1, len(header), 2):
                number(cells[index])
                converted = memory(cells[index + 1])
                if converted is None:
                    holds.add("legacy-memory-unit-stripped")
                if header[index] == worker + "_cpu":
                    row["worker_memory_bytes"] = converted
            holds.add("legacy-node-metrics-scope-and-baseline-unqualified")
        result.append(row)
    require(result, "missing CSV samples")
    return {"name": source["name"], "role": source["role"], "sha256": sha(raw),
            "bytes": len(raw), "header": header, "rows": result,
            "intervals_ns": [b - a for a, b in zip(times, times[1:])]}, holds


def check_evidence(value, case, catalog):
    """Validate supplied identity consistency while keeping collection authenticity external."""
    require(value["arm"] == case["arm"] and type(value["density"]) is int
            and value["density"] == case["pods"], "case assignment differs")
    require(value["pass"] in ("startup", "memory") and integer(value["repetition"]) > 0,
            "explicit pass and repetition required")
    require(value["source_commit"] == SOURCE_COMMIT and value["cpu_pin"] is True,
            "source or CPU pin differs")
    for key in ("run_id", "worker", "node_uid", "boot_id", "job_uid", "clock_id", "origin_clock_id"):
        require(type(value[key]) is str and value[key] and len(value[key]) <= 512,
                "missing current " + key)
    for key in ("artifact_cohort_sha256", "source_proof_sha256", "runtime_sha256",
                "placement_proof_sha256", "kernel_limits_proof_sha256", "origin_proof_sha256",
                "clock_proof_sha256", "baseline_proof_sha256", "memory_coverage_sha256",
                "concurrency_proof_sha256", "kubernetes_memory_proof_sha256", "free_memory_proof_sha256"):
        digest(value[key])
    require(type(value["library_sha256"]) is list and len(value["library_sha256"]) <= 32,
            "runtime library evidence shape")
    for item in value["library_sha256"]:
        digest(item)
    kind = "python" if case["arm"].endswith("python") else "wasm"
    expected = catalog["provenance"]["workloads"][kind]["leaf_digest"]
    require(value["image_digest"] == expected, "workload identity differs")
    origin = integer(value["origin_ns"])
    start, end = integer(value["window_start_ns"]), integer(value["window_end_ns"])
    require(origin < start < end and value["clock_id"] == value["origin_clock_id"],
            "explicit common clock window required")
    pods = value["pods"]
    require(type(pods) is list and len(pods) == case["pods"], "requested concurrent Pod set missing")
    require(len({p["uid"] for p in pods}) == len(pods)
            and len({p["container_id"] for p in pods}) == len(pods), "duplicate Pod/container")
    owners = set()
    for pod in pods:
        for key in ("uid", "owner_uid", "container_id"):
            require(type(pod[key]) is str and pod[key] and len(pod[key]) <= 512,
                    "missing current Pod/container owner")
        owners.add(pod["owner_uid"])
        require(pod["owner_uid"] == value["job_uid"], "current Job owner differs")
        require(pod["node_uid"] == value["node_uid"] and pod["image_digest"] == expected
                and pod["running"] is True and type(pod["containers"]) is int
                and pod["containers"] == 1 and type(pod["restarts"]) is int
                and pod["restarts"] == 0, "Pod placement/runtime continuity differs")
        require(origin <= integer(pod["application_start_ns"]) <= start,
                "application start outside accepted window")
    require(len(owners) == 1, "conflicting workload owners")


def analyze_run(catalog, case_id, sources, evidence):
    """Return raw observations and finite consistency holds without running any workflow."""
    catalog = load_catalog(catalog)
    case = next((row for row in catalog["cases"] if row["id"] == case_id), None)
    require(case is not None, "unknown selected case")
    result = {"case": case_id, "arm": case["arm"], "pods": case["pods"],
              "qualified": False, "runtime_ready": False, "scientific_qualified": False,
              "analysis_complete": False, "raw_consistent": False, "evidence_consistent": False,
              "synthetic": evidence.get("synthetic") is True, "observations": [], "sources": [],
              "holds": [],
              "pass": evidence.get("pass"), "repetition": evidence.get("repetition"),
              "cohort": {key: evidence.get(key) for key in ("source_commit", "artifact_cohort_sha256",
                         "runtime_sha256", "library_sha256", "image_digest")}}
    holds = set()
    try:
        require(type(sources) is list and 0 < len(sources) <= FILE_CAP
                and len({s["name"] for s in sources}) == len(sources), "file cap or duplicate source")
        total = len(encode(evidence))
        count, roles = 0, set()
        for source in sources:
            require(type(source["name"]) is str and 0 < len(source["name"]) <= 512,
                    "source name outside bound")
            require(type(source["raw"]) is bytes, "raw buffer required")
            total += len(source["raw"])
            require(total <= TOTAL_CAP, "aggregate byte cap")
            observation, found = parse_source(source, evidence.get("worker", ""), ROW_CAP - count)
            count += len(observation["rows"])
            roles.add(source["role"])
            result["observations"].append(observation)
            result["sources"].append({key: observation[key] for key in
                                      ("name", "role", "bytes", "sha256")})
            holds.update(found)
        require(roles == {"legacy-kubernetes", "legacy-free"}, "both memory sources required")
        result["raw_consistent"] = True
    except (ValueError, KeyError, TypeError, UnicodeError, InvalidOperation, csv.Error) as error:
        holds.add("raw: " + str(error))
    try:
        check_evidence(evidence, case, catalog)
        start, end = evidence["window_start_ns"], evidence["window_end_ns"]
        missing = [role for role in ("legacy-kubernetes", "legacy-free")
                   if not any(start <= row["timestamp_ns"] <= end
                              for observation in result["observations"] if observation["role"] == role
                              for row in observation["rows"])]
        require(not missing, "window/source coverage missing for " + ", ".join(missing))
        result["evidence_consistent"] = True
    except (ValueError, KeyError, TypeError) as error:
        holds.add("evidence: " + str(error))
    holds.add("current-collection-authenticity-and-runtime-qualification-open")
    result["holds"] = sorted(holds)
    if len(encode(result)) > OUTPUT_CAP:
        result["observations"] = []
        result["observations_omitted"] = True
        result["holds"].append("annotated-output-cap-inspect-original-supplied-buffers")
        if len(encode(result)) > OUTPUT_CAP:
            return {"case": case_id, "qualified": False, "runtime_ready": False,
                    "scientific_qualified": False, "analysis_complete": False,
                    "observations_omitted": True, "sources": result["sources"],
                    "holds": ["output cap; inspect original supplied buffers"]}
    return result


def analyze_matrix(catalog, runs):
    """Check the complete matrix for one explicit pass/repetition without aggregation."""
    catalog = load_catalog(catalog)
    expected = {row["id"]: row for row in catalog["cases"]}
    if type(runs) is not list or len(runs) > 27:
        return {"missing_cases": sorted(expected), "matrix_consistent": False,
                "qualified": False, "runtime_ready": False, "scientific_qualified": False,
                "holds": ["one finite 27-case pass/repetition required"]}
    holds, seen, by_arm, by_image = [], set(), {}, {}
    common = None
    for run in runs:
        try:
            require(run["case"] in expected and run["case"] not in seen, "duplicate/foreign case")
            seen.add(run["case"])
            case = expected[run["case"]]
            require(run["arm"] == case["arm"] and type(run["pods"]) is int
                    and run["pods"] == case["pods"], "case arm/density differs")
            require(run["evidence_consistent"] is True and run["raw_consistent"] is True,
                    "run consistency held")
            require(run["pass"] in ("startup", "memory") and integer(run["repetition"]) > 0,
                    "pass/repetition missing")
            cohort = run["cohort"]
            group = (cohort["source_commit"], cohort["artifact_cohort_sha256"],
                     run["pass"], run["repetition"])
            common = group if common is None else common
            require(group == common, "mixed cohort/pass/repetition")
            runtime = (cohort["runtime_sha256"], tuple(cohort["library_sha256"]))
            require(by_arm.setdefault(run["arm"], runtime) == runtime, "mixed runtime within arm")
            kind = "python" if run["arm"].endswith("python") else "wasm"
            require(by_image.setdefault(kind, cohort["image_digest"]) == cohort["image_digest"],
                    "mixed workload identities")
        except (ValueError, KeyError, TypeError) as error:
            holds.append(str(error))
    missing = sorted(set(expected) - seen)
    return {"missing_cases": missing, "matrix_consistent": not holds and not missing,
            "run_holds": [{"case": run.get("case"), "holds": run.get("holds", [])}
                          for run in runs],
            "holds": holds, "qualified": False, "runtime_ready": False,
            "scientific_qualified": False,
            "scope": "Internal supplied-input matrix consistency only. Producer holds, actual full27 runs, repeats and fresh Figures3-10 remain open."}
