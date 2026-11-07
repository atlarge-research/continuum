"""Resolve explicit module requirements against selected capabilities and VM scopes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .descriptor_discovery import CapabilityRequirement, ModuleDescriptor, ModuleKind
from .resolved_experiment import (
    CapabilityBinding,
    ModuleIdentity,
    ModuleSelection,
    ProviderSelection,
    Resource,
)
from .selector_scope import selector_matches


@dataclass(frozen=True)
class _Candidate:
    identity: ModuleIdentity
    descriptor: ModuleDescriptor
    vm_ids: frozenset[int]


def _candidate(module: ModuleSelection) -> _Candidate:
    return _Candidate(
        ModuleIdentity(module.descriptor.kind, module.id),
        module.descriptor,
        frozenset(module.assigned_vm_ids),
    )


def _providers(
    consumer: _Candidate,
    requirement: CapabilityRequirement,
    candidates: tuple[_Candidate, ...],
    resources: tuple[Resource, ...],
) -> tuple[ModuleIdentity, ...]:
    providers = sorted(
        (
            provider
            for provider in candidates
            if provider.identity != consumer.identity
            and requirement.capability in provider.descriptor.provides
        ),
        key=lambda provider: (provider.identity.id, provider.identity.kind.value),
    )
    if requirement.scope == "experiment":
        return tuple(provider.identity for provider in providers[:1])
    if requirement.scope == "assignment":
        return tuple(
            provider.identity for provider in providers if provider.vm_ids & consumer.vm_ids
        )[:1]

    match = dict(requirement.match)
    uncovered = {vm.vm_id for vm in resources if selector_matches(vm.tags, match)}
    if not uncovered:
        return ()
    covering = []
    for provider in providers:
        if uncovered & provider.vm_ids:
            uncovered.difference_update(provider.vm_ids)
            covering.append(provider.identity)
        if not uncovered:
            return tuple(covering)
    return ()


def _resolve_batch(
    pending: tuple[_Candidate, ...],
    available: tuple[_Candidate, ...],
    resources: tuple[Resource, ...],
    path: Path,
) -> tuple[tuple[_Candidate, ...], tuple[CapabilityBinding, ...]]:
    remaining = sorted(pending, key=lambda consumer: consumer.identity.id)
    candidates = available + pending
    for consumer in remaining:
        for requirement in consumer.descriptor.requires:
            if not _providers(consumer, requirement, candidates, resources):
                raise ValueError(
                    f"{path}: {consumer.identity.id!r} requires {requirement.capability!r}"
                    f" in its {requirement.scope} scope"
                )

    bindings = []
    while remaining:
        for consumer in remaining:
            proposed = [
                CapabilityBinding(
                    consumer.identity,
                    requirement.capability,
                    _providers(consumer, requirement, available, resources),
                )
                for requirement in consumer.descriptor.requires
            ]
            if all(binding.providers for binding in proposed):
                available += (consumer,)
                bindings.extend(proposed)
                remaining.remove(consumer)
                break
        else:
            names = ", ".join(consumer.identity.id for consumer in remaining)
            raise ValueError(f"{path}: dependency cycle involving {names}")
    return available, tuple(bindings)


def resolve_dependencies(
    provider: ProviderSelection,
    software: tuple[ModuleSelection, ...],
    benchmark: ModuleSelection | None,
    resources: tuple[Resource, ...],
    path: Path,
) -> tuple[CapabilityBinding, ...]:
    """Bind dependencies in feasible order, with software preceding benchmark."""
    infrastructure = _Candidate(
        ModuleIdentity(ModuleKind.INFRASTRUCTURE, provider.descriptor.name),
        provider.descriptor,
        frozenset(vm.vm_id for vm in resources),
    )
    _, infrastructure_bindings = _resolve_batch((infrastructure,), (), resources, path)
    available, software_bindings = _resolve_batch(
        tuple(_candidate(module) for module in software),
        (infrastructure,),
        resources,
        path,
    )
    benchmark_batch = (_candidate(benchmark),) if benchmark is not None else ()
    _, benchmark_bindings = _resolve_batch(benchmark_batch, available, resources, path)
    return infrastructure_bindings + software_bindings + benchmark_bindings
