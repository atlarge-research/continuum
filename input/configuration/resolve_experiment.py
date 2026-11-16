"""Compose and validate a BR23 experiment without creating runtime state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import json
from pathlib import Path

from . import infrastructure_schema_validation as infrastructure_schema
from . import (
    run_schema_validation,
    selector_resolution,
    selector_scope,
    validation_utils,
    yaml_io,
)
from .descriptor_discovery import DescriptorRegistry, ModuleDescriptor, ModuleKind, discover_modules
from .module_dependencies import resolve_dependencies
from .resolved_experiment import (
    Cluster,
    Infrastructure,
    ModuleSelection,
    Network,
    ProviderSelection,
    ResolvedExperiment,
    Resource,
    Run,
    Selector,
    SourceIdentity,
    VmSpec,
    freeze,
)

_PHASES = ("infrastructure", "software", "benchmark")
_TIERS = ("cloud", "edge", "endpoint")
_NETWORK_NUMERIC_KEYS = tuple(
    f"{link}_{metric}"
    for link in ("cloud", "edge", "cloud_edge", "cloud_endpoint", "edge_endpoint")
    for metric in ("latency_avg", "latency_var", "throughput")
)
_NETWORK_STRING_KEYS = ("cloud_location", "edge_location")

_fail = validation_utils.fail


def _mapping(value, path: Path, key: str, allowed: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        _fail(path, key, "must be a mapping")
    if allowed is not None:
        validation_utils.fail_unknown_keys(path, key, value, allowed)
    return value


def _text(value, path: Path, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(path, key, "must be a non-empty string")
    return value.strip()


def _load(path: Path, kind: str, allowed: set[str]) -> tuple[dict, SourceIdentity]:
    data, sha256 = yaml_io.load_yaml_source(path)
    _mapping(data, path, "", allowed | {"schema_version", "kind"})
    if data.get("kind") != kind:
        _fail(path, "kind", f"must be {kind}")
    if not validation_utils.is_int(data.get("schema_version")) or data["schema_version"] != 1:
        _fail(path, "schema_version", "must be integer 1")
    return data, SourceIdentity(path, sha256)


def _resolve_run(value, path: Path) -> Run:
    run = _mapping(value, path, "run", {"targets", "registry_refresh", "prepare_for_resume"})
    if not isinstance(run.get("targets"), list) or not run["targets"]:
        _fail(path, "run.targets", "must be a non-empty list")
    selected = run_schema_validation.normalize_targets(run["targets"], path, "run", set(_PHASES))
    targets = tuple(phase for phase in _PHASES if phase in selected)
    if targets == ("infrastructure", "benchmark"):
        _fail(path, "run.targets", "fresh benchmark execution requires the software phase")
    prepare = run.get("prepare_for_resume", False)
    if not isinstance(prepare, bool):
        _fail(path, "run.prepare_for_resume", "must be boolean")
    if prepare and targets != ("infrastructure",):
        _fail(path, "run.prepare_for_resume", "is only valid for infrastructure-only runs")
    refresh = _text(run.get("registry_refresh", "missing"), path, "run.registry_refresh").lower()
    if refresh not in {"missing", "all"}:
        _fail(path, "run.registry_refresh", "must be one of all, missing")
    prior = _PHASES[_PHASES.index(targets[0]) - 1] if targets[0] != "infrastructure" else None
    return Run(targets, refresh, prepare, prior)


def _resolve_infrastructure(value, path: Path) -> Infrastructure:
    prefix = "infrastructure"
    data = _mapping(value, path, prefix, {"clusters", "network"})
    clusters = data.get("clusters")
    if not isinstance(clusters, list) or not clusters:
        _fail(path, "infrastructure.clusters", "must be a non-empty list")
    cluster_records = {}
    for index, cluster in enumerate(clusters):
        key = f"infrastructure.clusters[{index}]"
        row = infrastructure_schema.validate_cluster(cluster, path, key, _TIERS, 1, 1.0, 1.0, 0.0)
        cluster_id = row["id"]
        if cluster_id in cluster_records:
            _fail(path, f"{key}.id", f"duplicate cluster id {cluster_id!r}")
        vms = row["resources"]["vms"]
        cluster_records[cluster_id] = Cluster(
            cluster_id, row["tier"], vms["count"], VmSpec(**vms["spec"])
        )
    ordered = tuple(cluster_records[key] for key in sorted(cluster_records))
    resources = []
    for cluster in ordered:
        tags = freeze({"tier": cluster.tier, "cluster": cluster.id})
        for index in range(cluster.count):
            resources.append(
                Resource(
                    len(resources) + 1,
                    cluster.id,
                    cluster.tier,
                    index,
                    cluster.spec,
                    tags,
                )
            )
    network = infrastructure_schema.validate_network(
        data.get("network", {}),
        path,
        "infrastructure.network",
        set(_NETWORK_NUMERIC_KEYS + _NETWORK_STRING_KEYS),
        _NETWORK_NUMERIC_KEYS,
        _NETWORK_STRING_KEYS,
        allow_endpoint_pairs=True,
        allow_trace_pair=True,
    )
    by_id = {vm.vm_id: vm for vm in resources}
    for index, pair in enumerate(network["endpoint_pairs"]):
        for name in ("first_vm_id", "second_vm_id"):
            vm_id = getattr(pair, name)
            if vm_id not in by_id or by_id[vm_id].tier != "endpoint":
                _fail(
                    path, f"infrastructure.network.endpoint_pairs[{index}].{name}",
                    "must identify an assigned endpoint VM",
                )
    network["endpoint_pairs"] = tuple(sorted(
        network["endpoint_pairs"], key=lambda pair: (pair.first_vm_id, pair.second_vm_id)
    ))
    network["overrides"] = freeze(network["overrides"])
    return Infrastructure(ordered, tuple(resources), Network(**network))


def _descriptor(registry: DescriptorRegistry, kind: ModuleKind, value, path: Path, key: str):
    name = _text(value, path, key)
    descriptor = registry.get((kind, name))
    if descriptor is None:
        _fail(path, key, f"unknown {kind.name.lower()} module {name!r}")
    return descriptor


def _resolve_provider(value, path: Path, registry: DescriptorRegistry) -> ProviderSelection:
    data = _mapping(value, path, "provider", {"name", "config"})
    descriptor = _descriptor(
        registry, ModuleKind.INFRASTRUCTURE, data.get("name"), path, "provider.name"
    )
    return ProviderSelection(
        descriptor, _resolve_options(data.get("config", {}), descriptor, path, "provider.config")
    )


def _resolve_options(value, descriptor: ModuleDescriptor, path: Path, key: str):
    options = descriptor.resolve_options(_mapping(value, path, key), path, key)
    if not isinstance(options, Mapping):
        _fail(path, key, "descriptor options must resolve to a mapping")
    try:
        return freeze(options)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: {key}: invalid resolved options: {exc}") from exc


def _benchmark_tags(value, path: Path) -> dict[str, str]:
    tags = {}
    for key, tag_value in _mapping(value, path, "benchmark.tags").items():
        name = _text(key, path, "benchmark.tags")
        if "." not in name or not all(name.split(".")):
            _fail(path, f"benchmark.tags.{name}", "must be a namespaced tag")
        if name in tags:
            _fail(path, f"benchmark.tags.{name}", "duplicate normalized tag")
        tags[name] = _text(tag_value, path, f"benchmark.tags.{name}")
    return tags


def _resolve_module(
    value,
    path: Path,
    key: str,
    kind: ModuleKind,
    resources: tuple[Resource, ...],
    registry: DescriptorRegistry,
) -> ModuleSelection:
    allowed = {"id", "type", "assign_to", "config"}
    if kind == ModuleKind.BENCHMARK:
        allowed.add("tags")
    data = _mapping(value, path, key, allowed)
    module_id = _text(data.get("id"), path, f"{key}.id")
    descriptor = _descriptor(registry, kind, data.get("type"), path, f"{key}.type")
    normalized, _, selector_id = selector_resolution.validate_assign_to(
        data.get("assign_to"),
        path,
        f"{key}.assign_to",
        allow_any_of=kind == ModuleKind.SOFTWARE,
    )
    clauses = [normalized["match"]] if "match" in normalized else normalized["any_of"]
    clauses.sort(key=lambda clause: json.dumps(clause, sort_keys=True))
    assigned = set()
    for clause in clauses:
        candidates = {
            vm.vm_id for vm in resources if selector_scope.selector_matches(vm.tags, clause)
        }
        if not candidates:
            _fail(
                path,
                f"{key}.assign_to",
                f"selector clause {clause!r} matches no resources",
            )
        assigned.update(candidates)
    options = _resolve_options(data.get("config"), descriptor, path, f"{key}.config")
    tags = _benchmark_tags(data.get("tags", {}), path) if kind == ModuleKind.BENCHMARK else {}
    return ModuleSelection(
        module_id,
        descriptor,
        Selector(selector_id, freeze(clauses)),
        tuple(sorted(assigned)),
        options,
        freeze(tags),
    )


def _resolve_software(
    value, path: Path, resources: tuple[Resource, ...], registry: DescriptorRegistry
) -> tuple[ModuleSelection, ...]:
    data = _mapping(value, path, "software", {"modules"})
    modules = data.get("modules")
    if not isinstance(modules, list):
        _fail(path, "software.modules", "must be a list")
    selected = tuple(
        _resolve_module(
            module,
            path,
            f"software.modules[{index}]",
            ModuleKind.SOFTWARE,
            resources,
            registry,
        )
        for index, module in enumerate(modules)
    )
    if len({module.id for module in selected}) != len(selected):
        _fail(path, "software.modules", "duplicate software id")
    if sum(module.descriptor.software_role == "orchestrator" for module in selected) > 1:
        _fail(path, "software.modules", "at most one orchestrator may be selected")
    return selected


def _apply_placement_tags(
    resources: tuple[Resource, ...], modules: tuple[ModuleSelection, ...], path: Path
) -> tuple[Resource, ...]:
    base_resources = {vm.vm_id: vm for vm in resources}
    by_id = dict(base_resources)
    for module in modules:
        emit_tags = module.descriptor.placement_tags
        if emit_tags is None:
            continue
        assigned = tuple(base_resources[vm_id] for vm_id in module.assigned_vm_ids)
        try:
            placement_tags = emit_tags(assigned, module.config)
        except ValueError as exc:
            raise ValueError(f"{path}: {module.id}: {exc}") from exc
        for vm_id, tags in placement_tags.items():
            if not validation_utils.is_int(vm_id) or vm_id not in module.assigned_vm_ids:
                _fail(path, module.id, f"placement tags target unassigned VM {vm_id!r}")
            vm = by_id[vm_id]
            for tag, value in tags.items():
                if (
                    not isinstance(tag, str)
                    or not tag.strip()
                    or not isinstance(value, str)
                    or not value.strip()
                ):
                    _fail(
                        path,
                        module.id,
                        "placement tag keys and values must be non-empty strings",
                    )
                if tag in {"tier", "cluster"} or (tag in vm.tags and vm.tags[tag] != value):
                    _fail(
                        path,
                        module.id,
                        f"conflicting placement tag {tag!r} for VM {vm_id}",
                    )
            by_id[vm_id] = replace(vm, tags=freeze(dict(vm.tags) | dict(tags)))
    return tuple(by_id.values())


def _validate_endpoint_runtime(
    run: Run, modules: tuple[ModuleSelection, ...], resources: tuple[Resource, ...], path: Path
) -> None:
    if run.targets == ("infrastructure",):
        return
    endpoint_ids = {vm.vm_id for vm in resources if vm.tier == "endpoint"}
    if endpoint_ids and not any(
        "capability.endpoint_runtime" in module.descriptor.provides
        and not endpoint_ids.isdisjoint(module.assigned_vm_ids)
        for module in modules
    ):
        _fail(
            path, "software.modules",
            "an endpoint VM must be assigned to software providing capability.endpoint_runtime",
        )


def resolve_experiment(
    path: Path, *, descriptors: DescriptorRegistry | None = None
) -> ResolvedExperiment:
    """Resolve the three canonical YAML documents once into immutable settings."""
    path = Path(path).resolve()
    experiment, experiment_source = _load(
        path, "ContinuumExperiment", {"use", "run", "infrastructure", "benchmark"}
    )
    use = _mapping(experiment.get("use"), path, "use", {"environment", "software"})
    env_path = yaml_io.resolve_profile_path(
        path, "environment", _text(use.get("environment"), path, "use.environment")
    ).resolve()
    sw_path = yaml_io.resolve_profile_path(
        path, "software", _text(use.get("software"), path, "use.software")
    ).resolve()
    environment, env_source = _load(env_path, "ContinuumEnvironment", {"provider"})
    profile, sw_source = _load(sw_path, "ContinuumSoftware", {"software"})
    return resolve_documents(
        experiment,
        environment,
        profile,
        (experiment_source, env_source, sw_source),
        descriptors=descriptors,
    )


def resolve_documents(
    experiment: dict,
    environment: dict,
    profile: dict,
    sources: tuple[SourceIdentity, ...],
    *,
    descriptors: DescriptorRegistry | None = None,
) -> ResolvedExperiment:
    """Validate composed intent with its original source context, without reading files."""
    path, env_path, sw_path = (source.path for source in sources)
    registry = descriptors if descriptors is not None else discover_modules()
    run = _resolve_run(experiment.get("run"), path)
    infrastructure = _resolve_infrastructure(experiment.get("infrastructure"), path)
    provider = _resolve_provider(environment.get("provider"), env_path, registry)
    if run.prepare_for_resume and provider.descriptor.name != "qemu":
        _fail(path, "run.prepare_for_resume", "preparing retained infrastructure requires QEMU")
    if run.required_prior_phase is not None and provider.descriptor.name != "qemu":
        _fail(path, "run.targets", "omitting infrastructure requires QEMU resume")
    modules = _resolve_software(
        profile.get("software"), sw_path, infrastructure.resources, registry
    )
    resources = _apply_placement_tags(infrastructure.resources, modules, sw_path)
    infrastructure = replace(infrastructure, resources=resources)
    _validate_endpoint_runtime(run, modules, resources, sw_path)

    benchmark = None
    if "benchmark" in run.targets:
        benchmark = _resolve_module(
            experiment.get("benchmark"),
            path,
            "benchmark",
            ModuleKind.BENCHMARK,
            resources,
            registry,
        )
    elif "benchmark" in experiment:
        _fail(path, "benchmark", "requires the benchmark run target")

    bindings = resolve_dependencies(provider, modules, benchmark, resources, path)
    return ResolvedExperiment(
        run,
        infrastructure,
        provider,
        modules,
        benchmark,
        sources,
        bindings,
    )
