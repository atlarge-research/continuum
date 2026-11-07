"""Image-classification configuration descriptor."""

from input.configuration import benchmark_stage_contract
from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleDescriptor,
    ModuleKind,
)


def _resolve_options(options, path, key):
    benchmark_stage_contract.validate_stage_config_contract(
        "image_classification", options, path, key.removesuffix(".config")
    )
    return options


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK,
    "image_classification",
    requires=(
        CapabilityRequirement(
            "capability.endpoint_runtime", "participants", (("tier", "endpoint"),)
        ),
    ),
    resolve_options=_resolve_options,
)
