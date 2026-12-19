"""One cached burstable sleep Job on a stock runc or Kata worker."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.empty.descriptor import IMAGE_PIN as RUNC_IMAGE
from modules.benchmarks.empty_kata.descriptor import IMAGE_PIN as KATA_IMAGE
from resource_manager.owned_plan import ModuleInvocation

SLEEP_SECONDS = {25: 60, 100: 180}
IMAGE_PINS = {'runc': RUNC_IMAGE, 'kata-qemu': KATA_IMAGE, 'kata-fc': KATA_IMAGE}


def resolve_options(options, path, key):
    """Match the sleep interval, runtime and image to a supported startup workload."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    runtime, pods = values.get('runtime'), values.get('pods')
    if not isinstance(runtime, str) or runtime not in IMAGE_PINS:
        raise ValueError('kube_startup requires runc, kata-qemu or kata-fc')
    if not isinstance(pods, int) or pods not in SLEEP_SECONDS:
        raise ValueError('kube_startup requires 25 or 100 Pods')
    expected = {'runtime': runtime, 'pods': pods, 'sleep_time': SLEEP_SECONDS[pods]}
    if 'runtime_filesystem' in values:
        if (runtime, pods, values['runtime_filesystem']) != ('kata-qemu', 100, 'devmapper'):
            raise ValueError('Only 100-Pod QEMU startup can select devmapper')
        expected['runtime_filesystem'] = 'devmapper'
    if values != expected or not isinstance(values['sleep_time'], int):
        raise ValueError('kube_startup requires 25 Pods for 60 seconds or 100 for 180 seconds')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {name: dict(pin) if isinstance(pin, Mapping) else pin for name, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PINS[runtime]:
        raise ValueError('kube_startup requires the recovered empty image')
    return {**values, 'image_pins': pins}


def images(selection, owner, resources, _actions):
    """Stage only the digest-pinned application on the assigned worker."""
    worker, = (vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
               and vm.tags.get('role') == 'worker')
    pin = IMAGE_PINS[selection.config['runtime']]
    return (ImageDeclaration(owner, 'worker', pin['source_ref'], 'kube-startup',
                             (worker,), 'linux/amd64', pin['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'kube_startup',
    requires=(CapabilityRequirement('orchestrator.kube_kata', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
