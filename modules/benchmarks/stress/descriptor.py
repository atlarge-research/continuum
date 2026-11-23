"""The first exact one-worker timed CPU stress recipe."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation

OPTIONS = {'runtime': 'runc', 'pods': 8, 'stress_app_timeout': 60}
IMAGE_PIN = {'source_ref': 'docker.io/ansk/empty@sha256:'
             '77279690bb0e6163ac4065317a655649dbffc2f1961a4b1408e61cadd592fa9f',
             'config_digest': 'sha256:'
             '22248140fcc5a027cb8c041179b401f1ccf635a1c8e6744e47dfc3ebadcf8c87'}


def resolve_options(options, path, key):
    """Refuse unimplemented counts, arms, limits and replacement image identities."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    if (values != OPTIONS or any(type(values[name]) is not type(value)
                                 for name, value in OPTIONS.items())):
        raise ValueError('stress supports only eight runc Pods and a 60-second timeout')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {role: dict(pin) if isinstance(pin, Mapping) else pin
                for role, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PIN:
        raise ValueError('stress requires the recovered public linux/amd64 leaf and config')
    return {**values, 'image_pins': pins}


def images(selection, owner, resources, _actions):
    """The workload image is consumed only on the assigned worker."""
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tags.get('role') == 'worker')
    if len(workers) != 1:
        raise ValueError('stress requires one assigned worker')
    return (ImageDeclaration(owner, 'worker', IMAGE_PIN['source_ref'], 'r07-stress', workers,
                             'linux/amd64', IMAGE_PIN['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'stress',
    requires=(CapabilityRequirement('orchestrator.kubernetes', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
