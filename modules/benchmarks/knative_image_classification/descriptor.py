"""Describe a pinned HTTP classification workload on its selected Knative provider."""

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.knative_image_classification import contract
from resource_manager.owned_plan import ModuleInvocation


def _plan_actions(selection, resources):
    controller, workers, endpoints = contract.groups(selection, resources)
    return (ModuleInvocation(tuple(sorted((controller, *workers, *endpoints))),
                             contract.ENDPOINT_CAPABILITY),)


def _plan_images(selection, owner, resources, _actions):
    controller, workers, endpoints = contract.groups(selection, resources)
    targets = {"function": tuple(sorted((controller, *workers))), "publisher": endpoints}
    # Controller access supports registry resolution; actual function placement is worker-only.
    return tuple(ImageDeclaration(owner, role, selection.config["image_pins"][role]["source_ref"],
        "knative-image-" + role, targets[role], "linux/amd64",
        selection.config["image_pins"][role]["config_digest"])
        for role in ("function", "publisher"))


DESCRIPTOR = ModuleDescriptor(ModuleKind.BENCHMARK, contract.PROCEDURE,
    requires=(CapabilityRequirement(contract.CAPABILITY),
              CapabilityRequirement(contract.ENDPOINT_CAPABILITY, "participants",
                                     (("tier", "endpoint"),))),
    resolve_options=contract.resolve_options, plan_actions=_plan_actions, plan_images=_plan_images)
