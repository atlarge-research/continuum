"""Exact one-pod or hundred-pod Kata-QEMU functional development proofs."""

from collections.abc import Mapping

from input.configuration import benchmark_stage_contract
from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation

OPTIONS = {'sleep_time': 180, 'applications_per_worker': 1,
           'application_worker_cpu': .05, 'application_worker_memory': .5,
           'worker_ready_timeout_seconds': 2400}
IMAGE_PIN = {'source_ref': 'docker.io/ansk/empty@sha256:'
             '6181dfc23f99fb9e93371dc9d0c0b7435fad443841fac0e41015384a0ded2bcd',
             'config_digest': 'sha256:'
             'd9869655e7432b103950a9338d47741e998815a6f1b500a7eaca71ae9a559c69'}


def _resolve_options(options, path, key):
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    benchmark_stage_contract.validate_stage_config_contract(
        'empty_kata', values, path, key.removesuffix('.config'))
    count = values.get('applications_per_worker')
    if not isinstance(count, int) or isinstance(count, bool) or count not in (1, 100) or values != {
            **OPTIONS, 'applications_per_worker': count}:
        raise ValueError('empty_kata admits only the exact one-pod or hundred-pod proof')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {role: dict(pin) if isinstance(pin, Mapping) else pin
                for role, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PIN:
        raise ValueError('empty_kata requires the pinned public ansk/empty manifest/config')
    return {**values, 'image_pins': pins}


def _plan_images(selection, owner, resources, _actions):
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tier == 'cloud' and vm.tags.get('role') == 'worker')
    if len(workers) != 1:
        raise ValueError('one-pod development proof requires exactly one worker')
    pin = selection.config['image_pins']['worker']
    return (ImageDeclaration(owner, 'worker', pin['source_ref'], 'kata-empty-one', workers,
                             'linux/amd64', pin['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'empty_kata',
    requires=(CapabilityRequirement('orchestrator.kube_kata', 'assignment'),),
    resolve_options=_resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=_plan_images,
)
