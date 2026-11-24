"""QEMU configuration descriptor."""

import os
import re
from ipaddress import IPv4Address
from pathlib import Path

from input.configuration import provider_schema_validation, validation_utils
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.runtime_option_contract import CORE_PROVIDER_CONFIG_KEYS
from resource_manager.owned_plan import ModuleInvocation
from modules.infrastructure.qemu.guest_images import guest_image

TOOL_KEYS = frozenset({'regctl', 'guest_python_bundle', 'guest_python_manifest',
                       'flannel_manifest'})


def _resolve_options(options, path, key):
    validation_utils.fail_unknown_keys(path, key, options,
                                       CORE_PROVIDER_CONFIG_KEYS | {"guest_release", "placement",
                                                                    "bridge", "gateway", "tools",
                                                                    "registry_port",
                                                                    "registry_namespace"})
    if 'registry_port' in options:
        port = options['registry_port']
        if not validation_utils.is_int(port) or not 1024 <= port <= 65535:
            validation_utils.fail(path, key + '.registry_port',
                                  'requires an integer in [1024,65535]')
    if 'registry_namespace' in options:
        namespace = options['registry_namespace']
        if (not isinstance(namespace, str) or len(namespace) > 100
            or re.fullmatch(r'continuum(?:/[a-z0-9]+(?:[-_.][a-z0-9]+)*)+', namespace) is None):
            validation_utils.fail(path, key + '.registry_namespace',
                                  'requires a reserved repository namespace under continuum/')
    if 'bridge' in options and (not isinstance(options['bridge'], str)
                               or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', options['bridge'])):
        validation_utils.fail(path, key + '.bridge', 'requires an interface name')
    if 'gateway' in options:
        try:
            if str(IPv4Address(options['gateway'])) != options['gateway']:
                raise ValueError('noncanonical IPv4')
        except (ValueError, TypeError) as exc:
            raise ValueError(f'{path}: {key}.gateway: requires canonical IPv4') from exc
    if 'tools' in options:
        tools = options['tools']
        if not isinstance(tools, dict):
            validation_utils.fail(path, key + '.tools', 'requires a mapping')
        validation_utils.fail_unknown_keys(path, key + '.tools', tools, TOOL_KEYS)
        for name, value in tools.items():
            if (not isinstance(value, str) or '\0' in value or not Path(value).is_absolute()
                or '..' in Path(value).parts or str(Path(value)) != value):
                validation_utils.fail(path, key + '.tools.' + name,
                                      'requires an absolute lexical local file path')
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
