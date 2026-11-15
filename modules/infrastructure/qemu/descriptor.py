"""QEMU configuration descriptor."""

import os
from pathlib import Path

from input.configuration import provider_schema_validation, validation_utils
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.runtime_option_contract import CORE_PROVIDER_CONFIG_KEYS
from resource_manager.owned_plan import ModuleInvocation
from modules.infrastructure.qemu.guest_images import guest_image


def _resolve_options(options, path, key):
    validation_utils.fail_unknown_keys(path, key, options,
                                       CORE_PROVIDER_CONFIG_KEYS | {"guest_release"})
    if "guest_release" in options:
        guest_image(options["guest_release"])
    provider = {"name": "qemu", "config": options}
    provider_schema_validation.validate_provider(provider, path, key.removesuffix(".config"))
    try:
        base_path = Path(provider["config"]["base_path"]).expanduser()
        provider["config"]["base_path"] = os.path.abspath(base_path)
    except (RuntimeError, ValueError) as exc:
        raise ValueError(f"{path}: {key}.base_path: {exc}") from exc
    return provider["config"]


def _plan_actions(_selection, resources):
    return (ModuleInvocation(tuple(vm.vm_id for vm in resources)),) if resources else ()


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.INFRASTRUCTURE, "qemu",
    resolve_options=_resolve_options,
    plan_actions=_plan_actions,
)
