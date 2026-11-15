"""Deterministic per-VM placement on admitted QEMU hosts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction

from input.configuration.resolved_experiment import Resource


_TIER_ORDER = {"cloud": 0, "edge": 1, "endpoint": 2}

# IDs and core counts use integer values and reject bool, an int subclass.
# pylint: disable=unidiomatic-typecheck


@dataclass(frozen=True)
class HostCapacity:
    """One admitted owner and its usable CPU IDs on a physical host."""

    owner_id: str
    cpu_ids: tuple[int, ...]


@dataclass(frozen=True)
class Placement:
    """The resource, its host owner and an optional vCPU-to-host-CPU mapping."""

    resource: Resource
    owner_id: str
    cpu_pins: tuple[int, ...]


def _ordered_resources(resources: Sequence[Resource]) -> list[Resource]:
    vm_ids = set()
    controller_seen = False
    for resource in resources:
        vm_id = resource.vm_id
        if type(vm_id) is not int or vm_id < 1:
            raise ValueError(f"invalid VM ID {vm_id!r}")
        if vm_id in vm_ids:
            raise ValueError(f"duplicate VM ID {vm_id}")
        vm_ids.add(vm_id)
        if resource.tier not in _TIER_ORDER:
            raise ValueError(f"invalid tier {resource.tier!r} for VM {vm_id}")
        if type(resource.spec.cores) is not int or resource.spec.cores < 1:
            raise ValueError(f"VM {vm_id} must request a positive integer number of cores")
        if resource.tags.get("role") == "controller":
            if resource.tier != "cloud":
                raise ValueError(f"controller VM {vm_id} must be a cloud resource")
            if controller_seen:
                raise ValueError("multiple controller VMs")
            controller_seen = True

    return sorted(
        resources,
        key=lambda vm: (_TIER_ORDER[vm.tier], vm.tags.get("role") != "controller", vm.vm_id),
    )


def _validate_hosts(hosts: Sequence[HostCapacity]) -> None:
    if not hosts:
        raise ValueError("QEMU placement requires at least one host")
    owners = set()
    for host in hosts:
        owner = host.owner_id
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("host owner ID must be a non-empty string")
        if owner in owners:
            raise ValueError(f"duplicate host owner ID {owner!r}")
        owners.add(owner)
        if not host.cpu_ids or any(type(cpu) is not int or cpu < 0 for cpu in host.cpu_ids):
            raise ValueError(f"host owner {owner!r} requires non-empty, non-negative CPU IDs")
        if len(set(host.cpu_ids)) != len(host.cpu_ids):
            raise ValueError(f"duplicate CPU IDs for host owner {owner!r}")


def _place_pinned(
    resources: Sequence[Resource], hosts: Sequence[HostCapacity]
) -> tuple[Placement, ...]:
    host_cpus = [sorted(host.cpu_ids) for host in hosts]
    host_index = 0
    used = 0
    rows = []
    for resource in resources:
        cores = resource.spec.cores
        if resource.tags.get("role") == "controller" and cores > len(host_cpus[0]):
            raise ValueError(
                f"controller VM {resource.vm_id} requires {cores} pinned CPUs "
                f"on first host owner {hosts[0].owner_id!r}"
            )
        while host_index < len(hosts) and len(host_cpus[host_index]) - used < cores:
            host_index += 1
            used = 0
        if host_index == len(hosts):
            raise ValueError(
                f"VM {resource.vm_id} cannot fit {cores} pinned CPUs on remaining hosts"
            )
        pins = tuple(host_cpus[host_index][used : used + cores])
        rows.append(Placement(resource, hosts[host_index].owner_id, pins))
        used += cores
    return tuple(rows)


def _place_unpinned(
    resources: Sequence[Resource], hosts: Sequence[HostCapacity]
) -> tuple[Placement, ...]:
    capacity = [len(host.cpu_ids) for host in hosts]
    used = [0] * len(hosts)
    rows = []
    for resource in resources:
        # With zero initial usage, the ordered first owner also wins the controller's tie.
        index = min(range(len(hosts)), key=lambda index: Fraction(used[index], capacity[index]))
        rows.append(Placement(resource, hosts[index].owner_id, ()))
        used[index] += resource.spec.cores
    return tuple(rows)


def _place_explicit(resources, hosts, owner_by_vm, cpu_pin):
    if (not isinstance(owner_by_vm, Mapping)
        or any(type(vm_id) is not int for vm_id in owner_by_vm)
        or set(owner_by_vm) != {vm.vm_id for vm in resources}):
        raise ValueError('Explicit placement must cover every VM exactly')
    available = {host.owner_id: sorted(host.cpu_ids) for host in hosts}
    if any(not isinstance(owner, str) or owner not in available
           for owner in owner_by_vm.values()):
        raise ValueError('Explicit placement requires admitted owners')
    rows = []
    for resource in resources:
        owner = owner_by_vm[resource.vm_id]
        pins = ()
        if cpu_pin:
            if len(available[owner]) < resource.spec.cores:
                raise ValueError(f'VM {resource.vm_id} on {owner} requires '
                                 f'{resource.spec.cores} available CPU IDs')
            pins = tuple(available[owner][:resource.spec.cores])
            del available[owner][:resource.spec.cores]
        rows.append(Placement(resource, owner, pins))
    return tuple(rows)


def place_resources(
    resources: Sequence[Resource], hosts: Sequence[HostCapacity], *, cpu_pin: bool,
    owner_by_vm: Mapping[int, str] | None = None,
) -> tuple[Placement, ...]:
    """Place guests by tier, explicit cloud controller first, then by stable VM ID.

    Host order breaks unpinned utilization ties and governs forward-only pinned placement.
    Pinned placements use the lowest available CPU IDs on the selected host.
    An explicit complete owner map replaces host selection, preserving resource order.
    """
    _validate_hosts(hosts)
    ordered = _ordered_resources(resources)
    if owner_by_vm is not None:
        return _place_explicit(ordered, hosts, owner_by_vm, cpu_pin)
    if cpu_pin:
        return _place_pinned(ordered, hosts)
    return _place_unpinned(ordered, hosts)
