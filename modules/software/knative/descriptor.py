"""Describe the finite Knative platform bound to its selected Kubernetes provider."""

import re

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.resolved_experiment import ModuleIdentity
from modules.software.knative.runtime_assets import ROLES, image_declarations, resource_groups
from resource_manager.owned_plan import PlaybookAction

_CAPABILITY = "orchestrator.kubernetes"


def _resolve_options(options, path, key):
    validation_utils.fail_unknown_keys(path, key, options, {"image_pins"})
    return {"image_pins": resolve_image_pins(
        options.get("image_pins"), path, key + ".image_pins", set(ROLES),
    )}


def validate_binding(experiment, selection):
    """Check the exact provider and necessary minimum, without certifying its cohort."""
    owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
    bindings = tuple(binding for binding in experiment.capability_bindings
                     if binding.consumer == owner and binding.capability == _CAPABILITY)
    providers = {ModuleIdentity(ModuleKind.SOFTWARE, module.id): module
                 for module in experiment.software}
    if len(bindings) != 1 or len(bindings[0].providers) != 1:
        raise ValueError("Knative requires one explicitly bound Kubernetes provider")
    identity, = bindings[0].providers
    provider = providers.get(identity)
    if (identity.kind != ModuleKind.SOFTWARE or provider is None
        or provider.descriptor.name != "kubernetes"
        or provider.descriptor.software_role != "orchestrator"
        or _CAPABILITY not in provider.descriptor.provides):
        raise ValueError("Knative requires the whole selected Kubernetes provider assignment")
    if selection.assigned_vm_ids != provider.assigned_vm_ids:
        raise ValueError("Knative requires the whole selected Kubernetes provider assignment")
    peers = tuple(module for module in experiment.software
                  if module.descriptor.name == "knative" and any(
                      binding.consumer == ModuleIdentity(ModuleKind.SOFTWARE, module.id)
                      and binding.capability == _CAPABILITY and binding.providers == (identity,)
                      for binding in experiment.capability_bindings))
    if len(peers) != 1:
        raise ValueError("duplicate Knative instances on the bound Kubernetes provider")
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    resource_groups(selection, resources)
    version = provider.config.get("kube_version")
    match = re.fullmatch(r"v1\.(\d+)\.(\d+)", version) if isinstance(version, str) else None
    if match is None or int(match[1]) < 35:
        raise ValueError(
            "Serving 1.24 requires Kubernetes 1.35 or later; cohort qualification pending"
        )
    return provider


def _plan_actions(selection, resources):
    assigned = tuple(vm for vm in resources if vm.vm_id in selection.assigned_vm_ids)
    controllers, _workers = resource_groups(selection, assigned)
    return (PlaybookAction("modules/software/knative/install.yml", controllers),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE, "knative", software_role="addon",
    provides=("serverless.knative",),
    requires=(CapabilityRequirement(_CAPABILITY),), resolve_options=_resolve_options,
    plan_actions=_plan_actions, plan_images=image_declarations,
)
