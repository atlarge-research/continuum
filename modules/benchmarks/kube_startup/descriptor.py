"""One cached burstable sleep Job on a stock runc worker."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.empty.descriptor import IMAGE_PIN
from resource_manager.owned_plan import ModuleInvocation

PODS = 100
SLEEP_SECONDS = 180


def protocol(runtime):
    """Select the supported workload independently of any recorded result."""
    if runtime != 'runc':
        raise ValueError('kube_startup requires the default runc handler')
    return {'runtime': runtime, 'pods': PODS, 'sleep_time': SLEEP_SECONDS}


def resolve_options(options, path, key):
    """Require the fixed sleep interval and the recovered image leaf and configuration."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    if (values != protocol(values.get('runtime'))
            or not all(isinstance(values[k], int) for k in ('pods', 'sleep_time'))):
        raise ValueError('kube_startup requires 100 Pods with a 180-second sleep')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {name: dict(pin) if isinstance(pin, Mapping) else pin for name, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PIN:
        raise ValueError('kube_startup requires the recovered empty image')
    return {**values, 'image_pins': pins}


def images(selection, owner, resources, _actions):
    """Stage only the digest-pinned application on the assigned worker."""
    worker, = (vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
               and vm.tags.get('role') == 'worker')
    return (ImageDeclaration(owner, 'worker', IMAGE_PIN['source_ref'], 'kube-startup',
                             (worker,), 'linux/amd64', IMAGE_PIN['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'kube_startup',
    requires=(CapabilityRequirement('orchestrator.kube_kata', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
