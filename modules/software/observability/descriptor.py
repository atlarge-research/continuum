"""Plan the optional Kubernetes monitoring stack on its assigned controller."""

from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleDescriptor,
    ModuleKind,
)
from resource_manager.owned_plan import PlaybookAction
from modules.software.observability.runtime_assets import image_declarations


def _plan_actions(selection, resources):
    controllers = tuple(
        vm.vm_id
        for vm in resources
        if vm.vm_id in selection.assigned_vm_ids
        and vm.tier == "cloud"
        and vm.tags.get("role") == "controller"
    )
    if len(controllers) != 1:
        raise ValueError(f"{selection.id}: observability requires exactly one assigned controller")
    return (PlaybookAction("playbooks/resource_manager/k8s_observability.yml", controllers),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE,
    "observability",
    software_role="addon",
    requires=(CapabilityRequirement("capability.observability_host"),),
    plan_actions=_plan_actions,
    plan_images=image_declarations,
)
