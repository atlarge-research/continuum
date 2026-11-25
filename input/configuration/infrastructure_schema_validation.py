"""Infrastructure-domain schema validation helpers."""

from __future__ import annotations

from pathlib import Path
import os

from . import validation_utils
from .resolved_experiment import EndpointPair, LinkProfile, TraceFile, TracePair
from .replay_inputs import BUILTIN_TRACE_PAIRS

_fail = validation_utils.fail
_fail_unknown_keys = validation_utils.fail_unknown_keys
_is_int = validation_utils.is_int
_is_float_representable_number = validation_utils.is_float_representable_number


def _validate_link_profile(value, path: Path, prefix: str) -> LinkProfile:
    """Normalize one complete directional profile and retain source diagnostics."""
    if not isinstance(value, dict):
        _fail(path, prefix, "must be a mapping")
    fields = {"delay_ms", "jitter_ms", "rate_mbps"}
    _fail_unknown_keys(path, prefix, value, fields)
    for key in sorted(fields):
        if key not in value or not _is_float_representable_number(value[key]):
            _fail(path, f"{prefix}.{key}", "must be finite number representable as float")
    try:
        return LinkProfile(**{key: float(value[key]) for key in fields})
    except ValueError as exc:
        raise ValueError(f"{path}: {prefix}: {exc}") from exc


def _validate_endpoint_pairs(value, path: Path, prefix: str) -> tuple[EndpointPair, ...]:
    """Validate explicit one-to-one pairs before binding to planned resources."""
    if not isinstance(value, list):
        _fail(path, prefix, "must be a list")
    pairs, used = [], set()
    for index, row in enumerate(value):
        key = f"{prefix}[{index}]"
        if not isinstance(row, dict):
            _fail(path, key, "must be a mapping")
        _fail_unknown_keys(path, key, row, {"first_vm_id", "second_vm_id", "forward", "reverse"})
        for name in ("first_vm_id", "second_vm_id"):
            if not _is_int(row.get(name)) or row[name] < 1:
                _fail(path, f"{key}.{name}", "must be integer >= 1")
        first, second = row["first_vm_id"], row["second_vm_id"]
        if first == second or first in used or second in used:
            _fail(path, key, "endpoint pairs must be one-to-one and contain distinct VM IDs")
        forward = _validate_link_profile(row.get("forward"), path, f"{key}.forward")
        reverse = _validate_link_profile(row.get("reverse"), path, f"{key}.reverse")
        pairs.append(EndpointPair(first, second, forward, reverse))
        used.update((first, second))
    return tuple(pairs)


def _validate_trace_file(value, path: Path, prefix: str, *, coordinator: bool) -> TraceFile:
    """Validate identity lexically; offline lock replay must not read original trace bytes."""
    if not isinstance(value, dict):
        _fail(path, prefix, 'must be a path/sha256 mapping')
    _fail_unknown_keys(path, prefix, value, {'path', 'sha256'})
    try:
        record = TraceFile(value.get('path'), value.get('sha256'))
    except ValueError as exc:
        raise ValueError(f'{path}: {prefix}: {exc}') from exc
    if coordinator:
        # Custom inputs belong to the coordinator and are later staged on guests.
        # abspath normalizes lexically without resolving symlinks or requiring the file.
        source = Path(record.path).expanduser()
        if not source.is_absolute():
            source = path.parent/source
        record = TraceFile(os.path.abspath(source), record.sha256)
    return record


def _validate_trace_pair(network, path: Path, prefix: str) -> TracePair | None:
    """Materialize fixed guest assets or an explicit custom coordinator input pair."""
    preset = network['wireless_preset']
    replay = preset.endswith('_mahimahi')
    if not replay:
        if 'trace_pair' in network:
            _fail(path, f'{prefix}.trace_pair', 'requires a replay wireless_preset')
        return None
    if preset not in BUILTIN_TRACE_PAIRS and preset != 'custom_mahimahi':
        _fail(path, f'{prefix}.wireless_preset', 'unknown replay preset')
    if not network['emulation']:
        _fail(path, f'{prefix}.emulation', 'must be true for replay')
    expected = BUILTIN_TRACE_PAIRS.get(preset)
    if 'trace_pair' not in network and expected is not None:
        return expected
    value = network.get('trace_pair')
    key = f'{prefix}.trace_pair'
    if not isinstance(value, dict):
        _fail(path, key, 'requires explicit uplink/downlink mappings')
    _fail_unknown_keys(path, key, value, {'uplink', 'downlink'})
    pair = TracePair(*(
        _validate_trace_file(value.get(direction), path, f'{key}.{direction}',
                             coordinator=expected is None)
        for direction in ('uplink', 'downlink')
    ))
    if expected is not None and pair != expected:
        _fail(path, key, 'differs from fixed preset paths/checksums; use custom_mahimahi')
    return pair


def validate_network(
    network: dict,
    path: Path,
    prefix: str,
    network_override_keys: set[str],
    network_override_numeric_keys: tuple[str, ...],
    network_override_string_keys: tuple[str, ...],
    *,
    allow_endpoint_pairs: bool = False,
    allow_trace_pair: bool = False,
) -> dict:
    if not isinstance(network, dict):
        _fail(path, prefix, "must be a mapping")
    allowed = {"emulation", "wireless_preset", "overrides"}
    if allow_endpoint_pairs:
        allowed.add("endpoint_pairs")
    if allow_trace_pair:
        allowed.add('trace_pair')
    _fail_unknown_keys(path, prefix, network, allowed)

    emulation = network.get("emulation", False)
    if not isinstance(emulation, bool):
        _fail(path, "%s.emulation" % (prefix), "must be boolean")

    wireless_preset = network.get("wireless_preset", "4g")
    if not isinstance(wireless_preset, str) or not wireless_preset.strip():
        _fail(path, "%s.wireless_preset" % (prefix), "must be a non-empty string")

    if "overrides" in network and network["overrides"] is None:
        _fail(path, "%s.overrides" % (prefix), "must be a mapping")
    overrides = network.get("overrides", {})
    if not isinstance(overrides, dict):
        _fail(path, "%s.overrides" % (prefix), "must be a mapping")

    normalized_overrides = {}
    for key, value in overrides.items():
        key_path = "%s.overrides.%s" % (prefix, key)
        if key not in network_override_keys:
            _fail(path, key_path, "unsupported override key")
        if key in network_override_numeric_keys and not _is_float_representable_number(value):
            _fail(path, key_path, "must be finite number representable as float")
        if key in network_override_string_keys and (
            not isinstance(value, str) or not value.strip()
        ):
            _fail(path, key_path, "must be a non-empty string")
        normalized_overrides[key] = value

    normalized = {
        "emulation": emulation,
        "wireless_preset": wireless_preset.strip(),
        "overrides": normalized_overrides,
    }
    if allow_endpoint_pairs:
        normalized["endpoint_pairs"] = _validate_endpoint_pairs(
            network.get("endpoint_pairs", []), path, f"{prefix}.endpoint_pairs"
        )
    if allow_trace_pair:
        normalized['trace_pair'] = _validate_trace_pair({**network, **normalized}, path, prefix)
    return normalized


def validate_vm_spec(
    spec: dict,
    count: int,
    path: Path,
    prefix: str,
    default_tier_cpu_cores: int,
    default_tier_memory_gb: float,
    default_tier_cpu_quota: float,
    default_tier_storage_mbps: float,
) -> dict:
    if spec is None:
        spec = {}
    if not isinstance(spec, dict):
        _fail(path, prefix, "must be a mapping")
    _fail_unknown_keys(
        path,
        prefix,
        spec,
        {"cores", "memory_gb", "cpu_quota", "storage_read_mbps", "storage_write_mbps"},
    )

    cores = spec.get("cores", default_tier_cpu_cores if count > 0 else 0)
    if not _is_int(cores) or cores < 0:
        _fail(path, "%s.cores" % (prefix), "must be integer >= 0")
    if count > 0 and cores < 1:
        _fail(path, "%s.cores" % (prefix), "must be integer >= 1 when count > 0")

    memory_gb = spec.get("memory_gb", default_tier_memory_gb if count > 0 else 0.0)
    if not _is_float_representable_number(memory_gb) or memory_gb < 0:
        _fail(
            path,
            "%s.memory_gb" % (prefix),
            "must be finite number >= 0 representable as float",
        )

    cpu_quota = spec.get("cpu_quota", default_tier_cpu_quota if count > 0 else 0.0)
    if not _is_float_representable_number(cpu_quota) or cpu_quota < 0:
        _fail(
            path,
            "%s.cpu_quota" % (prefix),
            "must be finite number >= 0 representable as float",
        )

    storage_read_mbps = spec.get("storage_read_mbps", default_tier_storage_mbps)
    if not _is_float_representable_number(storage_read_mbps) or storage_read_mbps < 0:
        _fail(
            path,
            "%s.storage_read_mbps" % (prefix),
            "must be finite number >= 0 representable as float",
        )

    storage_write_mbps = spec.get("storage_write_mbps", default_tier_storage_mbps)
    if not _is_float_representable_number(storage_write_mbps) or storage_write_mbps < 0:
        _fail(
            path,
            "%s.storage_write_mbps" % (prefix),
            "must be finite number >= 0 representable as float",
        )

    return {
        "cores": int(cores),
        "memory_gb": float(memory_gb),
        "cpu_quota": float(cpu_quota),
        "storage_read_mbps": float(storage_read_mbps),
        "storage_write_mbps": float(storage_write_mbps),
    }


def validate_cluster(
    cluster: dict,
    path: Path,
    prefix: str,
    allowed_tiers: tuple[str, ...],
    default_tier_cpu_cores: int,
    default_tier_memory_gb: float,
    default_tier_cpu_quota: float,
    default_tier_storage_mbps: float,
) -> dict:
    if not isinstance(cluster, dict):
        _fail(path, prefix, "must be a mapping")
    _fail_unknown_keys(path, prefix, cluster, {"id", "tier", "resources"})

    cluster_id = cluster.get("id")
    if not isinstance(cluster_id, str) or not cluster_id.strip():
        _fail(path, "%s.id" % (prefix), "must be a non-empty string")
    cluster_id = cluster_id.strip()

    tier = cluster.get("tier")
    if tier not in allowed_tiers:
        _fail(path, "%s.tier" % (prefix), "must be one of %s" % (", ".join(allowed_tiers)))

    resources = cluster.get("resources")
    if not isinstance(resources, dict):
        _fail(path, "%s.resources" % (prefix), "must be a mapping")
    _fail_unknown_keys(path, "%s.resources" % (prefix), resources, {"vms"})

    vms = resources.get("vms")
    if not isinstance(vms, dict):
        _fail(path, "%s.resources.vms" % (prefix), "must be a mapping")
    _fail_unknown_keys(path, "%s.resources.vms" % (prefix), vms, {"count", "spec"})

    count = vms.get("count")
    if not _is_int(count) or count < 0:
        _fail(path, "%s.resources.vms.count" % (prefix), "must be integer >= 0")

    spec = validate_vm_spec(
        vms.get("spec"),
        count,
        path,
        "%s.resources.vms.spec" % (prefix),
        default_tier_cpu_cores,
        default_tier_memory_gb,
        default_tier_cpu_quota,
        default_tier_storage_mbps,
    )
    return {
        "id": cluster_id,
        "tier": tier,
        "resources": {
            "vms": {
                "count": int(count),
                "spec": spec,
            }
        },
    }


def validate_infrastructure(
    infrastructure: dict,
    path: Path,
    prefix: str,
    allowed_tiers: tuple[str, ...],
    network_override_keys: set[str],
    network_override_numeric_keys: tuple[str, ...],
    network_override_string_keys: tuple[str, ...],
    default_tier_cpu_cores: int,
    default_tier_memory_gb: float,
    default_tier_cpu_quota: float,
    default_tier_storage_mbps: float,
    build_tagged_resources,
    allow_derived: bool = False,
):
    if not isinstance(infrastructure, dict):
        _fail(path, prefix, "must be a mapping")
    for misplaced_key in ("image_prefetch", "registry_refresh"):
        if misplaced_key in infrastructure:
            _fail(
                path,
                "%s.%s" % (prefix, misplaced_key),
                "is not supported in infrastructure domain; use run.registry_refresh",
            )
    allowed = {"clusters", "network"}
    if allow_derived:
        allowed.add("resources")
    _fail_unknown_keys(path, prefix, infrastructure, allowed)

    clusters = infrastructure.get("clusters")
    if not isinstance(clusters, list) or not clusters:
        _fail(path, "%s.clusters" % (prefix), "must be a non-empty list")

    normalized_clusters = []
    cluster_ids = set()
    for index, cluster in enumerate(clusters):
        cluster_prefix = "%s.clusters[%s]" % (prefix, index)
        normalized_cluster = validate_cluster(
            cluster,
            path,
            cluster_prefix,
            allowed_tiers,
            default_tier_cpu_cores,
            default_tier_memory_gb,
            default_tier_cpu_quota,
            default_tier_storage_mbps,
        )
        cluster_id = normalized_cluster["id"]
        if cluster_id in cluster_ids:
            _fail(path, "%s.id" % (cluster_prefix), "duplicate cluster id '%s'" % (cluster_id))
        cluster_ids.add(cluster_id)
        normalized_clusters.append(normalized_cluster)

    if "network" in infrastructure and infrastructure["network"] is None:
        _fail(path, "%s.network" % (prefix), "must be a mapping")
    normalized_network = validate_network(
        infrastructure.get("network", {}),
        path,
        "%s.network" % (prefix),
        network_override_keys,
        network_override_numeric_keys,
        network_override_string_keys,
    )
    from . import legacy_projection

    legacy_projection.aggregate_clusters_for_legacy(normalized_clusters, allowed_tiers)
    infrastructure["clusters"] = normalized_clusters
    infrastructure["network"] = normalized_network
    infrastructure["resources"] = build_tagged_resources(normalized_clusters)
