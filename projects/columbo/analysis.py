"""Bounded offline R03 observations, with explicit input associations and clock holds."""
import argparse
import calendar
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

FILE_CAP, TOTAL_CAP, LINE_CAP = 16, 33554432, 65536
EVENT_CAP, OUTPUT_CAP, PROOF_CAP = 100000, 4194304, 1048576
MAX_NS = 9223372036854775807
FIELDS = (
    ("0028", "controller_read_workload (s)", "controller-manager"),
    ("0277", "controller_unpacked_workload (s)", "controller-manager"),
    ("0124", "scheduler_read_pod (s)", "scheduler"),
    ("0500", "kubelet_pod_received (s)", "kubelet"),
    ("0514", "kubelet_applied_sandbox (s)", "kubelet"),
    ("application", "started_application (s)", "application"),
)
IDENTITY = ("namespace", "job", "job_uid", "pod", "pod_uid", "owner_job_uid",
            "container_id", "attempt_id")


def require(condition, message):
    """Reject an input without repairing or inferring its contents."""
    if not condition:
        raise ValueError(message)


def sha(raw):
    """SHA-256 identity of observed bytes."""
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    """Deterministic finite JSON representation."""
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def integer(value, signed=False):
    """Reject booleans, floats, overflow and unsupported epochs."""
    require(type(value) is int and (-MAX_NS if signed else 0) <= value <= MAX_NS,
            "invalid integer nanoseconds")
    return value


def digest(value):
    """Require a complete explicit SHA-256, never an identity inferred from a name."""
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "missing SHA-256 proof")
    return value


def decode(raw):
    """Duplicate keys and nonfinite JSON are ambiguous inputs."""
    def pairs(rows):
        result = {}
        for key, value in rows:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result
    def invalid(_value):
        raise ValueError("nonfinite JSON")
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def read_input(root, row, remaining, cap=TOTAL_CAP):
    """Read only an explicit canonical regular file, once, with stable FD identity."""
    name = row["path"]
    require(type(name) is str and name and not name.startswith(("/", "\\"))
            and "\\" not in name and all(x not in ("", ".", "..") for x in name.split("/")),
            "unsafe input path")
    size = row["bytes"]
    require(type(size) is int and 0 <= size <= min(remaining, cap), "input byte cap")
    digest(row["sha256"])
    path = root / name
    for parent in path.parents:
        if parent == root:
            break
        require(stat.S_ISDIR(parent.lstat().st_mode) and not parent.is_symlink(), "input parent link")
    before = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISREG(before.st_mode)
            and before.st_size == size, "input regular file/size differs")
    def identity(info):
        return tuple(getattr(info, x) for x in ("st_dev", "st_ino", "st_mode", "st_size",
                                               "st_mtime_ns", "st_ctime_ns"))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    primary, raw = None, bytearray()
    try:
        require(identity(before) == identity(os.fstat(fd)), "input replaced at open")
        while True:
            part = os.read(fd, min(65536, size + 1 - len(raw)))
            if not part:
                break
            raw.extend(part)
            require(len(raw) <= size, "input grew during read")
        require(identity(before) == identity(os.fstat(fd)) == identity(path.lstat()), "input changed")
        require(len(raw) == size and sha(raw) == row["sha256"], "input SHA/size differs")
    except BaseException as error:
        primary = error
    try:
        os.close(fd)
    except BaseException as error:
        if primary is None:
            primary = error
        else:
            primary.__dict__.setdefault("__notes__", []).append("Input close: " + repr(error))
    if primary is not None:
        raise primary
    return bytes(raw)


def timestamp(text):
    """Parse explicit timezone-aware CRI wall time without floating-point rounding."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)", text)
    require(match is not None, "unsupported CRI timestamp")
    parsed = datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S")
    offset = 0
    if match[3] != "Z":
        hours, minutes = map(int, match[3][1:].split(":"))
        require(hours <= 23 and minutes <= 59, "invalid timezone offset")
        offset = (hours * 60 + minutes) * 60 * (1 if match[3][0] == "+" else -1)
    return integer((calendar.timegm(parsed.timetuple()) - offset) * 1000000000
                   + int((match[2] or "").ljust(9, "0")))


def parse_event(text):
    """Preserve actual recovered payload shapes, including Go's int64 format wrapper."""
    klog = (r"[IWEF](?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]) "
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6} +"
            r"[0-9]+ [A-Za-z0-9_.-]+\.go:[0-9]+\]")
    prefix = r"(?:(?:" + klog + r"|I fixture\.go:1\]) )?"
    if "[CONTINUUM-R03-CORRELATED-v1]" in text:
        match = re.fullmatch(prefix + r"\[CONTINUUM-R03-CORRELATED-v1\] ([^\r\n]+)", text)
        require(match is not None and len(match[1].encode()) <= 8192, "invalid correlated record framing")
        body = decode(match[1])
        require(type(body) is dict and type(body.get("schema_version")) is int
                and body["schema_version"] == 1 and body.get("component") in
                ("controller-manager", "scheduler", "kubelet"), "unsupported correlated record")
        allowed = {"schema_version", "event", "wall_ns", "component", "pid", "local_event_id",
                   "namespace", "job_name", "job_uid", "job_resource_version", "reconcile_id",
                   "create_id", "pod_uid", "pod_name", "resource_version", "phase", "success",
                   "stage", "owner_job_uid", "owner_kind", "owner_controller", "queue_event_id",
                   "sync_id", "sandbox_id", "sandbox_attempt", "container_id", "container_name",
                   "container_attempt"}
        require(set(body) <= allowed and all(type(v) in (str, int, bool, type(None))
                and (not isinstance(v, str) or len(v.encode()) <= 512) for v in body.values()),
                "unsupported correlated fields")
        for key in ("reconcile_id", "create_id", "queue_event_id", "sync_id"):
            if key in body:
                require(integer(body[key]) > 0, "missing correlated attempt")
        for key in ("container_attempt", "sandbox_attempt"):
            if body.get(key) is not None:
                require(integer(body[key]) <= 4294967295, "invalid runtime attempt")
        if "success" in body:
            require(type(body["success"]) is bool, "invalid result success flag")
        require(body.get("event") in ("0028", "0277", "0124", "0500", "0514",
                "pod_create_result", "queue_add_result", "container_start_result"),
                "unknown correlated event")
        require(integer(body["pid"]) > 0 and integer(body["local_event_id"]) > 0,
                "missing process/local event identity")
        return {"event": body["event"], "timestamp_ns": integer(body["wall_ns"]),
                "lexical_payload": "", "structured": body, "protocol": "r03-correlated-v1"}
    if "[CONTINUUM]" in text:
        match = re.fullmatch(prefix + r"(?:%!s\(int64=([0-9]+)\)|([0-9]+))"
                             r" \[CONTINUUM\] ([0-9]{4})(?: ([^\r\n]*))?", text)
        require(match is not None, "unsupported trace marker/timestamp")
        return {"event": match[3], "timestamp_ns": integer(int(match[1] or match[2])),
                "lexical_payload": match[4] or ""}
    if "Start the application" in text:
        match = re.fullmatch(r"(\S+)(?: stdout F)? Start the application", text)
        require(match is not None, "application marker lacks complete CRI timestamp")
        return {"event": "application", "timestamp_ns": timestamp(match[1]), "lexical_payload": ""}
    return None


def mapped_time(value, clock_id, node, boot, proof):
    """Use only the explicitly supplied clock observation and its measured window."""
    clock = proof["clocks"][clock_id]
    require(clock["node_uid"] == node and clock["boot_id"] == boot, "clock node/boot mismatch")
    digest(clock["proof_sha256"])
    require(integer(clock["window_start_ns"]) <= value <= integer(clock["window_end_ns"]),
            "clock observation window missing")
    uncertainty = integer(clock["uncertainty_ns"])
    return integer(value + integer(clock["offset_ns"], signed=True)), uncertainty


def association(event, proof):
    """Require a separate exact per-event association, never a global UID or temporal join."""
    matches = [x for x in proof["associations"]
               if x["file"] == event["file"] and x["line"] == event["line"]]
    require(len(matches) == 1, "missing/ambiguous event association")
    row, current = matches[0], proof["current"]
    require(row["raw_sha256"] == sha(event["raw"].encode()) and row["event"] == event["event"],
            "association raw/event mismatch")
    for field in IDENTITY:
        require(type(current[field]) is str and current[field] and row[field] == current[field],
                "current " + field + " association mismatch")
    require(current["job_uid"] == current["owner_job_uid"], "current ownerReference mismatch")
    for field in ("node_uid", "boot_id", "source_sha256"):
        require(type(event[field]) is str and event[field] and row[field] == event[field],
                "event " + field + " mismatch")
    digest(event["source_sha256"])
    require(event["source_sha256"] == proof["source_artifacts"][event["component"]],
            "component artifact mismatch")
    if event.get("association_protocol") == "r03-correlated-v1":
        process = proof["processes"][event["file"]]
        require(process["pid"] == event["process_pid"]
                and digest(process["identity_sha256"]) == event["process_identity_sha256"],
                "process identity differs")
        body = event.get("structured")
        if body is not None:
            require(body["pid"] == process["pid"] and body["component"] == event["component"],
                    "structured process/component differs")
            require(body["namespace"] == current["namespace"], "structured namespace differs")
            if event["event"] in ("0028", "0277"):
                require(body["job_uid"] == current["job_uid"] and body["job_name"] == current["job"]
                        and body.get("pod_uid") is None, "pre-create Job identity differs")
            else:
                require(body["pod_uid"] == current["pod_uid"] and body["pod_name"] == current["pod"],
                        "structured Pod identity differs")
            if body["component"] == "scheduler":
                require(body["owner_job_uid"] == current["owner_job_uid"],
                        "scheduler owner reference differs")
        else:
            require(process["container_id"] == current["container_id"],
                    "application CRI container differs")
    payload = event["lexical_payload"]
    if "structured" in event:
        pass  # Current-Pod association is proved by the explicit result chain, not a name payload.
    elif event["event"] in ("0028", "0277"):
        require(payload == "job=" + current["namespace"] + "/" + current["job"], "Job name differs")
    elif event["event"] in ("0124", "0500", "0514"):
        prefixes = {"0124": "Add pod to scheduling queue pod=",
                    "0500": "Kubelet starts processing pod pod=",
                    "0514": "Start containers pod="}
        require(payload == prefixes[event["event"]] + current["namespace"] + "/" + current["pod"],
                "Pod payload/name differs")
    creation = proof["creation"]
    require(creation["successful"] is True and all(creation[x] == current[x]
            for x in ("job_uid", "pod_uid", "attempt_id")), "successful creation binding missing")
    digest(creation["proof_sha256"])
    return row


def correlated_chain(events, proof, manifest):
    """Follow actual result identifiers, retaining all other attempts as auxiliary evidence."""
    require(digest(manifest["instrumentation_patch_sha256"]) == proof["instrumentation_patch_sha256"],
            "instrumentation patch differs")
    records = [e for e in events if "structured" in e]
    current = proof["current"]
    cri = proof["current_cri"]
    require(type(cri) is dict, "missing current CRI evidence")
    for key in ("pod_uid", "container_id", "container_name", "sandbox_id"):
        require(type(cri[key]) is str and bool(cri[key]), "missing current CRI " + key)
    for key in ("container_attempt", "sandbox_attempt"):
        require(integer(cri[key]) <= 4294967295, "invalid current CRI " + key)
    require(cri["pod_uid"] == current["pod_uid"]
            and cri["container_id"] == current["container_id"]
            and cri["container_attempt"] == 0, "current initial CRI container differs")
    digest(cri["container_inspect_sha256"])
    digest(cri["sandbox_inspect_sha256"])
    # A result with no distinguishing attempt/process fields cannot be called unrelated.
    for event in records:
        body, code = event["structured"], event["event"]
        if code not in ("container_start_result", "pod_create_result", "queue_add_result"):
            continue
        require(body["pid"] == event["process_pid"]
                and body["component"] == event["component"], "result process differs")
        require(type(body["success"]) is bool, "missing result success flag")
        keys = {"container_start_result": ("sync_id",),
                "pod_create_result": ("create_id", "reconcile_id"),
                "queue_add_result": ("queue_event_id",)}[code]
        require(all(integer(body[key]) > 0 for key in keys), "missing result attempt")
        if code == "container_start_result":
            require(type(body["container_name"]) is str and bool(body["container_name"]),
                    "missing result container name")
    def unique(code, predicate):
        matches = [e for e in records if e["event"] == code and predicate(e["structured"], e)]
        require(len(matches) == 1, "missing/ambiguous correlated " + code)
        return matches[0]
    def counter(body, key):
        return integer(body[key]) > 0
    def same_process(event, peer):
        return (event["file"] == peer["file"]
                and event["structured"]["pid"] == peer["structured"]["pid"])
    def sole_result(peer, key, container_name=None):
        body = peer["structured"]
        group = [event for event in records if event["event"] == peer["event"]
                 and same_process(event, peer) and event["structured"][key] == body[key]
                 and (container_name is None
                      or event["structured"]["container_name"] == container_name)]
        require(len(group) == 1 and group[0] is peer,
                "conflicting/duplicate selected attempt " + peer["event"])
    terminal = unique("container_start_result", lambda b, _e:
        b.get("pod_uid") == current["pod_uid"] and b.get("container_id") == current["container_id"]
        and b.get("success") is True and b.get("stage") == "complete")
    runtime = terminal["structured"]
    require(sum(e["event"] == "container_start_result"
                and e["structured"].get("container_id") == current["container_id"]
                for e in records) == 1, "conflicting current container result identity")
    require(counter(runtime, "sync_id") and runtime.get("container_attempt") == 0,
            "current initial container attempt missing")
    for key in ("pod_uid", "container_id", "container_name", "container_attempt",
                "sandbox_id", "sandbox_attempt"):
        require(type(runtime[key]) is type(cri[key]) and runtime[key] == cri[key],
                "terminal current CRI " + key + " differs")
    sole_result(terminal, "sync_id", cri["container_name"])
    created = unique("pod_create_result", lambda b, _e:
        b.get("pod_uid") == current["pod_uid"] and b.get("job_uid") == current["job_uid"]
        and b.get("owner_job_uid") == current["owner_job_uid"] and b.get("owner_kind") == "Job"
        and b.get("owner_controller") is True and b.get("success") is True
        and b.get("stage") == "created")
    creation = created["structured"]
    require(counter(creation, "create_id") and counter(creation, "reconcile_id")
            and str(creation["create_id"]) == current["attempt_id"], "creation attempt differs")
    sole_result(created, "create_id")
    queued = unique("queue_add_result", lambda b, _e:
        b.get("pod_uid") == current["pod_uid"] and b.get("success") is True)
    queue = queued["structured"]
    require(counter(queue, "queue_event_id"), "queue attempt missing")
    sole_result(queued, "queue_event_id")
    selected = {
        "0028": unique("0028", lambda b, e: same_process(e, created)
            and b.get("reconcile_id") == creation["reconcile_id"] and b.get("job_uid") == current["job_uid"]),
        "0277": unique("0277", lambda b, e: same_process(e, created)
            and b.get("reconcile_id") == creation["reconcile_id"] and b.get("create_id") == creation["create_id"]
            and b.get("phase") == "pre_create" and b.get("pod_uid") is None),
        "0124": unique("0124", lambda b, e: same_process(e, queued)
            and b.get("queue_event_id") == queue["queue_event_id"] and b.get("pod_uid") == current["pod_uid"]),
        "0500": unique("0500", lambda b, e: same_process(e, terminal)
            and b.get("sync_id") == runtime["sync_id"] and b.get("pod_uid") == current["pod_uid"]),
        "0514": unique("0514", lambda b, e: same_process(e, terminal)
            and b.get("sync_id") == runtime["sync_id"] and b.get("pod_uid") == current["pod_uid"]
            and b.get("phase") == "start_containers_stage")}
    stage = selected["0514"]["structured"]
    for key in ("sandbox_id", "sandbox_attempt"):
        require(type(stage[key]) is type(cri[key]) and stage[key] == cri[key],
                "observed stage/current sandbox " + key + " differs")
    require(not any(key in stage for key in
                    ("container_id", "container_name", "container_attempt")),
            "stage contains future container identity")
    apps = [e for e in events if e.get("event") == "application"]
    require(len(apps) == 1, "missing/ambiguous current application print")
    selected["application"] = apps[0]
    for event in [*selected.values(), created, terminal, queued]:
        event["association_protocol"] = "r03-correlated-v1"
        association(event, proof)
    def ref(event):
        return {"file": event["file"], "line": event["line"], "raw_sha256": sha(event["raw"].encode())}
    return selected, {"create_result": ref(created), "container_result": ref(terminal),
                      "queue_result": ref(queued), "basis": "explicit result IDs, no temporal/name join"}


def analyze(manifest, directory):
    """Return annotated observations; caller-supplied proof is not runtime certification."""
    root = Path(directory)
    holds, events, sources = [], [], []
    result = {"schema_version": 1, "case": "r03-call-1", "qualified": False,
              "analysis_complete": False, "events": events, "sources": sources, "holds": holds,
              "timings": [{"column": field, "event": code, "offset_ns": None, "offset_seconds": None}
                          for code, field, _component in FIELDS],
              "scope": "Offline explicit-input analysis only. Proof authenticity, current runtime/source/clean-cache/readiness/lock/state and scientific qualification remain external gates."}
    try:
        require(root.resolve(strict=True) == root and root.is_dir(), "noncanonical input root")
        require(len(encode(manifest)) <= PROOF_CAP and manifest["schema_version"] == 1
                and manifest["case"] == "r03-call-1" and type(manifest["run_id"]) is str
                and manifest["run_id"] and re.fullmatch("[0-9a-f]{40}", manifest["source_commit"]),
                "unsupported case/run/source declaration")
        files = manifest["files"]
        require(type(files) is list and 0 < len(files) <= FILE_CAP - 1
                and len({x["path"] for x in files} | {manifest["proof"]["path"]}) == len(files) + 1,
                "file count/duplicate input")
        result["declared_inputs"] = [manifest["proof"]] + files
        used = len(encode(manifest)) + 1
        proof = {}
        proof_row = manifest["proof"]
        require(type(proof_row["bytes"]) is int and 0 <= proof_row["bytes"] <= PROOF_CAP,
                "proof byte cap")
        used += proof_row["bytes"] + 1
        try:
            raw = read_input(root, proof_row, TOTAL_CAP - used + proof_row["bytes"], PROOF_CAP)
            proof = decode(raw)
            require(proof["schema_version"] == 1 and proof["source_commit"] == manifest["source_commit"],
                    "proof/source commit differs")
            sources.append(proof_row)
        except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
            holds.append("proof: " + str(error))
            proof = {}
        line_count = 0
        for row in files:
            try:
                require(type(row["bytes"]) is int and 0 <= row["bytes"] < TOTAL_CAP - used,
                        "aggregate input byte cap")
                used += row["bytes"] + 1  # Reserve even failed hash reads and the EOF check.
                raw = read_input(root, row, row["bytes"])
                sources.append(row)
                stream = io.BytesIO(raw)
                for line in range(1, EVENT_CAP + 2):
                    item = stream.readline(LINE_CAP + 2)
                    if not item:
                        break
                    line_count += 1
                    require(line_count <= EVENT_CAP, "line/event count cap")
                    if item.endswith(b"\n"):
                        item = item[:-1]
                    require(len(item) <= LINE_CAP, "line byte cap")
                    text = item.decode("utf-8")
                    if ("[CONTINUUM]" not in text and "[CONTINUUM-R03-CORRELATED-v1]" not in text
                            and "Start the application" not in text):
                        continue
                    event = {"file": row["path"], "file_sha256": row["sha256"], "line": line,
                             "raw": text, **{k: row[k] for k in
                             ("component", "node_uid", "boot_id", "clock_id", "source_sha256")}}
                    for key in ("process_pid", "process_identity_sha256"):
                        if key in row:
                            event[key] = row[key]
                    events.append(event)
                    try:
                        event.update(parse_event(text))
                    except (ValueError, OverflowError, KeyError, TypeError) as error:
                        event["parse_error"] = str(error)
                        holds.append(row["path"] + ":" + str(line) + ": " + str(error))
            except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
                holds.append(row["path"] + ": " + str(error))
        protocol = manifest.get("instrumentation_protocol")
        require(protocol in (None, "r03-correlated-v1"), "unsupported instrumentation protocol")
        selected = None
        if protocol == "r03-correlated-v1":
            selected, result["correlation"] = correlated_chain(events, proof, manifest)
        else:
            require(not any("structured" in e for e in events),
                    "structured instrumentation needs explicit protocol")
        origin = proof["origin"]
        clock = proof["clocks"][origin["clock_id"]]
        start, start_error = mapped_time(integer(origin["timestamp_ns"]), origin["clock_id"],
                                         clock["node_uid"], clock["boot_id"], proof)
        previous_upper = 0
        for timing, (code, _field, component) in zip(result["timings"], FIELDS):
            try:
                matches = ([selected[code]] if selected is not None else
                           [e for e in events if e.get("event") == code])
                require(len(matches) == 1, "missing/duplicate required event " + code)
                event = matches[0]
                require(event["component"] == component, "wrong component " + code)
                association(event, proof)
                value, error = mapped_time(event["timestamp_ns"], event["clock_id"],
                                           event["node_uid"], event["boot_id"], proof)
                offset, uncertainty = value - start, error + start_error
                require(offset >= 0 and offset - uncertainty >= previous_upper,
                        "negative/backwards/uncertain clock order " + code)
                previous_upper = offset + uncertainty
                timing.update(offset_ns=offset, offset_seconds=offset / 1000000000,
                              uncertainty_ns=uncertainty, event_ref={"file": event["file"],
                              "line": event["line"], "raw_sha256": sha(event["raw"].encode())})
            except (ValueError, KeyError, TypeError) as error:
                timing["hold"] = str(error)
                holds.append(str(error))
        result["analysis_complete"] = not holds
        result["input_bytes_reserved"] = used
        result["run_id"] = manifest["run_id"]
        result["proof_sha256"] = manifest["proof"]["sha256"]
    except (OSError, ValueError, KeyError, TypeError, UnicodeError, OverflowError) as error:
        holds.append(str(error))
    if len(encode(result)) > OUTPUT_CAP:
        return {"case": "r03-call-1", "qualified": False, "analysis_complete": False,
                "holds": ["output byte cap; inspect original pinned input files"],
                "events": [], "events_omitted": True, "sources": sources, "timings": []}
    return result


def main():
    """Read a caller-pinned manifest and emit JSON only, without running any workflow."""
    started, cpu = time.monotonic(), time.process_time()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    path = args.manifest
    require(path.is_absolute() and path.resolve(strict=True) == path, "manifest path must be canonical")
    info = path.lstat()
    raw = read_input(path.parent, {"path": path.name, "bytes": info.st_size,
                                 "sha256": args.sha256}, PROOF_CAP, PROOF_CAP)
    result = analyze(decode(raw), path.parent)
    output = encode(result)
    require(time.monotonic() - started <= 180 and time.process_time() - cpu <= 120,
            "offline analysis execution budget exhausted")
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    require(time.monotonic() - started <= 180 and time.process_time() - cpu <= 120,
            "offline analysis finalization budget exhausted")
    return 0 if result["analysis_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
