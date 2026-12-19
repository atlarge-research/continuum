"""Kata guest identity, storage, packages and scoped runtime fixtures."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT/'roles/resource_manager/kata_containers/files/devmapper.py'
GUEST = 'a0000000-0000-0000-0000-000000000001'
OWNER = 'software.module:kata'
PACKAGES = ['docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
            'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy', 'containerd.io=1.7.27-1']


def helper():
    """Load the exact file copied to the guest, without executing its entry point."""
    spec = importlib.util.spec_from_file_location('guest_devmapper', HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def devmapper_observation(guest_uuid, owner):
    """Match the worker's helper receipt, backing file identities and kernel loop order."""
    root = '/var/lib/continuum-kata-devmapper/'+guest_uuid
    pool = 'continuum-kata-'+guest_uuid.replace('-', '')
    source_hash = hashlib.sha256(HELPER.read_bytes()).hexdigest()
    raw = ('0 41943040 thin-pool 0 4330/2621440 7476/327680 - rw '
           'discard_passdown queue_if_no_space - 1024')
    observed = {'status_result': 'verified', 'owner': owner, 'guest_uuid': guest_uuid,
        'commands': [{'kernel_loop_holders': {}}, {
            'argv': ['/usr/sbin/dmsetup', 'status', pool],
            'returncode': 0, 'stdout': raw+' \n', 'stderr': ''}],
        'status': {'raw': raw,
            'metadata': {'used_blocks': 4330, 'total_blocks': 2621440, 'block_bytes': 4096},
            'data': {'used_blocks': 7476, 'total_blocks': 327680, 'block_bytes': 65536}},
        'pool_name': pool, 'root_path': root,
        'source_sha256': source_hash,
        'receipt': {'uid': 0, 'schema_version': 1, 'pool_name': pool, 'owner': owner,
            'guest_uuid': guest_uuid, 'files': {}}, 'loops': {},
        'physical': {'filesystem_available_before_bytes': 8*1024**3,
            'filesystem_available_bytes': 8*1024**3-4096,
            'backing_allocated_bytes': {'data': 4096, 'meta': 8192}}}
    for index, (name, size) in enumerate((('meta', 10*1024**3), ('data', 20*1024**3))):
        observed['receipt']['files'][name] = {
            'name': name, 'bytes': size, 'device': 42, 'inode': index+100}
        observed['loops'][name] = {'backing': root+'/'+name, 'bytes': size,
            'device': '7:'+str(index), 'backing_inode': index+100,
            'backing_device': f'{os.major(42)}:{os.minor(42)}'}
    observed['pool_uuid'] = ('CONTINUUM-KATA-'+guest_uuid.replace('-', '')+'-'+
                             hashlib.sha256(owner.encode()).hexdigest()[:16])
    observed['table'] = '0 41943040 thin-pool 7:0 7:1 128 32768 0'
    observed['holders'] = {name: {'device': loop['device'], 'holders': [
        {'device': '253:0\n', 'kernel_name': 'dm-0', 'name': pool+'\n',
         'uuid': observed['pool_uuid']+'\n'}]} for name, loop in observed['loops'].items()}
    return observed


def kata_context(owner, arm="kata-qemu", metrics=False):
    """Build the selected runtime context only when a test needs the software phase."""
    from modules.software.kube_kata import descriptor, runtime
    from tests.unit.kubernetes_fixtures import kata_options
    from tests.unit.scoped_software_fixtures import software_context

    options = descriptor.DESCRIPTOR.resolve_options(kata_options(arm, metrics), "fixture", "config")
    fixture, context = software_context(owner, descriptor.DESCRIPTOR, options)
    return fixture, runtime, context


def kata_query(fixture, context, _context, guest, arguments, **options):
    """Simulate native Kata, Jaeger and guest queries for an assigned target."""
    # pylint: disable=too-many-return-statements
    from modules.software.kube_kata import descriptor

    fixture.assertEqual(_context.selection.id, context.selection.id)
    fixture.assertIn(guest, [binding for _resource, binding in context.targets])
    if arguments[0] == '/usr/bin/dpkg-query':
        return ['containerd.io=1.7.27-1', 'docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
                'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy']
    if arguments[0] == "/usr/bin/kubectl":
        fixture.assertIsNotNone(options["stderr_policy"])
        return [json.dumps({"items": [{"metadata": {"name": name}, "handler": name}
                                     for name in ("kata-qemu", "kata-fc", "runc")]})]
    if arguments[0] == "/opt/kata/bin/kata-runtime":
        return ["kata-runtime  : 3.1.3", "   OCI specs: 1.0.2-dev"]
    if arguments[:4] == ["sudo", "-n", "/bin/sh", "-c"]:
        return []
    if arguments[0] == "cat":
        hypervisor = "qemu" if "qemu" in arguments[1] else "fc"
        return ["#!/bin/bash", "KATA_CONF_FILE=/opt/kata/share/defaults/kata-containers/"
                f"configuration-{hypervisor}.toml /opt/kata/bin/containerd-shim-kata-v2 \"$@\""]
    if arguments[:3] == ["sudo", "-n", "cat"]:
        if arguments[-1] == "/etc/containerd/config.toml":
            return ['[plugins."io.containerd.grpc.v1.cri".containerd]',
                    'snapshotter="overlayfs"', 'default_runtime_name="runc"',
                    *[f'[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.kata-{name}]\n'
                      f'runtime_type="io.containerd.kata-{name}.v2"'
                      for name in ("qemu", "fc")]]
        return ['[runtime]', 'enable_tracing=true']
    if arguments[:4] == ["sudo", "-n", "docker", "inspect"]:
        return [json.dumps([{"State": {"Running": True}, "Image": descriptor.JAEGER_CONFIG,
            "Config": {"Image": fixture.images["jaeger"][1], "Labels": {
                "io.continuum.owner": "software.module:" + context.selection.id,
                "io.continuum.guest_uuid": guest.uuid}}}])]
    if arguments[:4] == ["sudo", "-n", "docker", "image"]:
        return [json.dumps([{"Id": descriptor.JAEGER_CONFIG,
                             "RepoDigests": [fixture.images["jaeger"][1]]}])]
    if arguments[0] == "curl":
        return ['{"data": [], "errors": null}']
    output, errors = fixture.command(["ssh", "--", guest.name + "@" + guest.ip, *arguments])
    fixture.assertFalse(errors)
    if arguments[-1] == "info":
        result = json.loads(output[0])
        result["config"]["containerd"] = {
            "snapshotter": "overlayfs", "defaultRuntimeName": "runc",
            "runtimes": {"kata-" + name: {"runtimeType": f"io.containerd.kata-{name}.v2"}
                         for name in ("qemu", "fc")}}
        return [json.dumps(result)]
    return output
