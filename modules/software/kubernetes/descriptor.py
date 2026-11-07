"""Kubernetes configuration and placement descriptor."""

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from resource_manager import orchestrator_options
from resource_manager.owned_plan import PlaybookAction


def _resolve_options(options, path, key):
    settings = (
        orchestrator_options.kubernetes_common_options(orchestrator_options.KUBE_VERSIONS_CURRENT)
        + orchestrator_options.kube_deployment_options()
    )
    validation_utils.fail_unknown_keys(path, key, options, {setting[0] for setting in settings})
    resolved = {}
    for name, value_type, validate, _required, default in settings:
        value = options.get(name, default)
        if not isinstance(value, value_type) or not validate(value):
            validation_utils.fail(path, f"{key}.{name}", f"invalid Kubernetes option {value!r}")
        resolved[name] = value
    return resolved


def _placement_tags(resources, _options):
    if any(vm.tier != "cloud" for vm in resources):
        raise ValueError("Kubernetes requires cloud VM assignments")
    return {
        vm.vm_id: {"role": "controller" if index == 0 else "worker"}
        for index, vm in enumerate(resources)
    }


def _plan_actions(selection, _resources):
    return (
        PlaybookAction(
            "playbooks/resource_manager/k8s_cluster.yml",
            selection.assigned_vm_ids,
        ),
    )


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE,
    "kubernetes",
    software_role="orchestrator",
    provides=("orchestrator.kubernetes", "capability.observability_host"),
    resolve_options=_resolve_options,
    placement_tags=_placement_tags,
    plan_actions=_plan_actions,
)
