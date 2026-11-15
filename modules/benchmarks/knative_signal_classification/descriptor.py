"""Describe the frozen tomato-signal HTTP pilot on the selected Knative provider."""

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.knative_image_classification import contract
from resource_manager.owned_plan import ModuleInvocation


def resolve_options(options, path, key):
    """Keep the persistent signal command fixed and default to one complete fixture pass."""
    if "threads" in options:
        raise ValueError(f"{path}: {key}.threads: unsupported for the fixed signal function")
    result = contract.resolve_options({"count": 32, **options}, path, key)
    result.pop("threads")
    return result


def _plan_actions(selection, resources):
    controller, workers, endpoints = contract.groups(selection, resources)
    return (ModuleInvocation(tuple(sorted((controller, *workers, *endpoints))),
                             contract.ENDPOINT_CAPABILITY),)


def _plan_images(selection, owner, resources, _actions):
    controller, workers, endpoints = contract.groups(selection, resources)
    targets = {"function": tuple(sorted((controller, *workers))), "publisher": endpoints}
    return tuple(ImageDeclaration(owner, role, selection.config["image_pins"][role]["source_ref"],
        "knative-signal-" + role, targets[role], "linux/amd64",
        selection.config["image_pins"][role]["config_digest"])
        for role in ("function", "publisher"))


DESCRIPTOR = ModuleDescriptor(ModuleKind.BENCHMARK, contract.SIGNAL_PROCEDURE,
    requires=(CapabilityRequirement(contract.CAPABILITY),
              CapabilityRequirement(contract.ENDPOINT_CAPABILITY, "participants",
                                     (("tier", "endpoint"),))),
    resolve_options=resolve_options, plan_actions=_plan_actions, plan_images=_plan_images)
