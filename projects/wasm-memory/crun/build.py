"""Build the four private R12 crun derivatives with guest-local handler directories."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tarfile
import tempfile

from modules.software.wasm_runtime import check_runtime, descriptor
from projects.kube_results import write_files


HERE = Path(__file__).resolve().parent
HEADERS = {
    'wamr': None,
    'wasmtime': 'wasmtime-v23.0.1-x86_64-linux-c-api.tar.xz',
    'wasmer': 'wasmer-4.3.5-linux-amd64.tar.gz',
    'wasmedge': 'WasmEdge-0.14.0-ubuntu20.04_x86_64.tar.gz',
}
PATCHES = {
    'crun-wamr.patch': descriptor.PATCH,
    'crun-wasmtime.patch': descriptor.WASMTIME_PATCH,
    'crun-wasmer.patch': descriptor.WASMER_PATCH,
    'crun-wasmer-env.patch': descriptor.WASMER_ENV_PATCH,
    'crun-wasmedge.patch': descriptor.WASMEDGE_PATCH,
}
SYSTEM = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'TZ': 'UTC'}


def checked(path, expected, size):
    """Keep the exact checked input bytes through extraction or publication."""
    with open(path, 'rb', opener=lambda name, flags: os.open(
            name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ValueError(f'Unexpected file or size for {path.name}')
        raw = stream.read(size + 1)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f'Content differs for {path.name}')
    return raw


def inputs(directory):
    """Check all source archives, development packages, headers and patches before building."""
    pins = json.loads((HERE / 'inputs.json').read_bytes())
    payload = {name: checked(directory / name, pin['sha256'], pin['bytes'])
               for name, pin in pins.items()}
    for name, digest in PATCHES.items():
        path = HERE / name
        payload[name] = checked(path, digest, path.stat().st_size)
    return payload


def source_member(member, destination):
    """Strip the pinned upstream tree's first directory and confine its relative links."""
    path = PurePosixPath(member.name)
    if path.is_absolute() or '..' in path.parts or not path.parts:
        raise ValueError('Invalid source path')
    if len(path.parts) == 1 and member.isdir():
        return None
    if len(path.parts) < 2:
        raise ValueError('Missing source directory')
    return tarfile.data_filter(member.replace(name='/'.join(path.parts[1:])), destination)


def package_member(member, destination):
    """Keep only build inputs, including the Focal libcap link inside this sysroot."""
    name = str(PurePosixPath(member.name))
    if not name.startswith(('usr/include/', 'usr/lib/x86_64-linux-gnu/', 'lib/x86_64-linux-gnu/')):
        return None
    if (member.issym() and name == 'usr/lib/x86_64-linux-gnu/libcap.so'
            and member.linkname == '/lib/x86_64-linux-gnu/libcap.so.2.32'):
        member = member.replace(linkname='../../../lib/x86_64-linux-gnu/libcap.so.2.32')
    return tarfile.data_filter(member, destination)


def prepare_sysroot(root, payload):
    """Extract the six pinned debs privately without invoking any package scripts."""
    for name, raw in payload.items():
        if name.endswith('.deb'):
            data = subprocess.run(['/usr/bin/dpkg-deb', '--fsys-tarfile', '-'], input=raw,
                                  check=True, stdout=subprocess.PIPE, env=SYSTEM).stdout
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
                archive.extractall(root, filter=package_member)


def source(root, payload, engine):
    """Recreate the source with its gitlinks, then apply the engine patches in order."""
    tree = root / 'crun'
    oci = tree / 'libocispec'
    for name, folder in [('crun-installer', tree), ('libocispec', oci), ('yajl', oci/'yajl'),
                         ('runtime-spec', oci/'runtime-spec'), ('image-spec', oci/'image-spec')]:
        with tarfile.open(fileobj=io.BytesIO(payload[name+'.tar.gz'])) as archive:
            archive.extractall(folder, filter=source_member)
    patches = ['crun-'+engine+'.patch']
    if engine == 'wasmer':
        patches.append('crun-wasmer-env.patch')
    for patch in patches:
        subprocess.run(['/usr/bin/patch', '--batch', '--forward', '--fuzz=0', '-p1'],
                       cwd=tree, input=payload[patch], check=True, env=SYSTEM)
    for folder in (tree, oci, oci/'yajl'):
        (folder/'m4').mkdir(exist_ok=True)
    spec = check_runtime.crun_spec('crun-'+engine)
    revision = descriptor.SOURCE + '+patch.' + spec['patch']
    if engine == 'wasmer':
        revision += '+env.' + spec['env_patch']
    (tree/'.tarball-version').write_text(spec['version']+'\n', encoding='ascii')
    (tree/'.tarball-git-version.h').write_text(
        f'#ifndef GIT_VERSION\n# define GIT_VERSION "{revision}"\n#endif\n', encoding='ascii')
    return tree


def headers(root, payload, engine):
    """Use only the C API headers. Runtime libraries are admitted separately."""
    if engine == 'wamr':
        root.mkdir()
        for name, raw in payload.items():
            if name.endswith('.h'):
                (root/name).write_bytes(raw)
        return root
    with tarfile.open(fileobj=io.BytesIO(payload[HEADERS[engine]])) as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if (member.isfile() and 'include' in parts
                    and member.name.endswith(('.h', '.hh', '.inc'))):
                name = '/'.join(parts[parts.index('include'):])
                archive.extract(member.replace(name=name), root, filter='data')
    return root / 'include'


def compile_crun(root, sysroot, payload, engine):
    """Build against a private sysroot. No install step or target binary execution."""
    root.mkdir()
    tree = source(root, payload, engine)
    include = headers(root / 'headers', payload, engine)
    spec = check_runtime.crun_spec('crun-'+engine)
    flags = f'-O2 -g -ffile-prefix-map={root.parent}=/usr/src/continuum'
    link = f'-L{sysroot}/usr/lib/x86_64-linux-gnu -L{sysroot}/lib/x86_64-linux-gnu'
    if engine == 'wamr':
        flags += ' -Werror=incompatible-pointer-types -Werror=implicit-function-declaration'
        link += ' -pthread'
    env = dict(SYSTEM, HOME=str(root), TMPDIR=str(root), CC='/usr/bin/gcc', AR='/usr/bin/ar',
               RANLIB='/usr/bin/ranlib', LD='/usr/bin/ld', PYTHON='/usr/bin/python3',
               CONFIG_SITE='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
               PKG_CONFIG='/usr/bin/pkg-config', PKG_CONFIG_SYSROOT_DIR=str(sysroot),
               PKG_CONFIG_LIBDIR=(f'{sysroot}/usr/lib/x86_64-linux-gnu/pkgconfig:'
                                  f'{sysroot}/usr/share/pkgconfig'),
               CPPFLAGS=f'-I{sysroot}/usr/include -I{include}', CFLAGS=flags, LDFLAGS=link,
               SOURCE_DATE_EPOCH='1720989279')
    configure = ['/bin/bash', './configure', '--prefix='+spec['prefix']]
    configure.extend(('--with-' if arm == engine else '--without-')+arm for arm in HEADERS)
    configure.extend(['--without-mono', '--without-libkrun', '--without-spin',
                      '--without-python-bindings', '--without-lua-bindings', '--enable-caps',
                      '--enable-seccomp', '--enable-systemd', '--enable-dl',
                      '--disable-embedded-yajl', '--disable-criu'])
    for command in (['/usr/bin/autoreconf', '-fi'], configure, ['/usr/bin/make', '-j2', 'all']):
        subprocess.run(command, cwd=tree, env=env, check=True)
    return tree / 'crun'


def build(directory, output):
    """Expose the complete set only after every executable matches its guest-side pin."""
    payload = inputs(directory)
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        root = Path(tmp)
        sysroot = root / 'sysroot'
        prepare_sysroot(sysroot, payload)
        products = {}
        for engine in HEADERS:
            program = compile_crun(root / engine, sysroot, payload, engine)
            spec = check_runtime.crun_spec('crun-'+engine)
            products['crun-'+engine] = checked(program, spec['sha256'], spec['bytes'])
        write_files(output, products)


def main():
    """Build on the recorded Linux amd64 toolchain with operator-supplied local inputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', required=True, type=Path, help='Local files from inputs.json')
    parser.add_argument('--output', required=True, type=Path, help='New private output directory')
    args = parser.parse_args()
    os.umask(0o077)
    build(args.inputs, args.output)


if __name__ == '__main__':
    main()
