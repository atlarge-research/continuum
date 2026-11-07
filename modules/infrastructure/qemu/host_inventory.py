"""Read-only admission of the CPU allocation exposed to each QEMU owner."""

from __future__ import annotations

import json
import re

from infrastructure.orchestration_schema import inventory_host_name
from modules.infrastructure.qemu.placement import HostCapacity


# The owner's Linux affinity and online topology describe the admitted allocation.
# The system libvirt daemon may have different affinity or cgroup restrictions.
_PROBE = """\
import json
import os
from pathlib import Path

def cpu_list(value):
    ids = set()
    for field in value.strip().split(","):
        first, _, last = field.partition("-")
        ids.update(range(int(first), int(last or first) + 1))
    return sorted(ids)

root = Path("/sys/devices/system/cpu")
online = set(cpu_list((root / "online").read_text(encoding="ascii")))
allowed = sorted(online & os.sched_getaffinity(0))
siblings = {
    cpu: cpu_list((root / f"cpu{cpu}/topology/thread_siblings_list").read_text(encoding="ascii"))
    for cpu in allowed
}
print(json.dumps({
    "machine_id": Path("/etc/machine-id").read_text(encoding="ascii").strip(),
    "siblings": siblings,
}))
"""


def _cpu_representatives(siblings: dict) -> tuple[int, ...]:
    """Validate eligible sibling groups and select one CPU from each core."""
    eligible = {}
    all_members = {}
    if not isinstance(siblings, dict) or not siblings:
        raise ValueError("empty eligible CPU topology")
    for cpu, group in siblings.items():
        if (
            not re.fullmatch(r"0|[1-9][0-9]*", cpu)
            or not isinstance(group, list)
            or any(not isinstance(member, int) or isinstance(member, bool) or member < 0
                   for member in group)
            or int(cpu) not in group
            or len(set(group)) != len(group)
        ):
            raise ValueError("invalid CPU sibling topology")
        members = frozenset(group)
        eligible[int(cpu)] = members
        for member in members:
            if all_members.setdefault(member, members) != members:
                raise ValueError("inconsistent CPU sibling topology")
    representatives = {}
    for cpu, group in sorted(eligible.items()):
        representatives.setdefault(group, cpu)
    return tuple(representatives.values())


def admit_hosts(config, machines) -> tuple[HostCapacity, ...]:
    """Probe each candidate owner and reject aliased hosts before placement."""
    aliases = set()
    owners = set()
    for machine in machines:
        alias = inventory_host_name(machine)
        if not alias or alias in aliases or machine.name in owners:
            raise ValueError(f"duplicate or empty QEMU inventory host alias {alias!r}")
        aliases.add(alias)
        owners.add(machine.name)

    capacities = []
    physical_hosts = {}
    for machine in machines:
        [(output, errors)] = machine.process_on_owner(
            config, ["/usr/bin/python3", "-c", _PROBE], timeout_seconds=15
        )
        if errors:
            raise ValueError(f"QEMU host probe failed on {machine.name}: {''.join(errors).strip()}")
        try:
            response = json.loads("".join(output))
            machine_id = response["machine_id"]
            if not isinstance(machine_id, str) or not re.fullmatch(r"[0-9a-f]{32}", machine_id):
                raise ValueError("invalid machine identity")
            cpus = _cpu_representatives(response["siblings"])
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"invalid QEMU host probe on {machine.name}: {exc}") from exc
        if machine_id in physical_hosts:
            raise ValueError(
                f"same physical host offered as {physical_hosts[machine_id]!r} "
                f"and {machine.name!r}"
            )
        physical_hosts[machine_id] = machine.name
        capacities.append(HostCapacity(machine.name, cpus))
    return tuple(capacities)
