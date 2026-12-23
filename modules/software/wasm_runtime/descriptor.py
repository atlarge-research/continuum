"""Closed crun engine derivatives and recovered static shims on the maintained runc cohort."""

from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind,
)
from resource_manager.owned_plan import PlaybookAction

CRUN_SHA256 = 'c5d174c56019c73ba32dfedb6b7d6219ac7fdaeefa35f89fd8d43c7cc0c4e3ae'
CRUN_BYTES = 3501848
LIBRARY_SHA256 = 'd74d00cdbf76c5f523f97b435d88c772631c34f619446b26102c5620fb262fe6'
YAJL_SHA256 = 'dd69b14cd9f751d7ef2ee97c19cf7ca02a1ac16c752d4c3d108b709979d2c88e'
SOURCE = 'bd480d8e2415102292a6484f76b6ed17e744d683'
PATCH = '0375d5e169e7f15cd686300a3a3068f9e52044d189eb0c16060075b2cdae5830'
SHIM_SHA256 = '8445d5e4c8ccaf5331aba3408e25889beed2b5630f5fec065250ad9b32ae4cf6'
SHIM_BYTES = 22964168
WASMER_SHIM_SHA256 = 'c7c69af80c9389c99b222e94e568d57e11726beb947bb24ba8e7b761bba77fb9'
WASMER_SHIM_BYTES = 26176888
WASMEDGE_SHIM_SHA256 = '5e488477e058c2fe738176dae24deaf6fe94bf967bca2e75900b0dfc8f59f34f'
WASMEDGE_SHIM_BYTES = 108898368
WASMTIME_CRUN_SHA256 = '1df6dda45ce0aa86e4365b69b4676365df5584e3e4f5ae9e72967c55ff8bad32'
WASMTIME_CRUN_BYTES = 3494896
WASMTIME_LIBRARY_SHA256 = 'e33478ae0c3d40da767db5e76b69ccff4085a6e29509c2efddf3dd1300126045'
WASMTIME_LIBRARY_BYTES = 15371208
WASMTIME_PATCH = '4ed3258eefd216a69daed3c9549476be8daff78440a6f6a2535d02d3b700d2a8'
WASMER_CRUN_SHA256 = '3a2aea333fb7bb8e97a25ba7ad37b2846748d410e792e2d6b16b8c9794c282da'
WASMER_CRUN_BYTES = 3497360
WASMER_LIBRARY_SHA256 = '38505b46260c049065e4dc2d4fe7caca15702b5ed7b26618ebc9cd5849da8da3'
WASMER_LIBRARY_BYTES = 42564312
WASMER_PATCH = 'f04aafc91f1372f0698c7a6ba93cb7f925bf62d61b698b7c1101429730aa4536'
WASMER_ENV_PATCH = 'a49e78a6851228aa6633bb8aa7547ba9a336ea41b76b913ba4b866215c65d04f'
WASMEDGE_CRUN_SHA256 = 'b593680c50db476ab808d77c164c2e227bc9926619a2748697bbe4ce0ec62fe9'
WASMEDGE_CRUN_BYTES = 3486248
WASMEDGE_LIBRARY_SHA256 = 'a4c384231f42795b8dfb475f553fc23f7a63db664fca7d6a13f649f2a8d2f7a7'
WASMEDGE_LIBRARY_BYTES = 85256016
WASMEDGE_PATCH = '0c3665aadcc79a958be8eeae5e19a5de1842bb0d92de950c01236586a9d8fb31'
PYTHON_CRUN_SHA256 = 'f9201099ae46573a30a30a7bf77b7ba1c4a0a97a690631784f805faf9fd871ad'
PYTHON_CRUN_BYTES = 3473672
PLAYBOOKS = ('modules/software/wasm_runtime/install.yml',
             'modules/software/wasm_runtime/runtimeclass.yml')


class RuntimeFile(NamedTuple):
    """One controller input and its name in the worker staging directory."""

    name: str
    size: int
    sha256: str


_YAJL = RuntimeFile('libyajl.so.2', 51528, YAJL_SHA256)
ARTIFACTS = {
    'crun-wamr': {
        'crun': RuntimeFile('crun', CRUN_BYTES, CRUN_SHA256),
        'libiwasm': RuntimeFile('libiwasm.so', 599896, LIBRARY_SHA256),
        'libyajl': _YAJL,
    },
    'crun-python': {
        'crun_python': RuntimeFile('crun', PYTHON_CRUN_BYTES, PYTHON_CRUN_SHA256),
        'libyajl': _YAJL,
    },
    'crun-wasmtime': {
        'crun_wasmtime': RuntimeFile('crun', WASMTIME_CRUN_BYTES, WASMTIME_CRUN_SHA256),
        'libwasmtime': RuntimeFile('libwasmtime.so', WASMTIME_LIBRARY_BYTES,
                                   WASMTIME_LIBRARY_SHA256),
        'libyajl': _YAJL,
    },
    'crun-wasmer': {
        'crun_wasmer': RuntimeFile('crun', WASMER_CRUN_BYTES, WASMER_CRUN_SHA256),
        'libwasmer': RuntimeFile('libwasmer.so', WASMER_LIBRARY_BYTES, WASMER_LIBRARY_SHA256),
        'libyajl': _YAJL,
    },
    'crun-wasmedge': {
        'crun_wasmedge': RuntimeFile('crun', WASMEDGE_CRUN_BYTES, WASMEDGE_CRUN_SHA256),
        'libwasmedge': RuntimeFile('libwasmedge.so.0', WASMEDGE_LIBRARY_BYTES,
                                   WASMEDGE_LIBRARY_SHA256),
        'libyajl': _YAJL,
    },
    'shim-wasmtime': {
        'shim_wasmtime': RuntimeFile('containerd-shim-wasmtime-v1', SHIM_BYTES, SHIM_SHA256),
    },
    'shim-wasmer': {
        'shim_wasmer': RuntimeFile('containerd-shim-wasmer-v1', WASMER_SHIM_BYTES,
                                  WASMER_SHIM_SHA256),
    },
    'shim-wasmedge': {
        'shim_wasmedge': RuntimeFile('containerd-shim-wasmedge-v1', WASMEDGE_SHIM_BYTES,
                                    WASMEDGE_SHIM_SHA256),
    },
}


def runtime_arm(options):
    """Match the complete input set before selecting a runtime."""
    if not isinstance(options, Mapping):
        raise ValueError('wasm_runtime requires exact artifact records')
    for arm, files in ARTIFACTS.items():
        if options.keys() == files.keys():
            return arm
    raise ValueError('wasm_runtime requires exactly one closed crun or shim artifact set')


def resolve_options(options, _path, _key):
    """Admit one exact artifact set at explicit private locators."""
    result = {}
    for name, artifact in ARTIFACTS[runtime_arm(options)].items():
        row = options[name]
        # One closed artifact record, with no user-selected executable or engine cohort.
        # pylint: disable-next=too-many-boolean-expressions
        if (not isinstance(row, Mapping) or set(row) != {'path', 'sha256'}
            or row['sha256'] != artifact.sha256 or not isinstance(row['path'], str)
            or '\0' in row['path'] or not Path(row['path']).is_absolute()
            or str(Path(row['path'])) != row['path'] or '..' in Path(row['path']).parts):
            raise ValueError('wasm_runtime requires exact pinned absolute artifact locators')
        result[name] = dict(row)
    return result


def actions(selection, resources):
    """Keep worker service changes and controller API writes under their actual owner."""
    selected = tuple(vm for vm in resources if vm.vm_id in selection.assigned_vm_ids)
    controller = tuple(vm.vm_id for vm in selected if vm.tags.get('role') == 'controller')
    worker = tuple(vm.vm_id for vm in selected if vm.tags.get('role') == 'worker')
    if (len(selected) != 2 or len(controller) != 1 or len(worker) != 1
        or any(vm.tier != 'cloud' for vm in selected)):
        raise ValueError('wasm_runtime requires exactly one cloud controller and worker')
    return (PlaybookAction(PLAYBOOKS[0], worker), PlaybookAction(PLAYBOOKS[1], controller))


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE, 'wasm_runtime', software_role='addon',
    requires=(CapabilityRequirement('orchestrator.kubernetes', 'assignment'),),
    resolve_options=resolve_options, plan_actions=actions,
)
