"""Image-classification configuration descriptor."""

from collections.abc import Mapping

from input.configuration import benchmark_stage_contract
from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleDescriptor,
    ModuleKind,
    resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation
from modules.benchmarks.image_classification.resources import allocations

_ENDPOINT_CAPABILITY = "capability.endpoint_runtime"
_IMAGE_ALIASES = {
    "publisher": "image-classification-publisher",
    "subscriber": "image-classification-subscriber",
    "combined": "image-classification-combined",
}


def _resolve_options(options, path, key):
    resolved = {name: value for name, value in options.items()
                if name not in ("image_pins", "application_worker_processes")}
    benchmark_stage_contract.validate_stage_config_contract(
        "image_classification", resolved, path, key.removesuffix(".config")
    )
    try:
        allocations(resolved)
    except ValueError as exc:
        raise ValueError(f"{path}: {key}: {exc}") from exc
    if 'application_worker_processes' in options:
        processes = options['application_worker_processes']
        if type(processes) is not int or processes < 1:  # pylint: disable=unidiomatic-typecheck
            raise ValueError(f'{path}: {key}.application_worker_processes: '
                             'requires a positive builtin integer')
        resolved['application_worker_processes'] = processes
    if "image_pins" in options:
        supplied = options["image_pins"]
        roles = {"combined"} if isinstance(supplied, Mapping) and set(supplied) == {
            "combined"} else {"publisher", "subscriber"}
        resolved["image_pins"] = resolve_image_pins(
            supplied, path, f"{key}.image_pins", roles,
        )
    return resolved


def _plan_actions(selection, resources):
    targets = set(selection.assigned_vm_ids)
    targets.update(vm.vm_id for vm in resources if vm.tier == "endpoint")
    return (ModuleInvocation(tuple(sorted(targets)), _ENDPOINT_CAPABILITY),)


def _plan_images(selection, owner, resources, actions):
    pins = selection.config.get("image_pins")
    if pins is None:
        return ()
    if set(pins) == {"combined"}:
        if 'application_worker_processes' in selection.config:
            raise ValueError(f'{owner}: explicit worker processes require direct paired hosts')
        if (len(resources) != 1 or resources[0].tier != "endpoint"
            or selection.assigned_vm_ids != (resources[0].vm_id,)):
            raise ValueError(f"{owner}: combined image requires exactly one assigned endpoint")
        pin = pins["combined"]
        return (ImageDeclaration(owner, "combined", pin["source_ref"], _IMAGE_ALIASES["combined"],
                                selection.assigned_vm_ids, "linux/amd64", pin["config_digest"]),)
    invocation = actions[0].action
    if invocation.participant_capability != _ENDPOINT_CAPABILITY:
        raise ValueError(f"{owner}: pinned publisher requires bound endpoint participants")
    assigned = set(selection.assigned_vm_ids)
    selected = tuple(vm for vm in resources if vm.vm_id in assigned)
    workers = tuple(
        vm.vm_id for vm in selected if vm.tags.get("role") == "worker"
    )
    paired = bool(selected) and all(vm.tier == "endpoint" for vm in selected)
    if 'application_worker_processes' in selection.config and not paired:
        raise ValueError(f'{owner}: explicit worker processes require direct paired hosts')
    if paired:
        workers = tuple(vm.vm_id for vm in selected)
    endpoints = tuple(
        vm.vm_id for vm in resources if vm.vm_id not in assigned and vm.tier == "endpoint"
    )
    if (
        not workers
        or not endpoints
        or {vm.vm_id for vm in selected} != assigned
        or any(
            not paired and not (
                vm.tier == "cloud" and vm.tags.get("role") in ("controller", "worker")
                or vm.tier == "edge" and vm.tags.get("role") == "worker")
            for vm in selected
        )
    ):
        raise ValueError(
            f"{owner}: pinned images require assigned cloud or edge workers, optional controllers, "
            "and endpoint participants"
        )
    return tuple(
        ImageDeclaration(
            owner, role, pins[role]["source_ref"], _IMAGE_ALIASES[role], targets,
            "linux/amd64", pins[role]["config_digest"],
        )
        for role, targets in (("publisher", endpoints), ("subscriber", workers))
    )


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK,
    "image_classification",
    requires=(
        CapabilityRequirement(
            _ENDPOINT_CAPABILITY, "participants", (("tier", "endpoint"),)
        ),
    ),
    resolve_options=_resolve_options,
    plan_actions=_plan_actions,
    plan_images=_plan_images,
)
