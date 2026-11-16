"""Closed R03 call_1 inputs; this is the kubecontrol trace procedure only."""

from collections.abc import Mapping

from input.configuration import benchmark_stage_contract
from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation

OPTIONS = {'sleep_time': 30, 'applications_per_worker': 1,
           'application_worker_cpu': 0.05, 'application_worker_memory': 0.5}
IMAGE_PIN = {
    'source_ref': 'docker.io/redplanet00/kubeedge-applications@sha256:'
                  'a3c8b561386593aa1bb397d1c93285a64bebf64690d76ae6a2fdcac58474c561',
    'config_digest': 'sha256:4e1842b2f7d38714e0fb22fe46918574481329c6a1bc6c5b440ed658defa844a',
}


def _resolve_options(options, path, key):
    resolved = {name: value for name, value in options.items() if name != 'image_pins'}
    benchmark_stage_contract.validate_stage_config_contract(
        'empty', resolved, path, key.removesuffix('.config'))
    if resolved != OPTIONS:
        raise ValueError('R03 call_1 requires the exact empty workload options')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {role: dict(pin) if isinstance(pin, Mapping) else pin
                for role, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    pin = pins['worker']
    if (pin['source_ref'].partition('@')[2] != IMAGE_PIN['source_ref'].partition('@')[2]
        or pin['config_digest'] != IMAGE_PIN['config_digest']):
        raise ValueError('R03 requires the recovered immutable empty image manifest/config pair')
    return {**resolved, 'image_pins': pins}


def _plan_actions(selection, _resources):
    return (ModuleInvocation(selection.assigned_vm_ids),)


def _plan_images(selection, owner, resources, _actions):
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tier == 'cloud' and vm.tags.get('role') == 'worker')
    if len(workers) != 1:
        raise ValueError('R03 call_1 requires exactly one assigned cloud worker')
    pin = selection.config['image_pins']['worker']
    return (ImageDeclaration(owner, 'worker', pin['source_ref'], 'columbo-r03-empty', workers,
                             'linux/amd64', pin['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'empty',
    requires=(CapabilityRequirement('orchestrator.kubernetes', 'assignment'),),
    resolve_options=_resolve_options, plan_actions=_plan_actions, plan_images=_plan_images,
)
