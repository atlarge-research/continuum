"""Exact scoped classification allocations and runtime configuration observations.

These inspect records describe runtime policy, not kernel cgroup enforcement or usage.
The selected F6 protocol defines memory in GiB. Legacy launchers retain their old units.
"""

from fractions import Fraction
import re

from input.configuration.validation_utils import is_float_representable_number, is_int


_MAX = 2**63 - 1
_QUANTITY = re.compile(
    r"([+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?)"
    r"(Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|K|M|G|T|P|E)?"
)
_SCALES = {"": Fraction(1), "n": Fraction(1, 10**9), "u": Fraction(1, 10**6),
           "m": Fraction(1, 1000), "k": Fraction(1000), "K": Fraction(1000)}
_SCALES.update({suffix: Fraction(1000**power)
                for power, suffix in enumerate(("M", "G", "T", "P", "E"), 2)})
_SCALES.update({suffix: Fraction(1024**power)
                for power, suffix in enumerate(("Ki", "Mi", "Gi", "Ti", "Pi", "Ei"), 1)})


def _ceil(value):
    return -(-value.numerator // value.denominator)


def _option(options, key):
    value = options.get(key)
    if not is_float_representable_number(value) or value < 0.001:
        raise ValueError(f"{key}: requires a finite builtin number >= 0.001")
    return Fraction(str(value))


def allocations(options):
    """Normalize all supplied numeric sizes or reject unsupported encodings before effects."""
    result = {}
    for input_role, role in (("worker", "subscriber"), ("endpoint", "publisher")):
        cpu_key = f"application_{input_role}_cpu"
        memory_key = f"application_{input_role}_memory"
        cpu = _option(options, cpu_key)
        # Stock kubelet uses a 100ms period and a minimum 1ms quota. Do not
        # silently turn a smaller declared allocation into an effective 0.01 CPU.
        if cpu < Fraction(1, 100):
            raise ValueError(f"{cpu_key}: stock 100000us period requires at least 0.01 CPU")
        millicpu = _ceil(cpu * 1000)
        # Bound the actual encoding used by each runtime. Docker multiplies
        # NanoCpus by its 100000us period; kubelet directly emits quota/period.
        cpu_overflow = (millicpu * 10**6 > _MAX // 100000 if role == "publisher"
                        else millicpu > _MAX // 100)
        if cpu_overflow:
            raise ValueError(f"{cpu_key}: exceeds the safe runtime CPU encoding range")
        memory = _ceil(_option(options, memory_key) * 2**30)
        if memory > _MAX:
            raise ValueError(f"{memory_key}: GiB allocation exceeds signed 64-bit bytes")
        if role == "publisher" and memory < 6 * 2**20:
            raise ValueError(f"{memory_key}: Docker requires at least 6 MiB")
        result[role] = {
            "declared_cpu": options[cpu_key], "declared_memory_gib": options[memory_key],
            "cpu_millicores": millicpu, "cpu_quantity": f"{millicpu}m",
            "cpu_nanocpus": millicpu * 10**6, "memory_bytes": memory,
        }
    return result


def requested_record(options):
    """Keep the author inputs and explicit protocol/rounding policy in the run bundle."""
    return {
        "kind": "ContinuumClassificationRequestedResources", "schema_version": 1,
        "unit_policy": {
            "cpu": "cores, rounded upward to whole millicpu",
            "memory": "GiB (2^30 bytes), rounded upward to whole bytes",
            "source": "docs/development/reproduction_inventory.md: R01 Figure 6 and case manifest",
            "protocol_change": "Scoped module uses GiB; historical launchers used "
                               "int(value * 1000) MiB and remain unchanged.",
        },
        "allocations": allocations(options),
    }


def paired_allocations(options):
    """Admit the subscriber's Docker encoding without changing existing CRI allocations."""
    result = allocations(options)
    subscriber = result["subscriber"]
    if subscriber["cpu_nanocpus"] > _MAX // 100000:
        raise ValueError("application_worker_cpu: exceeds safe Docker CPU encoding range")
    if subscriber["memory_bytes"] < 6 * 2**20:
        raise ValueError("application_worker_memory: Docker requires at least 6 MiB")
    return result


def _quantity(value):
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("resources: expected a bounded Kubernetes quantity string")
    match = _QUANTITY.fullmatch(value)
    if match is None:
        raise ValueError("resources: unsupported Kubernetes quantity representation")
    number = Fraction(match[1]) * _SCALES[match[2] or ""]
    if not 0 < number <= _MAX:
        raise ValueError("resources: quantity outside the supported positive int64 range")
    return number


def check_pod_resources(record, allocation):
    """Check both resource maps numerically, allowing API quantity canonicalization."""
    try:
        for key in ("requests", "limits"):
            fields = record[key]
            if (_quantity(fields["cpu"]) != Fraction(allocation["cpu_millicores"], 1000)
                or _quantity(fields["memory"]) != allocation["memory_bytes"]):
                raise ValueError("resources: Pod allocation differs from the requested policy")
    except (KeyError, TypeError) as exc:
        raise ValueError("resources: missing CPU/memory requests or limits") from exc


def _integer(value, label, *, positive=True):
    if not is_int(value) or not (0 < value <= _MAX if positive else 0 <= value <= _MAX):
        raise ValueError(f"resources: invalid {label}")
    return value


def _quota(quota, period, allocation):
    _integer(quota, "CPU quota")
    _integer(period, "CPU period")
    if not 1000 <= period <= 1000000 or quota < 1000:
        raise ValueError("resources: CPU period/quota is outside Linux CFS bounds")
    if quota * 1000 != allocation["cpu_millicores"] * period:
        raise ValueError("resources: observed CPU quota/period differs from the allocation")


def cri_policy(record, allocation):
    """Read containerd's stored OCI runtime specification, never CRI desired requests."""
    try:
        info = record["info"]
        if info["runtimeType"] != "io.containerd.runc.v2":
            raise ValueError("resources: unsupported containerd runtime type")
        linux = info["runtimeSpec"]["linux"]["resources"]
        if {"cpu.max", "memory.max"}.intersection(linux.get("unified", {})):
            raise ValueError("resources: unsupported overriding unified CPU/memory policy")
        quota, period = linux["cpu"]["quota"], linux["cpu"]["period"]
        _quota(quota, period, allocation)
        memory = _integer(linux["memory"]["limit"], "memory limit")
        if memory != allocation["memory_bytes"]:
            raise ValueError("resources: observed OCI memory differs from the allocation")
    except (KeyError, TypeError) as exc:
        raise ValueError("resources: missing containerd OCI runtime resource policy") from exc
    return {"source": "info.runtimeSpec.linux.resources", "runtime_type": info["runtimeType"],
            "cpu_quota_us": quota, "cpu_period_us": period, "memory_limit_bytes": memory}


def docker_policy(record, allocation):
    """Check Docker's exact daemon-side resource fields without claiming kernel enforcement."""
    try:
        host = record["HostConfig"]
        memory = _integer(host["Memory"], "Docker memory limit")
        nano = _integer(host["NanoCpus"], "Docker NanoCpus", positive=False)
        quota = _integer(host["CpuQuota"], "Docker CpuQuota", positive=False)
        period = _integer(host["CpuPeriod"], "Docker CpuPeriod", positive=False)
        if memory != allocation["memory_bytes"]:
            raise ValueError("resources: observed Docker memory differs from the allocation")
        if nano:
            if quota or period or nano != allocation["cpu_nanocpus"]:
                raise ValueError("resources: conflicting or mismatched Docker CPU representations")
        else:
            _quota(quota, period, allocation)
    except (KeyError, TypeError) as exc:
        raise ValueError("resources: missing Docker HostConfig resource policy") from exc
    return {"source": "HostConfig", "cpu_nanocpus": nano, "cpu_quota_us": quota,
            "cpu_period_us": period, "memory_limit_bytes": memory}
