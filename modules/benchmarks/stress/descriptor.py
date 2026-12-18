"""Resolve pinned CPU stress Jobs for one, two or four workers."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation

FILESYSTEMS = {'runc': 'overlayfs', 'kata-qemu': 'overlayfs', 'kata-fc': 'devmapper'}
TOTALS = {1: (8,), 2: (8, 16), 4: (8, 32)}
IMAGE_PIN = {'source_ref': 'docker.io/ansk/empty@sha256:'
             '77279690bb0e6163ac4065317a655649dbffc2f1961a4b1408e61cadd592fa9f',
             'config_digest': 'sha256:'
             '22248140fcc5a027cb8c041179b401f1ccf635a1c8e6744e47dfc3ebadcf8c87'}


def resolve_options(options, path, key):
    """Refuse unimplemented counts, arms, limits and replacement image identities."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    if set(values) != {'runtime', 'pods', 'stress_app_timeout'}:
        raise ValueError('stress requires runtime, pods and stress_app_timeout')
    if not isinstance(values['runtime'], str) or values['runtime'] not in FILESYSTEMS:
        raise ValueError('stress requires runc, kata-qemu or kata-fc')
    if (not isinstance(values['pods'], int) or values['pods'] not in (8, 16, 32)
            or not isinstance(values['stress_app_timeout'], int)
            or values['stress_app_timeout'] != 60):
        raise ValueError('stress requires 8, 16 or 32 Pods and a 60s timeout')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {role: dict(pin) if isinstance(pin, Mapping) else pin
                for role, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PIN:
        raise ValueError('stress requires the recovered public linux/amd64 leaf and config')
    return {**values, 'image_pins': pins}


def worker_ids(selection, resources):
    """Require eight Pods total or eight per assigned worker."""
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tags.get('role') == 'worker')
    if selection.config['pods'] not in TOTALS.get(len(workers), ()):
        raise ValueError('stress requires 1, 2 or 4 workers with eight Pods total or per worker')
    return workers


def images(selection, owner, resources, _actions):
    """Stage the same pinned image for all assigned workers."""
    workers = worker_ids(selection, resources)
    return (ImageDeclaration(owner, 'worker', IMAGE_PIN['source_ref'], 'r07-stress', workers,
                             'linux/amd64', IMAGE_PIN['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'stress',
    requires=(CapabilityRequirement('orchestrator.kubernetes', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
