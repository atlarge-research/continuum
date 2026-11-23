"""The first R12 control is exactly ten pinned Python/runc startup Pods."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation

OPTIONS = {'arm': 'runc-python', 'pods': 10, 'pass': 'startup', 'sleep_time': 60}
IMAGE_PIN = {'source_ref': 'docker.io/macko99vu/pythonbase@sha256:'
             'fd610b24a34f7d30d573840fb513f320215ca57d4e75d52bc5abb537a7ef570f',
             'config_digest': 'sha256:'
             '965f6590cfe70f8493822da7a2dbe8dc6633497f1d8edcf50e54ca8844646b70'}


def resolve_options(options, path, key):
    """Keep unimplemented arms, densities and memory passes out of native dispatch."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    if values != OPTIONS or any(type(values[key]) is not type(value)
                                for key, value in OPTIONS.items()):
        raise ValueError('wasm_memory admits only the ten-Pod Python/runc startup control')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {role: dict(pin) if isinstance(pin, Mapping) else pin
                for role, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    pin = pins['worker']
    if (pin['config_digest'] != IMAGE_PIN['config_digest'] or
        pin['source_ref'].partition('@')[2] != IMAGE_PIN['source_ref'].partition('@')[2] or
        (pin['source_ref'] != IMAGE_PIN['source_ref'] and
         not pin['source_ref'].startswith('oci-archive:/'))):
        raise ValueError('wasm_memory requires the recovered Python image leaf/config')
    return {**OPTIONS, 'image_pins': pins}


def _images(selection, owner, resources, _actions):
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tier == 'cloud' and vm.tags.get('role') == 'worker')
    if len(workers) != 1:
        raise ValueError('wasm_memory requires one assigned worker')
    pin = selection.config['image_pins']['worker']
    return (ImageDeclaration(owner, 'worker', pin['source_ref'], 'r12-python-control', workers,
                             'linux/amd64', pin['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'wasm_memory',
    requires=(CapabilityRequirement('orchestrator.kubernetes', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=_images,
)
