"""Docker and Mosquitto endpoint runtime descriptor."""

from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind

DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE,
    "endpoint_runtime",
    software_role="addon",
    provides=("capability.endpoint_runtime",),
)
