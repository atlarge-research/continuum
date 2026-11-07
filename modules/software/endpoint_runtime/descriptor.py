"""Docker and Mosquitto endpoint runtime descriptor."""

from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from resource_manager.owned_plan import PlaybookAction


def _plan_actions(selection, resources):
    assigned = set(selection.assigned_vm_ids)
    targets = tuple(vm.vm_id for vm in resources if vm.vm_id in assigned and vm.tier == "endpoint")
    if not targets:
        raise ValueError(f"{selection.id}: endpoint runtime needs an assigned endpoint")
    return (PlaybookAction("playbooks/resource_manager/endpoint_install.yml", targets),)

DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE,
    "endpoint_runtime",
    software_role="addon",
    provides=("capability.endpoint_runtime",),
    plan_actions=_plan_actions,
)
