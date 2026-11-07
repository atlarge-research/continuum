"""Image-classification configuration descriptor."""

from input.configuration import benchmark_stage_contract
from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleDescriptor,
    ModuleKind,
)
from resource_manager.owned_plan import ModuleInvocation

_ENDPOINT_CAPABILITY = "capability.endpoint_runtime"


def _resolve_options(options, path, key):
    benchmark_stage_contract.validate_stage_config_contract(
        "image_classification", options, path, key.removesuffix(".config")
    )
    return options


def _plan_actions(selection, resources):
    targets = set(selection.assigned_vm_ids)
    targets.update(vm.vm_id for vm in resources if vm.tier == "endpoint")
    return (ModuleInvocation(tuple(sorted(targets)), _ENDPOINT_CAPABILITY),)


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
)
