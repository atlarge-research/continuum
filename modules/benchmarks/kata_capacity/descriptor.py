"""The exact R07 Kata worker Pod-capacity development attempt."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.empty_kata.descriptor import IMAGE_PIN
from resource_manager.owned_plan import ModuleInvocation

OPTIONS = {'pods': 1000, 'sleep_time': 6000, 'observation_seconds': 240}


def resolve_options(options, path, key):
    """Admit one deliberately finite control with the maintained sleep image."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    if values != OPTIONS or not all(isinstance(value, int) for value in values.values()):
        raise ValueError('Kata capacity requires the exact 1,000-Pod bounded attempt')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {name: dict(pin) if isinstance(pin, Mapping) else pin for name, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PIN:
        raise ValueError('Kata capacity requires the maintained sleep image leaf and config')
    return {**values, 'image_pins': pins}


def images(selection, owner, resources, _actions):
    """Stage the workload only on the one selected worker."""
    worker, = (vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
               and vm.tags.get('role') == 'worker')
    return (ImageDeclaration(owner, 'worker', IMAGE_PIN['source_ref'], 'r07-kata-capacity',
                             (worker,), 'linux/amd64', IMAGE_PIN['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'kata_capacity',
    requires=(CapabilityRequirement('orchestrator.kube_kata', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
