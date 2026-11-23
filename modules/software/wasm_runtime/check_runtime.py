"""Fixed guest-side WAMR admission and additive config publication; no package setup."""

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

CRUN_SHA256 = '7ba407dd3bb64ff67eaee7c4ed39dba62cca367897b0df0bd5102751a3848e8f'
LIBRARY_SHA256 = 'd74d00cdbf76c5f523f97b435d88c772631c34f619446b26102c5620fb262fe6'
PREFIX = '/opt/continuum/wamr-863055080839'
WRAPPER = PREFIX+'/bin/crun-wamr'
HANDLER = {'runtime_type': 'io.containerd.runc.v2', 'pod_annotations': [],
           'container_annotations': ['module.wasm.image/variant'],
           'options': {'BinaryName': WRAPPER, 'SystemdCgroup': True}}
BLOCK = ('\n# Continuum reviewed WAMR derivative 863055080839\n'
         '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.crun-wamr]\n'
         '  runtime_type = "io.containerd.runc.v2"\n'
         '  pod_annotations = []\n'
         '  container_annotations = ["module.wasm.image/variant"]\n'
         '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.crun-wamr.options]\n'
         f'  BinaryName = "{WRAPPER}"\n  SystemdCgroup = true\n')
WRAPPER_BYTES = (f'#!/bin/sh\nexport LD_LIBRARY_PATH={PREFIX}/lib\n'
                 f'exec {PREFIX}/bin/crun "$@"\n').encode()


def require(value, message):
    """Stop before publication on an unsupported or mismatched native input."""
    if not value:
        raise ValueError(message)


def binary(path, digest):
    """Admit finite regular x86-64 ELF bytes, including the declared interpreter."""
    metadata = path.lstat()
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
            and 0 < metadata.st_size <= 8*1024*1024, 'invalid WAMR artifact file')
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
        if struct.unpack_from('<I', raw, entry)[0] == 3:
            start = struct.unpack_from('<Q', raw, entry+8)[0]
            length = struct.unpack_from('<Q', raw, entry+32)[0]
            require(raw[start:start+length] == b'/lib64/ld-linux-x86-64.so.2\0',
                    'WAMR ELF loader differs')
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


def render(raw):
    """Preserve the complete prior document and admit exactly one new handler."""
    require(len(raw) <= 256*1024, 'containerd config bound')
    before = tomllib.loads(raw.decode())
    cri = before['plugins']['io.containerd.grpc.v1.cri']['containerd']
    require(before.get('version') == 2 and cri['default_runtime_name'] == 'runc'
            and cri['snapshotter'] == 'overlayfs'
            and cri['runtimes']['runc']['runtime_type'] == 'io.containerd.runc.v2'
            and 'crun-wamr' not in cri['runtimes'], 'unsupported/preexisting WAMR route')
    after_raw = raw+BLOCK.encode()
    after = tomllib.loads(after_raw.decode())
    actual = after['plugins']['io.containerd.grpc.v1.cri']['containerd']['runtimes']
    require(actual.pop('crun-wamr') == HANDLER and after == before,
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
        ('crun', CRUN_SHA256), ('libiwasm.so', LIBRARY_SHA256))}
    environment = {'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C', 'LD_BIND_NOW': '1',
                   'LD_LIBRARY_PATH': str(stage)}
    probes = [checked(['/usr/bin/ldd', '-r', str(stage/name)], environment)
              for name in ('crun', 'libiwasm.so')]
    version = checked([str(stage/'crun'), '--version'], environment)
    require('+WASM:wamr' in version['stdout'] and 'bd480d8e2415' in version['stdout']
            and '863055080839' in version['stdout'], 'WAMR version/features differ')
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
                                    ('libiwasm.so', 'lib/libiwasm.so', 0o644)):
        target = prefix/destination
        shutil.copyfile(stage/source, target)
        target.chmod(mode)
        binary(target, artifacts[source]['sha256'])
    (prefix/'bin/crun-wamr').write_bytes(WRAPPER_BYTES)
    (prefix/'bin/crun-wamr').chmod(0o755)
    receipt = {'artifacts': artifacts, 'closure': probes, 'version': version,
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


if __name__ == '__main__':
    require(len(sys.argv) == 2, 'expected only the owned private staging directory')
    install(Path(sys.argv[1]))
