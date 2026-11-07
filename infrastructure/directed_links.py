"""Pure static egress and netperf plans for explicitly allocated QEMU guests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
import math
import re
from typing import Literal

from infrastructure import network
from input.configuration.resolved_experiment import Network, Resource
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu.deployment_state import GuestAllocation


_STATIC_PRESETS = {"4g", "5g"}
_TIERS = {"cloud", "edge", "endpoint"}
_PROFILE_TIERS = (
    frozenset(("cloud",)), frozenset(("edge",)), frozenset(("cloud", "edge")),
    frozenset(("cloud", "endpoint")), frozenset(("edge", "endpoint")),
)
_MAX_TC_CLASSES = 999  # The reused renderer appends a digit to the ordinal for netem handles.
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_RR_BANNER = re.compile(r"\bTCP\s+REQUEST/RESPONSE\s+TEST\b", re.IGNORECASE)
_RR_HEADING = re.compile(
    r"\bMinimum\b.*?\bMean\b.*?\bMaximum\b.*?\bStddev\b.*?"
    r"\bTransaction\b.*?(?:\bp50\b|\b50th\b).*?"
    r"(?:\bp90\b|\b90th\b).*?(?:\bp99\b|\b99th\b)",
    re.IGNORECASE | re.DOTALL,
)
_STREAM_BANNER = re.compile(r"\bTCP\s+STREAM\s+TEST\b", re.IGNORECASE)
_STREAM_HEADING = re.compile(r"\bThroughput[ \t]*$", re.IGNORECASE | re.MULTILINE)

Metric = Literal["rtt", "throughput"]


def _finite_number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class LinkProfile:
    """One direction's configured delay, jitter and rate."""

    delay_ms: float
    jitter_ms: float
    rate_mbps: float

    def __post_init__(self):
        values = (self.delay_ms, self.jitter_ms, self.rate_mbps)
        if not all(_finite_number(value) for value in values):
            raise ValueError("static link profile values must be finite numbers")
        for duration in (self.delay_ms, self.jitter_ms):
            if duration != 0 and not 1 <= duration * 1_000_000 < 2**63:
                raise ValueError("static link delay and jitter must fit netem nanoseconds")
        if self.delay_ms == 0 and self.jitter_ms != 0:
            raise ValueError("static link jitter requires a positive delay")
        if not 1 <= self.rate_mbps * 125_000 < 2**64:
            raise ValueError("static link rate must fit a positive tc rate in bytes per second")


@dataclass(frozen=True)
class EndpointPair:
    """One exact endpoint pair and its separately configured directions."""

    first_vm_id: int
    second_vm_id: int
    forward: LinkProfile
    reverse: LinkProfile


@dataclass(frozen=True)
class DirectedLink:
    """Exact source and destination, with an optional static egress profile."""

    source: GuestAllocation
    target: GuestAllocation
    profile: LinkProfile | None
    ordinary_target_tier: str | None = None


def _vm_index(rows, label):
    indexed = {}
    for row in rows:
        if not is_int(row.vm_id) or row.vm_id < 1 or row.vm_id in indexed:
            raise ValueError(f"{label} VM IDs must be positive and unique")
        indexed[row.vm_id] = row
    return indexed


def _destination(guest):
    address = IPv4Address(guest.ip)
    if str(address) != guest.ip or address.is_unspecified or address.is_loopback or (
        address.is_multicast or int(address) == 2**32 - 1
    ):
        raise ValueError(f"VM {guest.vm_id} requires a canonical unicast IPv4 address")
    return guest.ip


def _peer_profiles(resources, pairs):
    result, used = {}, set()
    for pair in pairs:
        first, second = pair.first_vm_id, pair.second_vm_id
        ids = (first, second)
        if first == second or any(not is_int(vm_id) or vm_id in used for vm_id in ids):
            raise ValueError("endpoint pairs must be one-to-one and contain distinct VM IDs")
        if any(vm_id not in resources or resources[vm_id].tier != "endpoint" for vm_id in ids):
            raise ValueError("endpoint pairs must use assigned endpoint VM IDs")
        if not isinstance(pair.forward, LinkProfile) or not isinstance(pair.reverse, LinkProfile):
            raise ValueError("endpoint pairs require a separate static profile in each direction")
        used.update(ids)
        result[first, second] = pair.forward
        result[second, first] = pair.reverse
    return result


def plan_static_links(
    settings: Network, resources: Sequence[Resource], allocations: Sequence[GuestAllocation],
    *, endpoint_pairs: Sequence[EndpointPair] = (),
) -> tuple[DirectedLink, ...]:
    """Expand ordinary tier profiles and only explicitly assigned endpoint pairs."""
    by_id = _vm_index(resources, "resource")
    guests = _vm_index(allocations, "allocation")
    if by_id.keys() != guests.keys() or any(vm.tier not in _TIERS for vm in resources):
        raise ValueError("link resources and guest allocations must match by VM ID and valid tier")
    if len({_destination(guest) for guest in allocations}) != len(allocations):
        raise ValueError("link guest IPv4 addresses must be unique")
    peers = _peer_profiles(by_id, endpoint_pairs)
    profiles = dict.fromkeys(_PROFILE_TIERS)
    if settings.emulation:
        if settings.wireless_preset not in _STATIC_PRESETS:
            raise ValueError(f"unsupported static link preset {settings.wireless_preset!r}")
        values = network.tc_values({
            "infrastructure": {
                **settings.overrides, "wireless_network_preset": settings.wireless_preset,
            },
        })
        profiles = {
            tiers: LinkProfile(*value) for tiers, value in zip(_PROFILE_TIERS, values)
        }

    links = []
    ids = sorted(by_id)
    for source in ids:
        for target in ids:
            if source == target:
                continue
            tiers = frozenset((by_id[source].tier, by_id[target].tier))
            if tiers in profiles:
                links.append(DirectedLink(
                    guests[source], guests[target], profiles[tiers], by_id[target].tier,
                ))
            elif (source, target) in peers:
                profile = peers[source, target] if settings.emulation else None
                links.append(DirectedLink(guests[source], guests[target], profile))
    return tuple(links)


def _index_links(links):
    indexed, guests = {}, {}
    for link in links:
        for guest in (link.source, link.target):
            vm_id = guest.vm_id
            if not is_int(vm_id) or vm_id < 1 or guests.setdefault(vm_id, guest) != guest:
                raise ValueError("directed links require one exact allocation per VM ID")
        key = (link.source.vm_id, link.target.vm_id)
        if key[0] == key[1] or key in indexed:
            raise ValueError("directed links must have unique non-self VM ID pairs")
        indexed[key] = link
    if len({_destination(guest) for guest in guests.values()}) != len(guests):
        raise ValueError("directed link guest IPv4 addresses must be unique")
    return indexed


def render_tc(
    links: Sequence[DirectedLink], interfaces: Mapping[int, str],
) -> dict[int, tuple[tuple[str, ...], ...]]:
    """Render shared ordinary tier classes and a separate class per explicit peer."""
    grouped = {}
    indexed = _index_links(links)
    for key in sorted(indexed):
        link = indexed[key]
        if link.profile is not None:
            scope = link.ordinary_target_tier if link.ordinary_target_tier is not None else key[1]
            classes = grouped.setdefault(key[0], {})
            destinations = classes.setdefault((scope, link.profile), [])
            destinations.append(f"{_destination(link.target)}/32")
    commands = {}
    for source, classes in grouped.items():
        interface = interfaces.get(source)
        if not isinstance(interface, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", interface):
            raise ValueError(f"VM {source} requires a validated tc interface")
        if len(classes) > _MAX_TC_CLASSES:
            raise ValueError(f"VM {source} exceeds the {_MAX_TC_CLASSES} tc class limit")
        argv = []
        for ordinal, ((_, profile), destinations) in enumerate(classes.items(), start=1):
            values = (profile.delay_ms, profile.jitter_ms, profile.rate_mbps)
            argv.extend(network.generate_tc_commands({}, values, destinations, ordinal,
                                                    interface=interface))
        commands[source] = tuple(tuple(command) for command in argv)
    return commands


@dataclass(frozen=True)
class NetperfProbe:
    """One command with configured RTT addition or the forward HTB class rate."""

    source_vm_id: int
    target_vm_id: int
    metric: Metric
    argv: tuple[str, ...]
    configured_added_rtt_ms: float | None = None
    configured_rate_mbps: float | None = None


@dataclass(frozen=True)
class NetperfObservation:
    """Raw outcome of a scoped client command."""

    source_vm_id: int
    target_vm_id: int
    metric: Metric
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class NetperfMeasurement:
    """One parsed successful result retaining the planned and observed records."""

    probe: NetperfProbe
    observation: NetperfObservation
    value: float
    unit: Literal["ms", "Mbps"]


def plan_netperf(
    links: Sequence[DirectedLink], *, directions: Sequence[tuple[int, int]] | None = None,
) -> tuple[NetperfProbe, ...]:
    """Scope probes to selected directions using the complete link plan for RTT."""
    indexed = _index_links(links)
    selected = tuple(indexed) if directions is None else tuple(directions)
    if any(
        not isinstance(pair, tuple) or len(pair) != 2 or not all(is_int(vm_id) for vm_id in pair)
        for pair in selected
    ) or len(set(selected)) != len(selected) or not set(selected) <= indexed.keys():
        raise ValueError("netperf directions must be unique planned links")
    probes = []
    for source, target in sorted(selected):
        link = indexed[source, target]
        forward = link.profile
        reverse = indexed.get((target, source))
        delay = None
        if forward is not None and reverse is not None and reverse.profile is not None:
            delay = forward.delay_ms + reverse.profile.delay_ms
        rate = None if forward is None else forward.rate_mbps
        rtt, throughput = network.netperf_commands((_destination(link.target),))
        probes.append(NetperfProbe(
            source, target, "rtt", tuple(rtt[0]), configured_added_rtt_ms=delay,
        ))
        probes.append(NetperfProbe(
            source, target, "throughput", tuple(throughput[0]), configured_rate_mbps=rate,
        ))
    return tuple(probes)


def _observation_key(row):
    return row.source_vm_id, row.target_vm_id, row.metric


def _numeric_row(line, columns):
    fields = re.split(r"[\s,]+", line.strip())
    if len(fields) == columns and all(_NUMBER.fullmatch(field) for field in fields):
        values = tuple(float(field) for field in fields)
        if all(math.isfinite(value) for value in values):
            return values
    return None


def _report_row(output, banner, heading, columns):
    start = banner.search(output)
    header = heading.search(output, start.end()) if start else None
    if header:
        lines = output[header.end():].strip().splitlines()
        if lines:
            last = _numeric_row(lines[-1], columns)
            if last is not None and not any(_numeric_row(line, columns) for line in lines[:-1]):
                return last
    return None


def _parse_metric(output, metric):
    payload = output.strip()
    if metric == "rtt":
        row = _numeric_row(payload, 8) if "\n" not in payload else None
        row = row or _report_row(payload, _RR_BANNER, _RR_HEADING, 8)
        value, unit = (row[1] / 1000 if row else None), "ms"
    else:
        row = _numeric_row(payload, 1)
        row = row or _report_row(payload, _STREAM_BANNER, _STREAM_HEADING, 5)
        value, unit = (row[-1] if row else None), "Mbps"
    if value is None:
        raise ValueError("unexpected netperf result format")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("netperf result must be finite and positive")
    return value, unit


def collect_observations(
    probes: Sequence[NetperfProbe], observations: Sequence[NetperfObservation],
) -> tuple[NetperfMeasurement, ...]:
    """Require one successful, parseable observation for every exact planned probe."""
    expected = {_observation_key(probe) for probe in probes}
    observed = {_observation_key(row): row for row in observations}
    if len(expected) != len(probes) or len(observed) != len(observations) or (
        expected != observed.keys()
    ):
        raise ValueError("netperf observations must cover the exact unique planned probes")
    measurements = []
    for probe in probes:
        key = _observation_key(probe)
        result = observed[key]
        if (
            not is_int(result.returncode) or result.returncode != 0
            or not isinstance(result.stdout, str) or not isinstance(result.stderr, str)
            or result.stderr.strip()
        ):
            raise ValueError(f"netperf probe {key!r} failed")
        value, unit = _parse_metric(result.stdout, probe.metric)
        measurements.append(NetperfMeasurement(probe, result, value, unit))
    return tuple(measurements)
