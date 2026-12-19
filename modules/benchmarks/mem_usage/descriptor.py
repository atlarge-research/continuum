"""One whole-worker memory comparison with the recovered empty application."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.empty.descriptor import IMAGE_PIN
from modules.benchmarks.mem_usage.measurement import PODS
from resource_manager.owned_plan import ModuleInvocation


def protocol(runtime):
    """Keep the same workload and observation count across the three supported routes."""
    if runtime not in ('runc', 'kata-qemu', 'kata-fc'):
        raise ValueError('mem_usage requires runc, kata-qemu or kata-fc')
    return {'runtime': runtime, 'pods': PODS, 'sleep_time': 6000}


def resolve_options(options, path, key):
    """Admit the matched comparison with the maintained sleep image."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    if (values != protocol(values.get('runtime'))
            or not all(isinstance(values[k], int) for k in ('pods', 'sleep_time'))):
        raise ValueError('mem_usage requires 100 Pods with a 6000-second sleep')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {name: dict(pin) if isinstance(pin, Mapping) else pin for name, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PIN:
        raise ValueError('mem_usage requires the recovered empty image leaf and config')
    return {**values, 'image_pins': pins}


def images(selection, owner, resources, _actions):
    """Stage the workload only on the one selected worker."""
    worker, = (vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
               and vm.tags.get('role') == 'worker')
    return (ImageDeclaration(owner, 'worker', IMAGE_PIN['source_ref'], 'r07-memory',
                             (worker,), 'linux/amd64', IMAGE_PIN['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'mem_usage',
    requires=(CapabilityRequirement('orchestrator.kube_kata', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
