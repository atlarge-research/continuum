"""Read-only configuration consumed by the planner and runtime."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from .descriptor_discovery import ModuleDescriptor, ModuleKind

Phase = Literal["infrastructure", "software", "benchmark"]


def freeze(value):
    """Freeze JSON-shaped values before sharing module options with consumers."""
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("mapping keys must be strings")
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    value_type = type(value)
    if value is None or value_type in (str, int, bool):
        return value
    if value_type is float and math.isfinite(value):
        return value
    raise ValueError(f"unsupported resolved option value {value!r}")


@dataclass(frozen=True)
class Run:
    """Ordered requested phases and the prerequisite retained phase, if any."""

    targets: tuple[Phase, ...]
    registry_refresh: Literal["missing", "all"]
    prepare_for_resume: bool
    required_prior_phase: Phase | None


@dataclass(frozen=True)
class VmSpec:
    """Resolved capacity and limits for an individual VM."""

    cores: int
    memory_gb: float
    cpu_quota: float
    storage_read_mbps: float
    storage_write_mbps: float


@dataclass(frozen=True)
class Cluster:
    """Named group of VMs with a shared spec."""

    id: str
    tier: str
    count: int
    spec: VmSpec


@dataclass(frozen=True)
class Resource:
    """One planned guest, identified independently of its eventual placement."""

    vm_id: int
    cluster_id: str
    tier: str
    index_in_cluster: int
    spec: VmSpec
    tags: Mapping[str, str]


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


def _finite_number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class EndpointPair:
    """One exact endpoint pair and its separately configured directions."""

    first_vm_id: int
    second_vm_id: int
    forward: LinkProfile
    reverse: LinkProfile


@dataclass(frozen=True)
class TraceFile:
    """One immutable trace input; staging verifies its bytes before runtime effects."""

    path: str
    sha256: str

    def __post_init__(self):
        if (not isinstance(self.path, str) or not self.path.strip()
            or '\x00' in self.path or '://' in self.path):
            raise ValueError('trace path must be a nonempty local path without NUL')
        if (not isinstance(self.sha256, str)
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', self.sha256)):
            raise ValueError('trace sha256 must be a canonical sha256 digest')


@dataclass(frozen=True)
class TracePair:
    """Distinct direction names preserve uplink/downlink identity in resolved locks."""

    uplink: TraceFile
    downlink: TraceFile

    def __post_init__(self):
        if not isinstance(self.uplink, TraceFile) or not isinstance(self.downlink, TraceFile):
            raise ValueError('trace pair requires typed uplink and downlink inputs')


@dataclass(frozen=True)
class Network:
    """Guest network settings carried into planning."""

    emulation: bool
    wireless_preset: str
    overrides: Mapping[str, str | float]
    endpoint_pairs: tuple[EndpointPair, ...] = ()
    trace_pair: TracePair | None = None


@dataclass(frozen=True)
class Infrastructure:
    """Requested clusters, their resources, and shared network settings."""

    clusters: tuple[Cluster, ...]
    resources: tuple[Resource, ...]
    network: Network


@dataclass(frozen=True)
class Selector:
    """One exact-match clause or a canonical union of software clauses."""

    id: str
    clauses: tuple[Mapping[str, str], ...]


@dataclass(frozen=True)
class ProviderSelection:
    """The selected infrastructure provider and its validated options."""

    descriptor: ModuleDescriptor
    config: Mapping[str, object]


@dataclass(frozen=True)
class ModuleSelection:
    """A selected software or benchmark instance and its assigned resources."""

    id: str
    descriptor: ModuleDescriptor
    selector: Selector
    assigned_vm_ids: tuple[int, ...]
    config: Mapping[str, object]
    tags: Mapping[str, str]


@dataclass(frozen=True)
class SourceIdentity:
    """Origin and content digest of a composed YAML document."""

    path: Path
    sha256: str


@dataclass(frozen=True)
class ModuleIdentity:
    """An instance identity in the namespace of its module kind."""

    kind: ModuleKind
    id: str


@dataclass(frozen=True)
class CapabilityBinding:
    """Explicit selected providers that satisfy one consumer requirement."""

    consumer: ModuleIdentity
    capability: str
    providers: tuple[ModuleIdentity, ...]


@dataclass(frozen=True)
class ResolvedExperiment:
    """Composed configuration consumed by planning and runtime."""

    run: Run
    infrastructure: Infrastructure
    provider: ProviderSelection
    software: tuple[ModuleSelection, ...]
    benchmark: ModuleSelection | None
    sources: tuple[SourceIdentity, ...]
    capability_bindings: tuple[CapabilityBinding, ...]
