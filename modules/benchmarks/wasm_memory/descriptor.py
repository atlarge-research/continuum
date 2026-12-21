"""Exact R12 startup and memory controls with explicitly selected runtime identity."""

from collections.abc import Mapping

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation

OPTIONS = {'arm': 'runc-python', 'pods': 10, 'pass': 'startup', 'sleep_time': 60}
MEMORY_OPTIONS = {**OPTIONS, 'pass': 'memory', 'sleep_time': 6000}
DENSE_ARMS = ('runc-python', 'crun-wamr')
MAPPED_CRUN_ARMS = ('crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge')
SHIM_ARMS = ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge')
DENSE_STARTUP_100_ARMS = ('crun-python', 'crun-wasmedge', 'crun-wasmtime', 'crun-wasmer',
                          *SHIM_ARMS)
STARTUP_ARMS = (*DENSE_ARMS, *DENSE_STARTUP_100_ARMS)
# These arms warm up worker metrics and retain conflicting timestamp groups separately.
WARMUP_MEMORY_ARMS = ('crun-python', 'crun-wasmedge', 'crun-wasmtime', 'crun-wasmer',
                      *SHIM_ARMS)
IMAGE_PIN = {'source_ref': 'docker.io/macko99vu/pythonbase@sha256:'
             'fd610b24a34f7d30d573840fb513f320215ca57d4e75d52bc5abb537a7ef570f',
             'config_digest': 'sha256:'
             '965f6590cfe70f8493822da7a2dbe8dc6633497f1d8edcf50e54ca8844646b70'}
WAMR_PIN = {'source_ref': 'docker.io/macko99vu/wasmrust@sha256:'
            '84bad8b4bd4b606fa9b959e94ab0ecdb6fee17d9d6eba5fc5ff218feb5c05ba0',
            'config_digest': 'sha256:'
            'ef235c23bc9fc557460d61da28ceaa014c6cc81a0f24683d418a270c59436398'}


def addon_keys(arm):
    """Match the selected handler to exactly one runtime addon configuration."""
    if arm in SHIM_ARMS:
        return {'shim_'+arm.removeprefix('shim-')}
    if arm == 'crun-wamr':
        return {'crun', 'libiwasm', 'libyajl'}
    if arm == 'crun-python':
        return {'crun_python', 'libyajl'}
    if arm in MAPPED_CRUN_ARMS:
        engine = arm.removeprefix('crun-')
        return {'crun_'+engine, 'lib'+engine, 'libyajl'}
    raise ValueError('unknown runtime addon')


def memory_densities(arm):
    """Keep each admitted memory density bound to its runtime arm."""
    if arm not in DENSE_ARMS and arm not in WARMUP_MEMORY_ARMS:
        return ()
    return (10, 100) if arm == 'shim-wasmer' else (10, 100, 400)


def private_memory_supported(arm, pods):
    """Keep the private producer within the admitted arm and density."""
    return pods in memory_densities(arm) and (pods in (10, 100) or arm in DENSE_ARMS)


def startup_densities(arm):
    """Admit the startup densities proved or prepared for this runtime arm."""
    return (10, 100, 400) if arm in STARTUP_ARMS else ()


def resolve_options(options, path, key):
    """Keep unimplemented arms, densities and memory passes out of native dispatch."""
    # JSON booleans cannot act as a requested Pod count.
    # pylint: disable=unidiomatic-typecheck
    values = {name: value for name, value in options.items() if name != 'image_pins'}
    memory = options.get('pass') == 'memory'
    expected = {**(MEMORY_OPTIONS if memory else OPTIONS),
                'arm': options.get('arm'), 'pods': options.get('pods')}
    densities = (memory_densities if memory else startup_densities)(expected['arm'])
    if (values != expected
        or type(values.get('pods')) is not int
        or values['pods'] not in densities
        or any(type(values[key]) is not type(value) for key, value in OPTIONS.items())):
        raise ValueError('wasm_memory density or pass is outside the selected runtime scope')
    pins = options.get('image_pins')
    if isinstance(pins, Mapping):
        pins = {role: dict(pin) if isinstance(pin, Mapping) else pin
                for role, pin in pins.items()}
    pins = resolve_image_pins(pins, path, key+'.image_pins', {'worker'})
    pin = pins['worker']
    selected = IMAGE_PIN if values['arm'] in ('runc-python', 'crun-python') else WAMR_PIN
    if (pin['config_digest'] != selected['config_digest'] or
        pin['source_ref'].partition('@')[2] != selected['source_ref'].partition('@')[2] or
        (pin['source_ref'] != selected['source_ref'] and
         (values['arm'] not in ('runc-python', 'crun-python') or
          not pin['source_ref'].startswith('oci-archive:/')))):
        raise ValueError('wasm_memory requires its exact selected workload leaf/config')
    return {**values, 'image_pins': pins}


def _images(selection, owner, resources, _actions):
    workers = tuple(vm.vm_id for vm in resources if vm.vm_id in selection.assigned_vm_ids
                    and vm.tier == 'cloud' and vm.tags.get('role') == 'worker')
    if len(workers) != 1:
        raise ValueError('wasm_memory requires one assigned worker')
    pin = selection.config['image_pins']['worker']
    wasm = selection.config['arm'] not in ('runc-python', 'crun-python')
    alias = {'runc-python': 'r12-python-control', 'crun-wamr': 'r12-wamr',
             'crun-python': 'r12-crun-python',
             'crun-wasmtime': 'r12-crun-wasmtime',
             'crun-wasmer': 'r12-crun-wasmer',
             'crun-wasmedge': 'r12-crun-wasmedge',
             'shim-wasmtime': 'r12-wasmtime-shim',
             'shim-wasmer': 'r12-wasmer-shim',
             'shim-wasmedge': 'r12-wasmedge-shim'}[selection.config['arm']]
    return (ImageDeclaration(owner, 'worker', pin['source_ref'],
                            alias, workers,
                            'wasi/wasm' if wasm else 'linux/amd64', pin['config_digest']),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'wasm_memory',
    requires=(CapabilityRequirement('orchestrator.kubernetes', 'assignment'),),
    resolve_options=resolve_options,
    plan_actions=lambda selection, _resources: (ModuleInvocation(selection.assigned_vm_ids),),
    plan_images=_images,
)
