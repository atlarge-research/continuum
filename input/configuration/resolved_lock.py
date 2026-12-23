"""Persist and replay the canonical resolved settings and owned plan."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import hashlib
import os
from pathlib import Path
import re

from resource_manager.owned_plan import ExecutionPlan, build_plan, plan_snapshot

from . import selector_scope
from .descriptor_discovery import DescriptorRegistry
from .resolve_experiment import resolve_documents
from .resolved_experiment import ModuleSelection, ResolvedExperiment, SourceIdentity
from .resume_contract import hash_resume_contract
from .runtime_receipt import (
    ReceiptDurabilityError as LockDurabilityError,
    canonical_json as _canonical,
    read_json_object,
    write_private_receipt,
)

_KIND = "ContinuumExperimentLock"
_VERSION = 2
_SOURCE_ROLES = ("experiment", "environment", "software")


@dataclass(frozen=True)
class PreparedLock:
    """Owned plan and deterministic lock bytes derived together from one experiment."""

    plan: ExecutionPlan
    serialized: bytes
    resume_fingerprint: str
    experiment: ResolvedExperiment = field(repr=False, compare=False)


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _source_receipts(sources: tuple[SourceIdentity, ...]) -> list[dict]:
    if len(sources) != len(_SOURCE_ROLES):
        raise ValueError("lock sources must contain three ordered document identities")
    receipts = [
        {"role": role, "path": str(source.path), "sha256": source.sha256}
        for role, source in zip(_SOURCE_ROLES, sources)
    ]
    _read_sources(receipts)
    return receipts


def _read_sources(value) -> tuple[SourceIdentity, ...]:
    if not isinstance(value, list) or len(value) != len(_SOURCE_ROLES):
        raise ValueError("lock sources must contain three ordered document identities")
    sources = []
    for expected_role, row in zip(_SOURCE_ROLES, value):
        if (
            not isinstance(row, dict)
            or set(row) != {"role", "path", "sha256"}
            or row["role"] != expected_role
        ):
            raise ValueError(f"lock sources must include {expected_role} in canonical order")
        name, sha256 = row["path"], row["sha256"]
        if not isinstance(name, str) or "\x00" in name:
            raise ValueError(f"lock sources.{expected_role}.path must be an absolute lexical path")
        path = Path(name)
        if path.anchor != "/" or str(path) != name or ".." in path.parts:
            raise ValueError(f"lock sources.{expected_role}.path must be an absolute lexical path")
        if not isinstance(sha256, str) or not re.fullmatch("[0-9a-f]{64}", sha256):
            raise ValueError(f"lock sources.{expected_role}.sha256 must be lowercase SHA-256")
        sources.append(SourceIdentity(path, sha256))
    return tuple(sources)


def _selection(module: ModuleSelection, resources: dict[int, dict]) -> dict:
    clauses = _plain(module.selector.clauses)
    # A single-clause software union and a plain match have distinct selector IDs.
    match_selector, match_id = selector_scope.canonical_selector(clauses[0])
    if len(clauses) == 1 and module.selector.id == match_id:
        assign_to, canonical = {"match": clauses[0]}, match_selector
    else:
        assign_to = {"any_of": clauses}
        canonical, _ = selector_scope.canonical_selector_union(clauses)
    vm_ids = list(module.assigned_vm_ids)
    return {
        "id": module.id,
        "type": module.descriptor.name,
        "assign_to": assign_to,
        "config": _plain(module.config),
        "selector": canonical,
        "selector_id": module.selector.id,
        "resolved_vm_ids": vm_ids,
        "scope_identities": selector_scope.build_scope_identities(
            resources, vm_ids, module.selector.id
        ),
    }


def _settings(experiment: ResolvedExperiment) -> dict:
    infrastructure = experiment.infrastructure
    resources = {
        vm.vm_id: {
            "vm_id": vm.vm_id,
            "cluster_id": vm.cluster_id,
            "tier": vm.tier,
            "index_in_cluster": vm.index_in_cluster,
            "tags": dict(vm.tags),
            "spec": asdict(vm.spec),
        }
        for vm in infrastructure.resources
    }
    settings = {
        "run": {
            "targets": list(experiment.run.targets),
            "registry_refresh": experiment.run.registry_refresh,
            "prepare_for_resume": experiment.run.prepare_for_resume,
            "required_prior_phase": experiment.run.required_prior_phase,
        },
        "infrastructure": {
            "clusters": [
                {"id": cluster.id, "tier": cluster.tier, "resources": {"vms": {
                    "count": cluster.count, "spec": asdict(cluster.spec),
                }}}
                for cluster in infrastructure.clusters
            ],
            "network": {
                "emulation": infrastructure.network.emulation,
                "wireless_preset": infrastructure.network.wireless_preset,
                "overrides": _plain(infrastructure.network.overrides),
            },
            "resources": list(resources.values()),
        },
        "provider": {
            "name": experiment.provider.descriptor.name,
            "config": _plain(experiment.provider.config),
        },
        "software": {
            "modules": [_selection(module, resources) for module in experiment.software]
        },
        "capability_bindings": [
            {
                "consumer": _owner(binding.consumer),
                "capability": binding.capability,
                "providers": [_owner(provider) for provider in binding.providers],
            }
            for binding in experiment.capability_bindings
        ],
    }
    if infrastructure.network.endpoint_pairs:
        settings["infrastructure"]["network"]["endpoint_pairs"] = [
            asdict(pair) for pair in infrastructure.network.endpoint_pairs
        ]
    if infrastructure.network.trace_pair is not None:
        settings['infrastructure']['network']['trace_pair'] = asdict(
            infrastructure.network.trace_pair)
    if experiment.benchmark is not None:
        benchmark = _selection(experiment.benchmark, resources)
        benchmark["tags"] = dict(experiment.benchmark.tags)
        settings["benchmark"] = benchmark
    return settings


def _owner(identity) -> dict:
    return {"kind": identity.kind.name.lower(), "id": identity.id}


def _resume_fingerprint(settings: dict, plan: dict) -> str:
    provider = dict(settings["provider"]["config"])
    provider.pop("delete_on_exit", None)
    software_plan = next(phase for phase in plan["phases"] if phase["phase"] == "software")
    return hash_resume_contract(
        {
            "provider": {"name": settings["provider"]["name"], "config": provider},
            "infrastructure": settings["infrastructure"],
            "software": sorted(settings["software"]["modules"], key=lambda module: module["id"]),
            "software_plan": software_plan,
            "software_bindings": [
                binding for binding in settings["capability_bindings"]
                if binding["consumer"]["kind"] == "software"
            ],
        }
    )


def prepare_lock(experiment: ResolvedExperiment) -> PreparedLock:
    """Prepare the plan and reproducibility receipt without reading source files."""
    plan = build_plan(experiment)
    settings = _settings(experiment)
    snapshot = plan_snapshot(plan)
    fingerprint = _resume_fingerprint(settings, snapshot)
    payload = {
        "sources": _source_receipts(experiment.sources),
        "settings": settings,
        "plan": snapshot,
        "resume_fingerprint": fingerprint,
    }
    document = {
        "kind": _KIND,
        "schema_version": _VERSION,
        "payload_sha256": hashlib.sha256(_canonical(payload)).hexdigest(),
        "payload": payload,
    }
    return PreparedLock(plan, _canonical(document) + b"\n", fingerprint, experiment)


def write_lock(path: os.PathLike[str], experiment: ResolvedExperiment) -> PreparedLock:
    """Atomically publish a private lock and return the plan whose bytes were written."""
    prepared = prepare_lock(experiment)
    write_private_receipt(Path(path), prepared.serialized, "lock")
    return prepared


def _intent(settings: dict) -> tuple[dict, dict, dict]:
    """Extract just user intent for the same validation used by normal composition."""
    run = settings["run"]
    infrastructure = settings["infrastructure"]
    experiment = {
        "run": {key: run[key] for key in ("targets", "registry_refresh", "prepare_for_resume")},
        "infrastructure": {key: infrastructure[key] for key in ("clusters", "network")},
    }
    keys = ("id", "type", "assign_to", "config")
    if "benchmark" in settings:
        benchmark = settings["benchmark"]
        experiment["benchmark"] = {key: benchmark[key] for key in keys + ("tags",)}
    software = {
        "modules": [
            {key: module[key] for key in keys} for module in settings["software"]["modules"]
        ]
    }
    return deepcopy((experiment, {"provider": settings["provider"]}, {"software": software}))


def load_lock(
    path: Path, *, descriptors: DescriptorRegistry | None = None
) -> tuple[ResolvedExperiment, ExecutionPlan]:
    """Replay with installed descriptors and the original source context, entirely offline."""
    path = Path(path)
    document = read_json_object(path, f"schema v{_VERSION} lock")
    return replay_lock(document, label=str(path), descriptors=descriptors)


def replay_lock(
    document: dict, *, label: str = "lock", descriptors: DescriptorRegistry | None = None
) -> tuple[ResolvedExperiment, ExecutionPlan]:
    """Recompute an already decoded lock without opening its original path."""
    prepared = replay_prepared_lock(document, label=label, descriptors=descriptors)
    return prepared.experiment, prepared.plan


def replay_prepared_lock(
    document: dict, *, label: str = "lock", descriptors: DescriptorRegistry | None = None
) -> PreparedLock:
    """Return the checked plan, fingerprint and canonical bytes together for resume."""
    if not isinstance(document, dict):
        raise ValueError(f"{label}: lock must be a mapping")
    if document.get("kind") != _KIND:
        raise ValueError(f"{label}: expected kind {_KIND}")
    version = document.get("schema_version")
    if type(version) is not int or version != _VERSION:
        raise ValueError(f"{label}: unsupported lock schema_version; expected {_VERSION}")
    payload = document.get("payload")
    if not isinstance(payload, dict):
        raise ValueError(f"{label}: lock payload must be a mapping")
    actual = hashlib.sha256(_canonical(payload)).hexdigest()
    if document.get("payload_sha256") != actual:
        raise ValueError(f"{label}: lock payload checksum mismatch")
    sources = _read_sources(payload.get("sources"))
    try:
        experiment, environment, software = _intent(payload["settings"])
    except (KeyError, TypeError) as exc:
        raise ValueError(f"{label}: invalid lock settings") from exc
    resolved = resolve_documents(
        experiment, environment, software, sources, descriptors=descriptors
    )
    recomputed = prepare_lock(resolved)
    if _canonical(document) + b"\n" != recomputed.serialized:
        raise ValueError(f"{label}: lock differs from recomputed settings or plan")
    return recomputed
