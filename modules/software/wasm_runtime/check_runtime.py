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
        require(arm == 'crun-wamr', 'unsupported runtime arm')
        name, handler, block = 'crun-wamr', HANDLER, BLOCK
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


def install(stage, config=Path('/etc/containerd/config.toml')):
    """Validate native closure first; publish only new files and the additive stanza."""
    prefix = Path(PREFIX)
    require(not os.path.lexists(prefix), 'WAMR prefix already exists')
    metadata = config.lstat()
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
            and metadata.st_uid == 0 and not metadata.st_mode & 0o022,
            'untrusted containerd configuration')
    raw = config.read_bytes()
    rendered = render(raw)
    artifacts = {name: binary(stage/name, digest) for name, digest in (
        ('crun', CRUN_SHA256), ('libiwasm.so', LIBRARY_SHA256), ('libyajl.so.2', YAJL_SHA256))}
    notice = stage/'yajl.LICENSE'
    require(notice.lstat().st_size == 1197
            and hashlib.sha256(notice.read_bytes()).hexdigest() == YAJL_NOTICE_SHA256,
            'YAJL package attribution differs')
    environment = {'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C', 'LD_BIND_NOW': '1',
                   'LD_LIBRARY_PATH': str(stage)}
    probes = [checked(['/usr/bin/ldd', '-r', str(stage/name)], environment)
              for name in ('crun', 'libiwasm.so', 'libyajl.so.2')]
    private_yajl(probes[0]['stdout'], stage/'libyajl.so.2')
    version = checked([str(stage/'crun'), '--version'], environment)
    require(version['stdout'].startswith(
        'crun version 0+candidate.wamr2.1.0.bd480d8e2415.p0375d5e169e7\n'
        'commit: bd480d8e2415102292a6484f76b6ed17e744d683+patch.0375d5e169e7\n')
        and '+WASM:wamr' in version['stdout'], 'WAMR version/features differ')
    library = ctypes.CDLL(str(stage/'libiwasm.so'), mode=os.RTLD_NOW)
    for symbol in ('wasm_runtime_init', 'wasm_runtime_destroy', 'wasm_runtime_load',
                   'wasm_runtime_unload', 'wasm_runtime_instantiate',
                   'wasm_runtime_set_wasi_args', 'wasm_runtime_lookup_function',
                   'wasm_runtime_create_exec_env', 'wasm_runtime_call_wasm',
                   'wasm_runtime_get_exception', 'wasm_runtime_get_wasi_exit_code',
                   'wasm_runtime_destroy_exec_env', 'wasm_runtime_deinstantiate'):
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
    for source, destination, mode in (('crun', 'bin/crun', 0o755),
                                    ('libiwasm.so', 'lib/libiwasm.so', 0o644),
                                    ('libyajl.so.2', 'lib/libyajl.so.2', 0o644),
                                    ('yajl.LICENSE', 'lib/yajl.LICENSE', 0o644)):
        target = prefix/destination
        shutil.copyfile(stage/source, target)
        target.chmod(mode)
        if source != 'yajl.LICENSE':
            binary(target, artifacts[source]['sha256'])
    (prefix/'bin/crun-wamr').write_bytes(WRAPPER_BYTES)
    (prefix/'bin/crun-wamr').chmod(0o755)
    environment['LD_LIBRARY_PATH'] = str(prefix/'lib')
    installed = checked(['/usr/bin/ldd', '-r', str(prefix/'bin/crun')], environment)
    private_yajl(installed['stdout'], prefix/'lib/libyajl.so.2')
    installed_version = checked([str(prefix/'bin/crun-wamr'), '--version'], environment)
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
    (prefix/'receipt.json').write_text(json.dumps(receipt, sort_keys=True), encoding='utf-8')
    (prefix/'receipt.json').chmod(0o600)
    temporary = config.with_name('.continuum-wamr-config.tmp')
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
    require(cli_arm in ('crun-wamr', 'shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'),
            'unsupported runtime arm')
    if cli_arm == 'crun-wamr':
        install(Path(sys.argv[1]))
    else:
        install_shim(Path(sys.argv[1]), arm=cli_arm)
