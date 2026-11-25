"""Pinned guest-side Wasm handler admission and additive publication; no package setup."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tomllib

CRUN_SHA256 = 'df652f9185eac00f8875977c0976e491e8c71cf222759b8be5a24d4e5c83eadb'
LIBRARY_SHA256 = 'd74d00cdbf76c5f523f97b435d88c772631c34f619446b26102c5620fb262fe6'
YAJL_SHA256 = 'dd69b14cd9f751d7ef2ee97c19cf7ca02a1ac16c752d4c3d108b709979d2c88e'
YAJL_NOTICE_SHA256 = 'b0a3a849e4055062939df1de9d957c639a6171188b70b511a76b661771c76775'
PREFIX = '/opt/continuum/wamr-0375d5e169e7'
WRAPPER = PREFIX+'/bin/crun-wamr'
HANDLER = {'runtime_type': 'io.containerd.runc.v2',
           'pod_annotations': ['module.wasm.image/variant'], 'container_annotations': [],
           'options': {'BinaryName': WRAPPER, 'SystemdCgroup': True}}
BLOCK = ('\n# Continuum reviewed WAMR derivative 0375d5e169e7\n'
         '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.crun-wamr]\n'
         '  runtime_type = "io.containerd.runc.v2"\n'
         '  pod_annotations = ["module.wasm.image/variant"]\n'
         '  container_annotations = []\n'
         '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.crun-wamr.options]\n'
         f'  BinaryName = "{WRAPPER}"\n  SystemdCgroup = true\n')
WRAPPER_BYTES = (f'#!/bin/sh\nexport LD_LIBRARY_PATH={PREFIX}/lib\n'
                 f'exec {PREFIX}/bin/crun "$@"\n').encode()
SHIM_SHA256 = '8445d5e4c8ccaf5331aba3408e25889beed2b5630f5fec065250ad9b32ae4cf6'
SHIM_BYTES = 22964168
SHIM_NAME = 'containerd-shim-wasmtime-v1'
SHIM_PREFIX = '/opt/continuum/wasmtime-shim-8445d5e4c8cc'
SHIM_PATH = SHIM_PREFIX+'/bin/'+SHIM_NAME
SHIM_HANDLER = {'runtime_type': 'io.containerd.wasmtime.v1', 'runtime_path': SHIM_PATH,
                'pod_annotations': [], 'container_annotations': []}
SHIM_BLOCK = ('\n# Continuum recovered Wasmtime shim 8445d5e4c8cc\n'
              '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.wasmtime]\n'
              '  runtime_type = "io.containerd.wasmtime.v1"\n'
              f'  runtime_path = "{SHIM_PATH}"\n'
              '  pod_annotations = []\n  container_annotations = []\n')
WASMER_SHIM_SHA256 = 'c7c69af80c9389c99b222e94e568d57e11726beb947bb24ba8e7b761bba77fb9'
WASMER_SHIM_BYTES = 26176888
WASMER_SHIM_NAME = 'containerd-shim-wasmer-v1'
WASMER_SHIM_PREFIX = '/opt/continuum/wasmer-shim-c7c69af80c93'
WASMER_SHIM_PATH = WASMER_SHIM_PREFIX+'/bin/'+WASMER_SHIM_NAME
WASMEDGE_SHIM_SHA256 = '5e488477e058c2fe738176dae24deaf6fe94bf967bca2e75900b0dfc8f59f34f'
WASMEDGE_SHIM_BYTES = 108898368
WASMEDGE_SHIM_NAME = 'containerd-shim-wasmedge-v1'
WASMEDGE_SHIM_PREFIX = '/opt/continuum/wasmedge-shim-5e488477e058'
WASMEDGE_SHIM_PATH = WASMEDGE_SHIM_PREFIX+'/bin/'+WASMEDGE_SHIM_NAME
WASMTIME_CRUN_SHA256 = '74f78585adc09c7dfe0e00fe9280ef94052e931e3c7dcc0dc5d87be9c2cf851a'
WASMTIME_CRUN_BYTES = 3496432
WASMTIME_LIBRARY_SHA256 = 'e33478ae0c3d40da767db5e76b69ccff4085a6e29509c2efddf3dd1300126045'
WASMTIME_LIBRARY_BYTES = 15371208
WASMTIME_PREFIX = '/opt/continuum/wasmtime23-4ed3258eefd2'
WASMTIME_PATCH = '4ed3258eefd216a69daed3c9549476be8daff78440a6f6a2535d02d3b700d2a8'
WASMTIME_ARCHIVE_SHA256 = '3b9e34e074123383cc9598eee52ef1fa4ee2401733276262ba172bcf964173de'
WASMTIME_NOTICE_SHA256 = '268872b9816f90fd8e85db5a28d33f8150ebb8dd016653fb39ef1f94f2686bc5'
WASMER_CRUN_SHA256 = 'd7ad7c918776eb8d01726c0fb83abbff044350c8a55b565016ec2c43c8fff697'
WASMER_CRUN_BYTES = 3499096
WASMER_LIBRARY_SHA256 = '38505b46260c049065e4dc2d4fe7caca15702b5ed7b26618ebc9cd5849da8da3'
WASMER_LIBRARY_BYTES = 42564312
WASMER_PREFIX = '/opt/continuum/wasmer435-a49e78a68512'
WASMER_PATCH = 'f04aafc91f1372f0698c7a6ba93cb7f925bf62d61b698b7c1101429730aa4536'
WASMER_ENV_PATCH = 'a49e78a6851228aa6633bb8aa7547ba9a336ea41b76b913ba4b866215c65d04f'
WASMER_ARCHIVE_SHA256 = '156858f5b535c0b0cb8eff1a5b28ebff3d350237693847433d14afa3ecddf779'
WASMER_NOTICE_SHA256 = '76dc7d305458d07478bc62669fe53dbfd3b94b95c5e00fbb45af1f492cbd7284'
WASMEDGE_CRUN_SHA256 = 'db430d8c47100120afea7cf787673e9ad1233591e1c857471e90a0b08f65049d'
WASMEDGE_CRUN_BYTES = 3487824
WASMEDGE_LIBRARY_SHA256 = 'a4c384231f42795b8dfb475f553fc23f7a63db664fca7d6a13f649f2a8d2f7a7'
WASMEDGE_LIBRARY_BYTES = 85256016
WASMEDGE_PREFIX = '/opt/continuum/wasmedge014-0c3665aadcc7'
WASMEDGE_PATCH = '0c3665aadcc79a958be8eeae5e19a5de1842bb0d92de950c01236586a9d8fb31'
WASMEDGE_ARCHIVE_SHA256 = '06581fab7fbb7e8f07b5f867adadafbe6e33fa6d5f44d0ed23d52cd8aa83d559'
WASMEDGE_NOTICE_SHA256 = 'c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4'
WASMEDGE_NOTICE_SOURCE = '5b7a8deaacc1382d77676537daeb93fc9db8c756'
PYTHON_CRUN_SHA256 = 'f9201099ae46573a30a30a7bf77b7ba1c4a0a97a690631784f805faf9fd871ad'
PYTHON_CRUN_BYTES = 3473672
PYTHON_PREFIX = '/opt/continuum/crun-python-f9201099ae46'
PYTHON_VERSION = '1.15.0.0.0.55-a27ae-dirty'
PYTHON_COMMIT = '2d478501c9e354480b3f9bf96a244b093e87bc94'
WASMEDGE_SYMBOLS = (
    'WasmEdge_ModuleInstanceInitWASI', 'WasmEdge_ConfigureCreate', 'WasmEdge_ConfigureDelete',
    'WasmEdge_ConfigureAddProposal', 'WasmEdge_ConfigureAddHostRegistration',
    'WasmEdge_VMCreate', 'WasmEdge_VMDelete', 'WasmEdge_VMRegisterModuleFromFile',
    'WasmEdge_VMGetImportModuleContext', 'WasmEdge_VMRunWasmFromFile',
    'WasmEdge_PluginLoadFromPath', 'WasmEdge_PluginInitWASINN', 'WasmEdge_ResultOK',
    'WasmEdge_StringCreateByCString')
WASMER_SYMBOLS = (
    'wat2wasm', 'wasm_module_delete', 'wasm_instance_delete', 'wasm_engine_delete',
    'wasm_store_delete', 'wasm_func_call', 'wasm_extern_as_func', 'wasm_instance_exports',
    'wasm_instance_new', 'wasm_store_new', 'wasm_module_new', 'wasm_engine_new',
    'wasm_byte_vec_new', 'wasm_byte_vec_delete', 'wasm_extern_vec_delete',
    'wasm_importtype_vec_delete', 'wasm_byte_vec_new_uninitialized', 'wasi_config_new',
    'wasi_config_arg', 'wasi_config_env', 'wasi_config_capture_stdout',
    'wasi_config_inherit_stdout',
    'wasi_env_new', 'wasm_module_imports', 'wasm_extern_vec_new_uninitialized',
    'wasi_get_imports', 'wasi_get_start_function', 'wasi_env_read_stdout', 'wasi_env_delete',
    'wasm_func_delete', 'wasi_env_initialize_instance')
WASMTIME_SYMBOLS = (
    'wasmtime_wat2wasm', 'wasm_engine_new', 'wasm_engine_delete', 'wasm_byte_vec_delete',
    'wasm_byte_vec_new_uninitialized', 'wasi_config_new', 'wasi_config_set_argv',
    'wasmtime_store_new', 'wasmtime_store_context', 'wasmtime_linker_new',
    'wasmtime_linker_define_wasi', 'wasmtime_module_new', 'wasi_config_inherit_argv',
    'wasi_config_inherit_stdout', 'wasi_config_inherit_stdin', 'wasi_config_inherit_stderr',
    'wasi_config_inherit_env', 'wasmtime_context_set_wasi', 'wasmtime_linker_module',
    'wasmtime_linker_get_default', 'wasmtime_func_call', 'wasmtime_module_delete',
    'wasmtime_store_delete', 'wasmtime_error_delete', 'wasmtime_error_message',
    'wasi_config_preopen_dir')


def crun_spec(arm):
    """Select one closed derivative without changing the original WAMR defaults."""
    if arm == 'crun-python':
        return {'prefix': PYTHON_PREFIX, 'wrapper': PYTHON_PREFIX+'/bin/crun-python',
                'sha256': PYTHON_CRUN_SHA256, 'bytes': PYTHON_CRUN_BYTES,
                'version': PYTHON_VERSION, 'commit': PYTHON_COMMIT, 'feature': 'wamr'}
    if arm == 'crun-wamr':
        return {'prefix': PREFIX, 'wrapper': WRAPPER, 'sha256': CRUN_SHA256, 'bytes': 3503016,
                'library': 'libiwasm.so', 'library_sha256': LIBRARY_SHA256,
                'library_bytes': 599896, 'patch': '0375d5e169e7',
                'version': '0+candidate.wamr2.1.0.bd480d8e2415.p0375d5e169e7', 'feature': 'wamr'}
    if arm == 'crun-wasmer':
        return {'prefix': WASMER_PREFIX, 'wrapper': WASMER_PREFIX+'/bin/crun-wasmer',
                'sha256': WASMER_CRUN_SHA256, 'bytes': WASMER_CRUN_BYTES,
                'library': 'libwasmer.so', 'library_sha256': WASMER_LIBRARY_SHA256,
                'library_bytes': WASMER_LIBRARY_BYTES, 'patch': WASMER_PATCH[:12],
                'env_patch': WASMER_ENV_PATCH[:12],
                'version': '0+candidate.wasmer4.3.5.bd480d8e2415.pf04aafc91f13.ea49e78a68512',
                'feature': 'wasmer'}
    if arm == 'crun-wasmedge':
        return {'prefix': WASMEDGE_PREFIX, 'wrapper': WASMEDGE_PREFIX+'/bin/crun-wasmedge',
                'sha256': WASMEDGE_CRUN_SHA256, 'bytes': WASMEDGE_CRUN_BYTES,
                'library': 'libwasmedge.so.0', 'library_sha256': WASMEDGE_LIBRARY_SHA256,
                'library_bytes': WASMEDGE_LIBRARY_BYTES, 'patch': WASMEDGE_PATCH[:12],
                'version': '0+candidate.wasmedge0.14.0.bd480d8e2415.p0c3665aadcc7',
                'feature': 'wasmedge'}
    require(arm == 'crun-wasmtime', 'unsupported crun arm')
    return {'prefix': WASMTIME_PREFIX, 'wrapper': WASMTIME_PREFIX+'/bin/crun-wasmtime',
            'sha256': WASMTIME_CRUN_SHA256, 'bytes': WASMTIME_CRUN_BYTES,
            'library': 'libwasmtime.so', 'library_sha256': WASMTIME_LIBRARY_SHA256,
            'library_bytes': WASMTIME_LIBRARY_BYTES, 'patch': WASMTIME_PATCH[:12],
            'version': '0+candidate.wasmtime23.0.1.bd480d8e2415.p4ed3258eefd2',
            'feature': 'wasmtime'}


def shim_spec(arm):
    """Select only the three recovered immutable shim cohorts."""
    if arm == 'shim-wasmtime':
        return {'name': SHIM_NAME, 'prefix': SHIM_PREFIX, 'path': SHIM_PATH,
                'sha256': SHIM_SHA256, 'bytes': SHIM_BYTES, 'handler': 'wasmtime',
                'runtime_type': 'io.containerd.wasmtime.v1', 'class': 'wasmtime-rc',
                'engine': 'Wasmtime 17.0.2 / wasi-common 17.0.0',
                'engine_annotation': 'wasmtime-17.0.2'}
    if arm == 'shim-wasmer':
        return {'name': WASMER_SHIM_NAME, 'prefix': WASMER_SHIM_PREFIX, 'path': WASMER_SHIM_PATH,
                'sha256': WASMER_SHIM_SHA256, 'bytes': WASMER_SHIM_BYTES, 'handler': 'wasmer',
                'runtime_type': 'io.containerd.wasmer.v1', 'class': 'wasmer-rc',
                'engine': 'Wasmer 4.1.2 / Wasix 0.12.0',
                'engine_annotation': 'wasmer-4.1.2-wasix-0.12.0'}
    require(arm == 'shim-wasmedge', 'unsupported shim arm')
    return {'name': WASMEDGE_SHIM_NAME, 'prefix': WASMEDGE_SHIM_PREFIX,
            'path': WASMEDGE_SHIM_PATH, 'sha256': WASMEDGE_SHIM_SHA256,
            'bytes': WASMEDGE_SHIM_BYTES, 'handler': 'wasmedge',
            'runtime_type': 'io.containerd.wasmedge.v1', 'class': 'wasmedge-rc',
            'engine': 'WasmEdge SDK 0.13.2 / sys 0.17.5 '
                      '(embedded observations; native version unqualified)',
            'engine_annotation': 'wasmedge-sdk-0.13.2-sys-0.17.5-native-unqualified'}


def require(value, message):
    """Stop before publication on an unsupported or mismatched native input."""
    if not value:
        raise ValueError(message)


def binary(path, digest, *, exact_size=None, static=False):
    """Admit finite regular x86-64 ELF bytes, including the declared interpreter."""
    metadata = path.lstat()
    bounded = (metadata.st_size == exact_size if exact_size is not None
               else 0 < metadata.st_size <= 8*1024*1024)
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1 and bounded,
            'invalid runtime artifact file')
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == digest, 'WAMR artifact hash differs')
    require(raw[:6] == b'\x7fELF\x02\x01' and struct.unpack_from('<H', raw, 18)[0] == 62,
            'WAMR artifact is not ELF amd64')
    offset = struct.unpack_from('<Q', raw, 32)[0]
    size, count = struct.unpack_from('<HH', raw, 54)
    require(size == 56 and 0 < count <= 128 and offset+size*count <= len(raw),
            'invalid WAMR ELF program table')
    for index in range(count):
        entry = offset+size*index
        kind = struct.unpack_from('<I', raw, entry)[0]
        require(not static or kind != 3, 'static shim has an ELF interpreter')
        if kind == 3:
            start = struct.unpack_from('<Q', raw, entry+8)[0]
            length = struct.unpack_from('<Q', raw, entry+32)[0]
            require(raw[start:start+length] == b'/lib64/ld-linux-x86-64.so.2\0',
                    'WAMR ELF loader differs')
        if static and kind == 2:
            start = struct.unpack_from('<Q', raw, entry+8)[0]
            length = struct.unpack_from('<Q', raw, entry+32)[0]
            require(length % 16 == 0 and start+length <= len(raw), 'invalid ELF dynamic table')
            for offset_dynamic in range(start, start+length, 16):
                tag = struct.unpack_from('<q', raw, offset_dynamic)[0]
                require(tag != 1, 'static shim has a shared library dependency')
                if tag == 0:
                    break
    require(not static or metadata.st_mode & 0o111 == 0o111, 'shim is not executable')
    return {'sha256': digest, 'bytes': len(raw), 'mode': stat.S_IMODE(metadata.st_mode)}


def checked(argv, environment):
    """Keep all closure diagnostics and reject relocation errors even with status zero."""
    result = subprocess.run(argv, env=environment, capture_output=True, timeout=20, check=False)
    require(len(result.stdout)+len(result.stderr) <= 65536, 'WAMR probe output bound')
    text = (result.stdout+result.stderr).decode('utf-8')
    require(result.returncode == 0 and not result.stderr and not re.search(
        r'not found|undefined symbol|symbol lookup error|unresolved|relocation error', text, re.I),
        'WAMR native probe failed: '+text[:1024])
    return {'argv': argv, 'returncode': result.returncode, 'stdout': text}


def private_yajl(text, path):
    """Require clean relocation resolving the selected SONAME to the exact private file."""
    require(not re.search(r'not found|undefined symbol|symbol lookup error|unresolved|'
                          r'relocation error', text, re.I), 'WAMR relocation diagnostic')
    selected = re.findall(r'^\s*libyajl\.so\.2\s+=>\s+(\S+)\s+\(0x[0-9a-f]+\)\s*$',
                          text, re.MULTILINE)
    require(selected == [str(path)], 'WAMR did not resolve its exact private YAJL library')


def render(raw, *, arm='crun-wamr'):
    """Preserve the complete prior document and admit exactly one new handler."""
    require(len(raw) <= 256*1024, 'containerd config bound')
    before = tomllib.loads(raw.decode())
    if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
        shim = shim_spec(arm)
        name = shim['handler']
        handler = {'runtime_type': shim['runtime_type'], 'runtime_path': shim['path'],
                   'pod_annotations': [], 'container_annotations': []}
        block = (f'\n# Continuum recovered {name} shim {shim["sha256"][:12]}\n'
                 f'[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.{name}]\n'
                 f'  runtime_type = "{shim["runtime_type"]}"\n'
                 f'  runtime_path = "{shim["path"]}"\n'
                 '  pod_annotations = []\n  container_annotations = []\n')
        if arm == 'shim-wasmtime':
            block = SHIM_BLOCK
    else:
        selected = crun_spec(arm)
        name = arm
        handler = {'runtime_type': 'io.containerd.runc.v2',
                   'pod_annotations': ['module.wasm.image/variant'], 'container_annotations': [],
                   'options': {'BinaryName': selected['wrapper'], 'SystemdCgroup': True}}
        block = BLOCK if arm == 'crun-wamr' else BLOCK.replace('crun-wamr', arm).replace(
            PREFIX, selected['prefix']).replace('0375d5e169e7',
                selected.get('patch', PYTHON_CRUN_SHA256[:12])).replace(
                'WAMR', {'crun-wasmer': 'Wasmer 4.3.5', 'crun-wasmedge': 'WasmEdge 0.14.0'}
                .get(arm, 'Wasmtime v23'))
        if arm == 'crun-python':
            handler['pod_annotations'] = []
            block = (f'\n# Continuum recovered native crun Python {PYTHON_CRUN_SHA256[:12]}\n'
                '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.crun-python]\n'
                '  runtime_type = "io.containerd.runc.v2"\n'
                '  pod_annotations = []\n  container_annotations = []\n'
                '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.crun-python.options]\n'
                f'  BinaryName = "{selected["wrapper"]}"\n  SystemdCgroup = true\n')
    cri = before['plugins']['io.containerd.grpc.v1.cri']['containerd']
    require(before.get('version') == 2 and cri['default_runtime_name'] == 'runc'
            and cri['snapshotter'] == 'overlayfs'
            and cri['runtimes']['runc']['runtime_type'] == 'io.containerd.runc.v2'
            and name not in cri['runtimes'], 'unsupported/preexisting runtime route')
    after_raw = raw+block.encode()
    after = tomllib.loads(after_raw.decode())
    actual = after['plugins']['io.containerd.grpc.v1.cri']['containerd']['runtimes']
    require(actual.pop(name) == handler and after == before,
            'WAMR rendering changes another containerd setting')
    return after_raw


def install(stage, config=Path('/etc/containerd/config.toml'), *, arm='crun-wamr'):
    """Validate native closure first; publish only new files and the additive stanza."""
    # Keep the closed native-only branch beside the existing publication guards.
    # pylint: disable=too-many-locals
    selected = crun_spec(arm)
    prefix = Path(selected['prefix'])
    require(not os.path.lexists(prefix), 'WAMR prefix already exists')
    metadata = config.lstat()
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
            and metadata.st_uid == 0 and not metadata.st_mode & 0o022,
            'untrusted containerd configuration')
    raw = config.read_bytes()
    rendered = render(raw, arm=arm)
    def admitted(path, digest):
        if arm == 'crun-wasmtime' and path.name == 'libwasmtime.so':
            return binary(path, digest, exact_size=WASMTIME_LIBRARY_BYTES)
        if arm == 'crun-wasmer' and path.name == 'libwasmer.so':
            return binary(path, digest, exact_size=WASMER_LIBRARY_BYTES)
        if arm == 'crun-wasmedge' and path.name == 'libwasmedge.so.0':
            return binary(path, digest, exact_size=WASMEDGE_LIBRARY_BYTES)
        return binary(path, digest)
    members = ((('crun', selected['sha256']), ('libyajl.so.2', YAJL_SHA256))
               if arm == 'crun-python' else (
        ('crun', selected['sha256']), (selected['library'], selected['library_sha256']),
        ('libyajl.so.2', YAJL_SHA256)))
    artifacts = {name: admitted(stage/name, digest) for name, digest in members}
    notice = stage/'yajl.LICENSE'
    require(notice.lstat().st_size == 1197
            and hashlib.sha256(notice.read_bytes()).hexdigest() == YAJL_NOTICE_SHA256,
            'YAJL package attribution differs')
    if arm == 'crun-wasmtime':
        require((stage/'wasmtime.LICENSE').lstat().st_size == 12243
                and hashlib.sha256((stage/'wasmtime.LICENSE').read_bytes()).hexdigest()
                == WASMTIME_NOTICE_SHA256, 'Wasmtime attribution differs')
    if arm == 'crun-wasmer':
        require((stage/'wasmer.LICENSE').lstat().st_size == 1097
                and hashlib.sha256((stage/'wasmer.LICENSE').read_bytes()).hexdigest()
                == WASMER_NOTICE_SHA256, 'Wasmer attribution differs')
    if arm == 'crun-wasmedge':
        require((stage/'wasmedge.LICENSE').lstat().st_size == 11357
                and hashlib.sha256((stage/'wasmedge.LICENSE').read_bytes()).hexdigest()
                == WASMEDGE_NOTICE_SHA256, 'WasmEdge source attribution differs')
    environment = {'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C', 'LD_BIND_NOW': '1',
                   'LD_LIBRARY_PATH': str(stage)}
    probes = [checked(['/usr/bin/ldd', '-r', str(stage/name)], environment)
              for name in artifacts]
    private_yajl(probes[0]['stdout'], stage/'libyajl.so.2')
    version = checked([str(stage/'crun'), '--version'], environment)
    version_prefix = ('crun version '+PYTHON_VERSION+'\ncommit: '+PYTHON_COMMIT+'\n'
                      if arm == 'crun-python' else (
        'crun version '+selected['version']+'\n'
        'commit: bd480d8e2415102292a6484f76b6ed17e744d683+patch.'+selected['patch']+
        ('+env.'+selected['env_patch'] if arm == 'crun-wasmer' else '')+'\n'))
    require(version['stdout'].startswith(version_prefix)
        and '+WASM:'+selected['feature'] in version['stdout'], 'WAMR version/features differ')
    library = ctypes.CDLL(str(stage/selected['library']), mode=os.RTLD_NOW) \
        if arm != 'crun-python' else None
    symbols = WASMEDGE_SYMBOLS if arm == 'crun-wasmedge' else (
        WASMER_SYMBOLS if arm == 'crun-wasmer' else (
        WASMTIME_SYMBOLS if arm == 'crun-wasmtime' else (
                   'wasm_runtime_init', 'wasm_runtime_destroy', 'wasm_runtime_load',
                   'wasm_runtime_unload', 'wasm_runtime_instantiate',
                   'wasm_runtime_set_wasi_args', 'wasm_runtime_lookup_function',
                   'wasm_runtime_create_exec_env', 'wasm_runtime_call_wasm',
                   'wasm_runtime_get_exception', 'wasm_runtime_get_wasi_exit_code',
                   'wasm_runtime_destroy_exec_env', 'wasm_runtime_deinstantiate')))
    if arm != 'crun-python':
        for symbol in symbols:
            getattr(library, symbol)
    require(config.read_bytes() == raw, 'containerd config changed during WAMR admission')
    for parent in (prefix.parent, *prefix.parent.parents):
        if not os.path.lexists(parent):
            continue
        metadata_parent = parent.lstat()
        require(stat.S_ISDIR(metadata_parent.st_mode) and metadata_parent.st_uid == 0
                and not metadata_parent.st_mode & 0o022, 'untrusted WAMR prefix parent')
    prefix.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    prefix.mkdir(mode=0o755)
    for directory in ('bin', 'lib'):
        (prefix/directory).mkdir(mode=0o755)
    files = (('crun', 'bin/crun', 0o755),
                                    ('libyajl.so.2', 'lib/libyajl.so.2', 0o644),
                                    ('yajl.LICENSE', 'lib/yajl.LICENSE', 0o644))
    if arm != 'crun-python':
        files = (files[0], (selected['library'], 'lib/'+selected['library'], 0o644), *files[1:])
    for source, destination, mode in files:
        target = prefix/destination
        shutil.copyfile(stage/source, target)
        target.chmod(mode)
        if source != 'yajl.LICENSE':
            admitted(target, artifacts[source]['sha256'])
    if arm == 'crun-wasmtime':
        shutil.copyfile(stage/'wasmtime.LICENSE', prefix/'lib/wasmtime.LICENSE')
        (prefix/'lib/wasmtime.LICENSE').chmod(0o644)
        require(hashlib.sha256((prefix/'lib/wasmtime.LICENSE').read_bytes()).hexdigest()
                == WASMTIME_NOTICE_SHA256, 'Installed Wasmtime attribution differs')
    if arm == 'crun-wasmer':
        shutil.copyfile(stage/'wasmer.LICENSE', prefix/'lib/wasmer.LICENSE')
        (prefix/'lib/wasmer.LICENSE').chmod(0o644)
        require(hashlib.sha256((prefix/'lib/wasmer.LICENSE').read_bytes()).hexdigest()
                == WASMER_NOTICE_SHA256, 'Installed Wasmer attribution differs')
    if arm == 'crun-wasmedge':
        shutil.copyfile(stage/'wasmedge.LICENSE', prefix/'lib/wasmedge.LICENSE')
        (prefix/'lib/wasmedge.LICENSE').chmod(0o644)
        require(hashlib.sha256((prefix/'lib/wasmedge.LICENSE').read_bytes()).hexdigest()
                == WASMEDGE_NOTICE_SHA256, 'Installed WasmEdge source attribution differs')
    wrapper = prefix/'bin'/arm
    wrapper.write_bytes(WRAPPER_BYTES if arm == 'crun-wamr' else
                        WRAPPER_BYTES.replace(PREFIX.encode(), str(prefix).encode()))
    wrapper.chmod(0o755)
    environment['LD_LIBRARY_PATH'] = str(prefix/'lib')
    installed = checked(['/usr/bin/ldd', '-r', str(prefix/'bin/crun')], environment)
    private_yajl(installed['stdout'], prefix/'lib/libyajl.so.2')
    installed_version = checked([str(wrapper), '--version'], environment)
    require(installed_version['stdout'] == version['stdout'], 'Installed WAMR version differs')
    receipt = {'artifacts': artifacts, 'closure': probes, 'version': version,
               'installed_closure': installed, 'installed_version': installed_version,
               'yajl_provenance': {'source_package': 'yajl', 'binary_package': 'libyajl2',
                   'version': '2.1.0-3ubuntu0.20.04.1', 'architecture': 'amd64',
                   'package_sha256':
                       '4851e77ae06f472224e71256a7a458be924acf60936f3018f17ffd5bf9a39005',
                   'library_sha256': YAJL_SHA256, 'notice_sha256': YAJL_NOTICE_SHA256,
                   'scope': 'private package member copy; not an installed guest package'},
               'before': raw.decode(), 'after': rendered.decode(),
               'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text(
                   encoding='ascii').strip()}
    if arm == 'crun-wasmtime':
        receipt['wasmtime_provenance'] = {'version': '23.0.1', 'input_archive_sha256':
            WASMTIME_ARCHIVE_SHA256, 'library_member': 'lib/libwasmtime.so',
            'library_sha256': WASMTIME_LIBRARY_SHA256, 'notice_sha256': WASMTIME_NOTICE_SHA256,
            'crun_sha256': WASMTIME_CRUN_SHA256, 'source_commit':
            'bd480d8e2415102292a6484f76b6ed17e744d683', 'patch_sha256': WASMTIME_PATCH,
            'resolved_symbols': list(symbols), 'guest_runtime_qualified': False}
    if arm == 'crun-python':
        receipt['python_provenance'] = {'version': PYTHON_VERSION, 'embedded_commit': PYTHON_COMMIT,
            'crun_sha256': PYTHON_CRUN_SHA256, 'dirty_build': True,
            'source_correspondence_qualified': False, 'license_closure_qualified': False,
            'historical_equivalence': False, 'guest_runtime_qualified': False,
            'engine_library_loaded': False}
    if arm == 'crun-wasmer':
        receipt['wasmer_provenance'] = {'version': '4.3.5', 'input_archive_sha256':
            WASMER_ARCHIVE_SHA256, 'library_member': 'lib/libwasmer.so',
            'library_sha256': WASMER_LIBRARY_SHA256, 'notice_sha256': WASMER_NOTICE_SHA256,
            'crun_sha256': WASMER_CRUN_SHA256, 'source_commit':
            'bd480d8e2415102292a6484f76b6ed17e744d683', 'patch_sha256': WASMER_PATCH,
            'environment_patch_sha256': WASMER_ENV_PATCH,
            'resolved_symbols': list(symbols), 'guest_runtime_qualified': False}
    if arm == 'crun-wasmedge':
        receipt['wasmedge_provenance'] = {'version': '0.14.0', 'input_archive_sha256':
            WASMEDGE_ARCHIVE_SHA256, 'library_member': 'lib/libwasmedge.so.0.1.0',
            'installed_library': 'libwasmedge.so.0', 'library_sha256': WASMEDGE_LIBRARY_SHA256,
            'notice_sha256': WASMEDGE_NOTICE_SHA256, 'notice_source_commit': WASMEDGE_NOTICE_SOURCE,
            'archive_bundled_notice': False, 'redistribution_qualified': False,
            'crun_sha256': WASMEDGE_CRUN_SHA256, 'source_commit':
            'bd480d8e2415102292a6484f76b6ed17e744d683', 'patch_sha256': WASMEDGE_PATCH,
            'resolved_symbols': list(symbols), 'guest_runtime_qualified': False}
    (prefix/'receipt.json').write_text(json.dumps(receipt, sort_keys=True), encoding='utf-8')
    (prefix/'receipt.json').chmod(0o600)
    temporary = config.with_name('.continuum-wamr-config.tmp' if arm == 'crun-wamr'
                                 else '.continuum-'+arm+'-config.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(rendered)
        require(config.read_bytes() == raw, 'containerd config changed before publication')
        temporary.chmod(stat.S_IMODE(metadata.st_mode))
        os.replace(temporary, config)
    finally:
        temporary.unlink(missing_ok=True)


def install_shim(stage, config=Path('/etc/containerd/config.toml'), *, arm='shim-wasmtime'):
    """Publish the recovered static shim at its fixed private path without executing it."""
    shim = shim_spec(arm)
    prefix = Path(shim['prefix'])
    require(not os.path.lexists(prefix), 'Wasm shim prefix already exists')
    metadata = config.lstat()
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
            and metadata.st_uid == 0 and not metadata.st_mode & 0o022,
            'untrusted containerd configuration')
    raw = config.read_bytes()
    rendered = render(raw, arm=arm)
    artifact = binary(stage/shim['name'], shim['sha256'], exact_size=shim['bytes'], static=True)
    require(artifact['mode'] == 0o755, 'shim artifact mode differs from 0755')
    for parent in (prefix.parent, *prefix.parent.parents):
        if not os.path.lexists(parent):
            continue
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and not info.st_mode & 0o022, 'untrusted Wasm shim prefix parent')
    require(config.read_bytes() == raw, 'containerd config changed during shim admission')
    prefix.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    prefix.mkdir(mode=0o755)
    (prefix/'bin').mkdir(mode=0o755)
    target = prefix/'bin'/shim['name']
    shutil.copyfile(stage/shim['name'], target)
    target.chmod(0o755)
    installed = binary(target, shim['sha256'], exact_size=shim['bytes'], static=True)
    receipt = {'artifacts': {shim['name']: artifact}, 'installed': installed,
               'engine_observation': shim['engine'],
               'scope': 'recovered binary identity; no handler or workload qualification',
               'before': raw.decode(), 'after': rendered.decode(),
               'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text(
                   encoding='ascii').strip()}
    (prefix/'receipt.json').write_text(json.dumps(receipt, sort_keys=True), encoding='utf-8')
    (prefix/'receipt.json').chmod(0o600)
    temporary = config.with_name('.continuum-'+shim['handler']+'-shim-config.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(rendered)
        require(config.read_bytes() == raw, 'containerd config changed before publication')
        temporary.chmod(stat.S_IMODE(metadata.st_mode))
        os.replace(temporary, config)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == '__main__':
    require(len(sys.argv) in (2, 3), 'expected the owned staging directory and optional arm')
    cli_arm = sys.argv[2] if len(sys.argv) == 3 else 'crun-wamr'
    require(cli_arm in ('crun-python', 'crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge',
                       'shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'),
            'unsupported runtime arm')
    if cli_arm in ('crun-python', 'crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge'):
        install(Path(sys.argv[1]), arm=cli_arm)
    else:
        install_shim(Path(sys.argv[1]), arm=cli_arm)
