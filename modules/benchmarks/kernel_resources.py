"""Read process-bound cgroup-v2 policy and point usage without changing guest state.

This stdlib-only file also runs through the existing pinned guest command transport.
Kernel semantics: https://www.kernel.org/doc/html/v5.15/admin-guide/cgroup-v2.html
"""

from fractions import Fraction
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import time
from uuid import UUID


class ProcessDisappeared(RuntimeError):
    """Only an identified missing/dead native process can authorize a disappearance result."""


def _require(condition, message):
    if not condition:
        raise ValueError("kernel resources: " + message)


def _integer(value, *, positive=False):
    _require(isinstance(value, int) and not isinstance(value, bool)
             and (0 < value if positive else 0 <= value) and value < 2**63,
             "invalid bounded integer")
    return value


def _request(request):
    _require(set(request) == {"pid", "container_id", "runtime", "pod_uid"},
             "unexpected process request fields")
    _integer(request["pid"], positive=True)
    _require(isinstance(request["container_id"], str)
             and re.fullmatch(r"[0-9a-f]{64}", request["container_id"]), "invalid container ID")
    _require(request["runtime"] in ("cri", "docker"), "unsupported native runtime")
    pod = request["pod_uid"]
    if request["runtime"] == "cri":
        _require(isinstance(pod, str) and str(UUID(pod)) == pod, "invalid Pod UID")
    else:
        _require(pod is None, "Docker process cannot claim a Pod UID")


def _read(path, limit=16384):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    _require(len(raw) <= limit, "kernel file exceeds byte bound")
    return raw.decode("ascii").strip()


def _view(proc_root):
    collector = os.readlink(proc_root / "self/ns/cgroup")
    init = os.readlink(proc_root / "1/ns/cgroup")
    mounts = []
    for line in _read(proc_root / "self/mountinfo", 131072).splitlines():
        fields = line.split()
        if len(fields) >= 10 and fields[4] == "/sys/fs/cgroup":
            separator = fields.index("-")
            mounts.append({"root": fields[3], "mountpoint": fields[4],
                           "fs_type": fields[separator + 1]})
    result = {"collector_namespace": collector, "init_namespace": init, "mounts": mounts}
    _check_view(result)
    return result


def _check_view(view):
    _require(re.fullmatch(r"cgroup:\[[0-9]+\]", view["collector_namespace"])
        and view["collector_namespace"] == view["init_namespace"]
        and view["mounts"] == [{"root": "/", "mountpoint": "/sys/fs/cgroup",
                                 "fs_type": "cgroup2"}],
        "complete guest cgroup hierarchy is not visible")


def _process(request, proc_root):
    process = proc_root / str(request["pid"])
    try:
        raw = _read(process / "stat")
        membership = _read(process / "cgroup").splitlines()
    except FileNotFoundError as error:
        raise ProcessDisappeared("native process files disappeared") from error
    fields = raw[raw.rindex(")") + 2:].split()
    _require(int(raw.split(" ", 1)[0]) == request["pid"], "native PID differs")
    if fields[0] in ("Z", "X", "x"):
        raise ProcessDisappeared("native process is dead")
    _require(len(membership) == 1 and membership[0].startswith("0::/"),
             "expected one unified cgroup membership")
    path = membership[0][3:]
    _path(request, path)
    return {"pid": request["pid"], "start_ticks": _integer(int(fields[19])), "cgroup": path}


def _path(request, path):
    parsed = PurePosixPath(path)
    _require(parsed.is_absolute() and parsed.as_posix() == path and ".." not in parsed.parts
             and 2 <= len(parsed.parts) <= 32, "invalid native cgroup path")
    prefix = "cri-containerd" if request["runtime"] == "cri" else "docker"
    _require(parsed.name in (request["container_id"],
        prefix + "-" + request["container_id"] + ".scope"), "cgroup container identity differs")
    if request["runtime"] == "cri":
        pod, normalized = request["pod_uid"], request["pod_uid"].replace("-", "_")
        expected = {"pod" + pod, *(
            prefix + normalized + ".slice" for prefix in
            ("kubepods-pod", "kubepods-burstable-pod", "kubepods-besteffort-pod"))}
        _require(bool(expected.intersection(parsed.parts[:-1])), "cgroup Pod identity differs")


def _limits(path, root):
    parsed = PurePosixPath(path)
    rows = []
    for relative in (*reversed(parsed.parents), parsed):
        directory = root / relative.as_posix().lstrip("/")
        row = {"path": relative.as_posix()}
        for filename, key in (("cpu.max", "cpu_max"), ("memory.max", "memory_max")):
            file = directory / filename
            row[key] = None if relative == PurePosixPath("/") and not file.exists() else _read(file)
        rows.append(row)
    return rows


def collect(request, *, proc_root=Path("/proc"), cgroup_root=Path("/sys/fs/cgroup")):
    """Read one finite window from the guest hierarchy; injected roots are for offline tests."""
    _request(request)
    view = _view(proc_root)
    started = time.monotonic_ns()
    before = _process(request, proc_root)
    try:
        before_limits = _limits(before["cgroup"], cgroup_root)
        leaf = cgroup_root / before["cgroup"].lstrip("/")
        usage = {"cpu_stat": _read(leaf / "cpu.stat"),
                 "memory_current": _read(leaf / "memory.current"),
                 "memory_events": _read(leaf / "memory.events")}
        after_limits = _limits(before["cgroup"], cgroup_root)
    except FileNotFoundError:
        # Missing controller files are not disappearance proof while the process still exists.
        _process(request, proc_root)
        raise
    after = _process(request, proc_root)
    return {"kind": "ContinuumGuestKernelResources", "request": request, "view": view,
        "started_ns": started, "completed_ns": time.monotonic_ns(),
        "before": {"process": before, "limits": before_limits},
        "after": {"process": after, "limits": after_limits}, "view_after": _view(proc_root),
        "page_size_bytes": os.sysconf("SC_PAGE_SIZE"),
        "usage": usage}


def invoke(request, **roots):
    """Preserve validation failures across the transport instead of collapsing them to exit one."""
    try:
        return collect(request, **roots)
    except ProcessDisappeared as error:
        return {"kind": "ContinuumGuestKernelResourceFailure", "request": request,
                "category": "process_disappeared", "detail": str(error)[:512]}
    except (ValueError, KeyError, TypeError, IndexError, OSError, UnicodeError) as error:
        return {"kind": "ContinuumGuestKernelResourceFailure", "request": request,
                "category": "invalid_observation", "detail": type(error).__name__ + ": "
                + str(error)[:512]}


def _number(raw):
    _require(isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw), "invalid kernel integer")
    return _integer(int(raw))


def _cpu(raw):
    _require(isinstance(raw, str), "missing CPU policy")
    fields = raw.split()
    _require(len(fields) == 2, "invalid cpu.max")
    period = _number(fields[1])
    _require(1000 <= period <= 1000000, "CPU period outside Linux CFS bounds")
    quota = None if fields[0] == "max" else _number(fields[0])
    _require(quota is None or quota >= 1000, "invalid CPU quota")
    return quota, period


def _counters(raw):
    result = {}
    for line in raw.splitlines():
        fields = line.split()
        _require(len(fields) == 2 and re.fullmatch(r"[a-z_]+", fields[0])
                 and fields[0] not in result, "invalid or duplicate kernel counter")
        result[fields[0]] = _number(fields[1])
    return result


def verify(record, request, allocation):
    """Compare actual leaf policy, report ancestor restrictions and retain point counters."""
    # Each observation remains explicit; no CPU-usage or exclusive-capacity claim follows.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    _request(request)
    if record.get("kind") == "ContinuumGuestKernelResourceFailure":
        _require(record.get("request") == request, "failed native request differs")
        if record.get("category") == "process_disappeared":
            raise ProcessDisappeared(record["detail"])
        raise ValueError("kernel resources: collector validation failed: " + record["detail"])
    _require(record["kind"] == "ContinuumGuestKernelResources" and record["request"] == request,
             "native request differs")
    _check_view(record["view"])
    _require(record["view"] == record["view_after"], "hierarchy view changed during collection")
    _require(_integer(record["completed_ns"]) >= _integer(record["started_ns"]),
             "invalid collection interval")
    _require(record["before"] == record["after"], "process or policy changed during collection")
    process, limits = record["before"]["process"], record["before"]["limits"]
    _require(_integer(process["pid"], positive=True) == request["pid"]
             and _integer(process["start_ticks"]) >= 0,
             "native process identity differs")
    _path(request, process["cgroup"])
    parsed = PurePosixPath(process["cgroup"])
    paths = [path.as_posix() for path in (*reversed(parsed.parents), parsed)]
    _require([row["path"] for row in limits] == paths, "incomplete ancestor policy")
    quota, period = _cpu(limits[-1]["cpu_max"])
    memory = _number(limits[-1]["memory_max"])
    cpu = _integer(allocation["cpu_millicores"], positive=True)
    wanted_memory = _integer(allocation["memory_bytes"], positive=True)
    page = _integer(record["page_size_bytes"], positive=True)
    _require(4096 <= page <= 2**24 and page & (page - 1) == 0, "invalid observed page size")
    rounded_memory = (wanted_memory + page - 1) // page * page
    _require(quota is not None and quota * 1000 == cpu * period and memory == rounded_memory,
             "observed leaf limits differ from requested allocation")
    tighter = []
    for row in limits[:-1]:
        _require(row["path"] == "/"
                 or (row["cpu_max"] is not None and row["memory_max"] is not None),
                 "missing ancestor controller limits")
        if row["cpu_max"] is not None:
            parent_quota, parent_period = _cpu(row["cpu_max"])
            if (parent_quota is not None
                and Fraction(parent_quota, parent_period) < Fraction(cpu, 1000)):
                tighter.append({"path": row["path"], "cpu_max": row["cpu_max"]})
        if row["memory_max"] not in (None, "max") and _number(row["memory_max"]) < memory:
            tighter.append({"path": row["path"], "memory_max": row["memory_max"]})
    usage = {"cpu_stat": _counters(record["usage"]["cpu_stat"]),
        "memory_current_bytes": _number(record["usage"]["memory_current"]),
        "memory_events": _counters(record["usage"]["memory_events"])}
    _require("usage_usec" in usage["cpu_stat"] and "oom_kill" in usage["memory_events"],
             "missing kernel usage counters")
    return {"status": "ancestor_restricted" if tighter else "matches", **process,
        "cpu_quota_us": quota, "cpu_period_us": period, "memory_limit_bytes": memory,
        "requested_memory_bytes": wanted_memory, "page_size_bytes": page,
        "tighter_ancestor_caps": tighter, "usage": usage,
        "limits": "guest kernel policy and sampled counters; shared ancestors are not exclusive "
                  "capacity; no physical-host cap, continuous usage or peak claim"}


def program():
    """Pass this unchanged stdlib-only source to the existing pinned guest transport."""
    return Path(__file__).read_text(encoding="utf-8")


def arguments(request):
    """Render only the validated fixed read-only program and native process request."""
    _request(request)
    return ("sudo", "-n", "/usr/bin/python3", "-I", "-B", "-c", program(),
            json.dumps(request, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    print(json.dumps(invoke(json.loads(sys.argv[1])), sort_keys=True, separators=(",", ":")))
