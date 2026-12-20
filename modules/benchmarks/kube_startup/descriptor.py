"""A cached Burstable sleep Job spread over the assigned runc or Kata workers."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks import kube_headroom
from modules.benchmarks.empty.descriptor import IMAGE_PIN as RUNC_IMAGE
from modules.benchmarks.empty_kata.descriptor import IMAGE_PIN as KATA_IMAGE
from resource_manager.owned_plan import ModuleInvocation

# The requested total and sleep interval determine a single published layout.
_WORKERS = {(25, 60): 1, (50, 60): 2, (100, 60): 4, (100, 120): 2, (100, 180): 1}
SLEEP_SECONDS = {total//workers: seconds for (total, seconds), workers in _WORKERS.items()}
IMAGE_PINS = {'runc': RUNC_IMAGE, 'kata-qemu': KATA_IMAGE, 'kata-fc': KATA_IMAGE}


def layout(options):
    """Match the total parallelism and per-Pod sleep to a worker count and VM size."""
    pods, seconds = options.get('pods'), options.get('sleep_time')
    if not (isinstance(pods, int) and isinstance(seconds, int) and (pods, seconds) in _WORKERS):
        raise ValueError('Unsupported startup Pod count and sleep interval')
    count = _WORKERS[pods, seconds]
    return count, kube_headroom.worker_size(pods//count)


def resolve_options(options, path, key):
    """Match the sleep interval, runtime and image to a supported startup workload."""
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    runtime, pods = values.get('runtime'), values.get('pods')
    if not isinstance(runtime, str) or runtime not in IMAGE_PINS:
        raise ValueError('kube_startup requires runc, kata-qemu or kata-fc')
    workers, _ = layout(values)
    expected = {'runtime', 'pods', 'sleep_time'}
    if 'runtime_filesystem' in values:
        if ((runtime, pods, values['runtime_filesystem']) != ('kata-qemu', 100, 'devmapper')
                or workers not in (1, 2)):
            raise ValueError('QEMU/devmapper startup requires 100 Pods on one or two workers')
        expected.add('runtime_filesystem')
    if 'phase_capture' in values:
        if values['phase_capture'] is not True or (workers, pods) != (2, 100):
            raise ValueError('Startup phase capture requires 100 Pods on two workers')
        expected.add('phase_capture')
    if values.keys() != expected:
        raise ValueError('Unexpected kube_startup options')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {name: dict(pin) if isinstance(pin, Mapping) else pin for name, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    if pins['worker'] != IMAGE_PINS[runtime]:
        raise ValueError('kube_startup requires the recovered empty image')
    return {**values, 'image_pins': pins}


def images(selection, owner, resources, _actions):
    """Stage only the digest-pinned application on every selected worker."""
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tags.get('role') == 'worker')
    if len(workers) != layout(selection.config)[0]:
        raise ValueError('Startup worker count differs from the selected layout')
    pin = IMAGE_PINS[selection.config['runtime']]
    return (ImageDeclaration(owner, 'worker', pin['source_ref'], 'kube-startup',
                             workers, 'linux/amd64', pin['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'kube_startup',
    requires=(CapabilityRequirement('orchestrator.kube_kata', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=images,
)
