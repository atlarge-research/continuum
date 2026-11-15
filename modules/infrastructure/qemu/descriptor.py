"""QEMU configuration descriptor."""

import os
import re
from pathlib import Path

from input.configuration import provider_schema_validation, validation_utils
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.runtime_option_contract import CORE_PROVIDER_CONFIG_KEYS
from resource_manager.owned_plan import ModuleInvocation
from modules.infrastructure.qemu.guest_images import guest_image


def _resolve_options(options, path, key):
    validation_utils.fail_unknown_keys(path, key, options,
                                       CORE_PROVIDER_CONFIG_KEYS | {"guest_release", "placement"})
    if "guest_release" in options:
        guest_image(options["guest_release"])
    provider = {"name": "qemu", "config": options}
    provider_schema_validation.validate_provider(provider, path, key.removesuffix(".config"))
    if 'placement' in options:
        placement = options['placement']
        owners = {'local', *provider['config']['external_physical_machines']}
        if (not isinstance(placement, dict) or not placement or any(
            not isinstance(vm_id, str) or not re.fullmatch(r'[1-9][0-9]*', vm_id)
            or not isinstance(owner, str) or owner not in owners
            for vm_id, owner in placement.items()
        )):
            validation_utils.fail(path, key + '.placement',
                                  'requires positive canonical VM-ID strings and configured owners')
    try:
        base_path = Path(provider["config"]["base_path"]).expanduser()
        provider["config"]["base_path"] = os.path.abspath(base_path)
    except (RuntimeError, ValueError) as exc:
        raise ValueError(f"{path}: {key}.base_path: {exc}") from exc
    return provider["config"]


def _plan_actions(selection, resources):
    placement = selection.config.get('placement')
    if placement is not None and set(placement) != {str(vm.vm_id) for vm in resources}:
        raise ValueError('QEMU placement must cover every VM exactly')
    return (ModuleInvocation(tuple(vm.vm_id for vm in resources)),) if resources else ()


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.INFRASTRUCTURE, "qemu",
    resolve_options=_resolve_options,
    plan_actions=_plan_actions,
)
