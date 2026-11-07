"""Build a deterministic plan of actions bound to resolved owners and guest targets."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import PurePosixPath
from typing import Union

from input.configuration import selector_scope, validation_utils
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import ImageDeclaration, validate_image_declarations
from input.configuration.resolved_experiment import (
    CapabilityBinding,
    ModuleIdentity,
    ModuleSelection,
    Phase,
    ProviderSelection,
    ResolvedExperiment,
    Resource,
    freeze,
)


@dataclass(frozen=True)
class PlaybookAction:
    """A software module's proposed guest playbook and variables."""

    playbook: str
    vm_ids: tuple[int, ...]
    extra_vars: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleInvocation:
    """Invocation of the selected provider or benchmark's dedicated phase handler."""

    vm_ids: tuple[int, ...]
    participant_capability: str | None = None


Action = Union[PlaybookAction, ModuleInvocation]


@dataclass(frozen=True)
class OwnedAction:
    """Action validated and attributed by the planner."""

    owner: ModuleIdentity
    owner_type: str
    action: Action


@dataclass(frozen=True)
class PhasePlan:
    """Ordered actions available for a phase."""

    phase: Phase
    actions: tuple[OwnedAction, ...]
    images: tuple[ImageDeclaration, ...] = ()


@dataclass(frozen=True)
class ExecutionPlan:
    """Selected targets and full phase intent for lock and resume comparison."""

    targets: tuple[Phase, ...]
    phases: tuple[PhasePlan, ...]

    @property
    def image_declarations(self) -> tuple[ImageDeclaration, ...]:
        """Return the validated obligations across the full phase intent."""
        return tuple(image for phase in self.phases for image in phase.images)


def _identity(module: ModuleSelection) -> ModuleIdentity:
    return ModuleIdentity(module.descriptor.kind, module.id)


def _software_order(
    software: tuple[ModuleSelection, ...], bindings: tuple[CapabilityBinding, ...]
) -> tuple[ModuleSelection, ...]:
    pending = {_identity(module): module for module in software}
    prerequisites = {owner: set() for owner in pending}
    for binding in bindings:
        if binding.consumer in pending:
            prerequisites[binding.consumer].update(
                provider for provider in binding.providers if provider.kind == ModuleKind.SOFTWARE
            )

    ordered = []
    completed = set()
    while pending:
        ready = [owner for owner in pending if prerequisites[owner] <= completed]
        if not ready:
            raise ValueError("Software plan has a dependency cycle or missing selected provider")
        owner = min(ready, key=lambda item: (
            pending[item].descriptor.software_role != "orchestrator", item.id,
        ))
        ordered.append(pending.pop(owner))
        completed.add(owner)
    return tuple(ordered)


def _participant_ids(
    module: ModuleSelection,
    capability: str,
    bindings: Mapping[tuple[ModuleIdentity, str], CapabilityBinding],
    selections: Mapping[ModuleIdentity, ModuleSelection],
    resources: tuple[Resource, ...],
) -> set[int]:
    requirement = next((
        requirement for requirement in module.descriptor.requires
        if requirement.capability == capability and requirement.scope == "participants"
    ), None)
    binding = bindings.get((_identity(module), capability))
    if requirement is None or binding is None:
        raise ValueError(f"{module.id}: no bound participant capability {capability!r}")
    covered = set()
    for identity in binding.providers:
        provider = selections.get(identity)
        if provider is None or capability not in provider.descriptor.provides:
            raise ValueError(f"{module.id}: invalid participant provider {identity.id!r}")
        covered.update(provider.assigned_vm_ids)
    match = dict(requirement.match)
    return {
        vm.vm_id for vm in resources
        if vm.vm_id in covered and selector_scope.selector_matches(vm.tags, match)
    }


def _validate_action(
    proposal: Action,
    phase: Phase,
    owner: ModuleIdentity,
    authorized: set[int],
) -> Action:
    if type(proposal) not in (PlaybookAction, ModuleInvocation):
        raise ValueError(f"{owner.id}: unsupported action contribution")
    if (
        not isinstance(proposal.vm_ids, tuple)
        or not proposal.vm_ids
        or not all(validation_utils.is_int(vm_id) for vm_id in proposal.vm_ids)
        or len(set(proposal.vm_ids)) != len(proposal.vm_ids)
    ):
        raise ValueError(f"{owner.id}: VM targets must be nonempty unique integer IDs")
    outside = set(proposal.vm_ids) - authorized
    if outside:
        raise ValueError(f"{owner.id}: VM targets outside action scope: {sorted(outside)}")
    vm_ids = tuple(sorted(proposal.vm_ids))
    if isinstance(proposal, ModuleInvocation):
        if phase == "software":
            raise ValueError(f"{owner.id}: software phase requires a playbook action")
        return replace(proposal, vm_ids=vm_ids)

    if phase != "software":
        raise ValueError(f"{owner.id}: playbook action requires the software phase")
    if not isinstance(proposal.playbook, str):
        raise ValueError(f"{owner.id}: playbook must be a repository-relative string")
    path = PurePosixPath(proposal.playbook)
    if (
        path.is_absolute() or ".." in path.parts or len(path.parts) < 2
        or path.parts[0] not in {"playbooks", "modules"}
        or path.suffix not in {".yml", ".yaml"}
    ):
        raise ValueError(f"{owner.id}: invalid repository-relative playbook {proposal.playbook!r}")
    if not isinstance(proposal.extra_vars, Mapping):
        raise ValueError(f"{owner.id}: playbook extra_vars must be a mapping")
    try:
        extra_vars = freeze(proposal.extra_vars)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{owner.id}: invalid playbook extra_vars: {exc}") from exc
    return PlaybookAction(path.as_posix(), vm_ids, extra_vars)


def _actions(
    selection: ProviderSelection | ModuleSelection,
    phase: Phase,
    resources: tuple[Resource, ...],
    selections: Mapping[ModuleIdentity, ModuleSelection],
    bindings: Mapping[tuple[ModuleIdentity, str], CapabilityBinding],
) -> tuple[OwnedAction, ...]:
    descriptor = selection.descriptor
    known_vm_ids = {vm.vm_id for vm in resources}
    if isinstance(selection, ProviderSelection):
        owner = ModuleIdentity(ModuleKind.INFRASTRUCTURE, descriptor.name)
        assigned = known_vm_ids
    else:
        owner = _identity(selection)
        assigned = known_vm_ids.intersection(selection.assigned_vm_ids)
    if descriptor.plan_actions is None:
        raise ValueError(f"{owner.id}: selected module is missing a planning hook")

    proposals = descriptor.plan_actions(selection, resources)
    if not isinstance(proposals, tuple):
        raise ValueError(f"{owner.id}: planning hook must return a tuple of actions")
    if phase == "benchmark" and len(proposals) != 1:
        raise ValueError(f"{owner.id}: planning hook must return exactly one benchmark invocation")
    actions = []
    for proposal in proposals:
        authorized = assigned
        if isinstance(proposal, ModuleInvocation) and proposal.participant_capability is not None:
            if phase != "benchmark" or not isinstance(selection, ModuleSelection):
                raise ValueError(f"{owner.id}: only benchmark actions may target participants")
            if not isinstance(proposal.participant_capability, str):
                raise ValueError(f"{owner.id}: participant capability must be a string")
            authorized = assigned | _participant_ids(
                selection, proposal.participant_capability, bindings, selections, resources
            )
        action = _validate_action(proposal, phase, owner, authorized)
        actions.append(OwnedAction(owner, descriptor.name, action))
    return tuple(actions)


def _owned_images(selection, resources, actions):
    callback = selection.descriptor.plan_images
    if callback is None:
        return ()
    namespace = "software.module" if selection.descriptor.kind == ModuleKind.SOFTWARE else (
        "benchmark.stage"
    )
    owner = f"{namespace}:{selection.id}"
    if selection.descriptor.kind == ModuleKind.SOFTWARE:
        targets = {vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids}
        scope = "assignment"
    else:
        targets = {vm_id for entry in actions for vm_id in entry.action.vm_ids}
        scope = "action"
    scoped_resources = tuple(vm for vm in resources if vm.vm_id in targets)
    declarations = callback(selection, owner, scoped_resources, actions)
    if not isinstance(declarations, tuple):
        raise ValueError(f"{owner}: image hook must return a tuple")
    for declaration in declarations:
        if not isinstance(declaration, ImageDeclaration) or declaration.owner != owner:
            raise ValueError(f"{owner}: invalid image owner or declaration")
        if outside := set(declaration.target_vm_ids) - targets:
            raise ValueError(f"{owner}: image targets outside {scope} scope: {sorted(outside)}")
        if declaration.source_digest is None:
            raise ValueError(f"{owner}: image declaration requires a pinned source")
    return declarations


def build_plan(experiment: ResolvedExperiment) -> ExecutionPlan:
    """Derive owned actions from the immutable experiment without touching live guests."""
    resources = experiment.infrastructure.resources
    bindings = {
        (binding.consumer, binding.capability): binding
        for binding in experiment.capability_bindings
    }
    if len(bindings) != len(experiment.capability_bindings):
        raise ValueError("Duplicate capability binding in resolved experiment")
    selections = {_identity(module): module for module in experiment.software}
    if len(selections) != len(experiment.software):
        raise ValueError("Duplicate software owner in resolved experiment")

    infrastructure = _actions(
        experiment.provider, "infrastructure", resources, selections, bindings
    )
    software = []
    software_images = []
    for module in _software_order(experiment.software, experiment.capability_bindings):
        actions = _actions(module, "software", resources, selections, bindings)
        software.extend(actions)
        software_images.extend(_owned_images(module, resources, actions))
    benchmark = (
        _actions(experiment.benchmark, "benchmark", resources, selections, bindings)
        if experiment.benchmark is not None else ()
    )
    benchmark_images = (
        _owned_images(experiment.benchmark, resources, benchmark)
        if experiment.benchmark is not None else ()
    )
    # Check collisions across phases, then preserve each phase's deterministic owner order.
    images = validate_image_declarations((*software_images, *benchmark_images))
    return ExecutionPlan(
        experiment.run.targets,
        (
            PhasePlan("infrastructure", infrastructure),
            PhasePlan("software", tuple(software), tuple(
                image for image in images if image.owner.startswith("software.module:")
            )),
            PhasePlan("benchmark", benchmark, tuple(
                image for image in images if image.owner.startswith("benchmark.stage:")
            )),
        ),
    )


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(value[key]) for key in sorted(value)}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _action_snapshot(entry: OwnedAction) -> dict:
    action = entry.action
    snapshot = {
        "owner_kind": entry.owner.kind.name.lower(),
        "owner_id": entry.owner.id,
        "owner_type": entry.owner_type,
        "vm_ids": list(action.vm_ids),
    }
    if isinstance(action, PlaybookAction):
        snapshot.update(
            kind="playbook", playbook=action.playbook, extra_vars=_plain(action.extra_vars)
        )
    else:
        snapshot.update(
            kind="module_invocation", participant_capability=action.participant_capability
        )
    return snapshot


def plan_snapshot(plan: ExecutionPlan) -> dict:
    """Serialize the execution contract using deterministic JSON-shaped values."""
    phases = []
    for phase in plan.phases:
        snapshot = {
            "phase": phase.phase,
            "actions": [_action_snapshot(entry) for entry in phase.actions],
        }
        if phase.images:
            snapshot["images"] = [_plain(asdict(image)) for image in phase.images]
        phases.append(snapshot)
    return {"targets": list(plan.targets), "phases": phases}
