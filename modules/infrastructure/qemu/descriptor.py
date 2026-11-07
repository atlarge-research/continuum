"""QEMU configuration descriptor."""

from input.configuration import provider_schema_validation, validation_utils
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.runtime_option_contract import CORE_PROVIDER_CONFIG_KEYS


def _resolve_options(options, path, key):
    validation_utils.fail_unknown_keys(path, key, options, CORE_PROVIDER_CONFIG_KEYS)
    provider = {"name": "qemu", "config": options}
    provider_schema_validation.validate_provider(provider, path, key.removesuffix(".config"))
    return provider["config"]


DESCRIPTOR = ModuleDescriptor(ModuleKind.INFRASTRUCTURE, "qemu", resolve_options=_resolve_options)
