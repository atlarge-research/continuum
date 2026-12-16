"""Install one closed additive Wasm route on the exact assigned worker."""

import hashlib
import json
import os
from pathlib import Path
import stat
import tomllib

from infrastructure.orchestration_schema import guest_login_name
from infrastructure.qemu.qemu import BaseRecipe
from infrastructure.pinned_image_registry import OwnedRegistry, SharedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.image_requirements import verified_image_ref
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.software.kubernetes.runtime_assets import check_containerd_config
from modules.software.phase_execution import retained_query
from modules.software.wasm_runtime import descriptor, check_runtime

PREFIX, WRAPPER, HANDLER = check_runtime.PREFIX, check_runtime.WRAPPER, check_runtime.HANDLER


def require(value, message):
    """Reject unsupported scope or current identity without mutating another owner."""
    if not value:
        raise ValueError(message)


def verify_artifacts(options):
    """Read bounded exact bytes before QEMU, registry or software effects."""
    options = descriptor.resolve_options(options, 'wasm_runtime', 'config')
    result = {}
    if any(key in options for key in ('shim_wasmtime', 'shim_wasmer', 'shim_wasmedge')):
        key, = options
        shim = check_runtime.shim_spec('shim-'+key.removeprefix('shim_'))
        inputs = ((key, shim['bytes']),)
    elif 'crun_wasmtime' in options:
        inputs = (('crun_wasmtime', descriptor.WASMTIME_CRUN_BYTES),
                  ('libwasmtime', descriptor.WASMTIME_LIBRARY_BYTES), ('libyajl', 51528))
    elif 'crun_wasmer' in options:
        inputs = (('crun_wasmer', descriptor.WASMER_CRUN_BYTES),
                  ('libwasmer', descriptor.WASMER_LIBRARY_BYTES), ('libyajl', 51528))
    elif 'crun_wasmedge' in options:
        inputs = (('crun_wasmedge', descriptor.WASMEDGE_CRUN_BYTES),
                  ('libwasmedge', descriptor.WASMEDGE_LIBRARY_BYTES), ('libyajl', 51528))
    elif 'crun_python' in options:
        inputs = (('crun_python', descriptor.PYTHON_CRUN_BYTES), ('libyajl', 51528))
    else:
        inputs = (('crun', descriptor.CRUN_BYTES), ('libiwasm', 599896), ('libyajl', 51528))
    for name, expected_size in inputs:
        path = Path(options[name]['path'])
        with path.open('rb') as stream:
            metadata = os.fstat(stream.fileno())
            require(stat.S_ISREG(metadata.st_mode) and metadata.st_size == expected_size,
                    'Wasm input is not a bounded regular file')
            raw = stream.read(expected_size+1)
            after = os.fstat(stream.fileno())
            require(all(getattr(after, key) == getattr(metadata, key) for key in (
                'st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')),
                'Wasm input changed during admission')
        require(len(raw) == expected_size
                and hashlib.sha256(raw).hexdigest() == options[name]['sha256'],
                'Wasm input bytes differ')
        result[name] = raw
    return result


def preflight(experiment, plan, selection, actions):
    """Bind the one addon to the complete maintained runc provider, in normal order."""
    if 'benchmark' in plan.targets:
        benchmark = experiment.benchmark
        arm = ('crun-python' if 'crun_python' in selection.config else
               'crun-wasmedge' if 'crun_wasmedge' in selection.config else
               'crun-wasmer' if 'crun_wasmer' in selection.config else
               'crun-wasmtime' if 'crun_wasmtime' in selection.config else
               'shim-wasmedge' if 'shim_wasmedge' in selection.config else
               'shim-wasmer' if 'shim_wasmer' in selection.config else
               'shim-wasmtime' if 'shim_wasmtime' in selection.config else 'crun-wamr')
        require(benchmark is not None and benchmark.descriptor.name == 'wasm_memory'
                and benchmark.config.get('arm') == arm
                and benchmark.assigned_vm_ids == selection.assigned_vm_ids,
                'Wasm benchmark requires the exact matching runtime addon arm and assignment')
    verify_artifacts(selection.config)
    owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
    binding, = (row for row in experiment.capability_bindings
                if row.consumer == owner and row.capability == 'orchestrator.kubernetes')
    provider_id, = binding.providers
    provider, = (row for row in experiment.software if row.id == provider_id.id)
    require(provider.descriptor.name == 'kube_kata' and provider.config['runtime'] == 'runc'
            and provider.config['runtime_filesystem'] == 'overlayfs'
            and provider.config['kube_version'] == 'v1.27.0'
            and selection.assigned_vm_ids == provider.assigned_vm_ids
            and len(experiment.software) == 2
            and list(experiment.software).index(provider)
            < list(experiment.software).index(selection)
            and sum(row.descriptor.name == 'wasm_runtime' for row in experiment.software) == 1
            and experiment.provider.config.get('guest_release') == '22.04'
            and experiment.run.required_prior_phase is None
            and not experiment.run.prepare_for_resume,
            'Wasm requires one fresh maintained Jammy runc provider before its addon')
    resources = experiment.infrastructure.resources
    expected = descriptor.actions(selection, resources)
    require(tuple(entry.action for entry in actions) == expected
            and all(entry.owner == owner and entry.owner_type == 'wasm_runtime'
                    for entry in actions), 'Wasm action ownership differs')
    phase, = (row for row in plan.phases if row.phase == 'software')
    require(not any(image.owner == 'software.module:'+selection.id for image in phase.images),
            'Wasm addon declares no substitute images')


def base_recipe(selection, _registry_authority):
    """Keep the provider base intact; fail artifact mismatch before base effects."""
    verify_artifacts(selection.config)
    return BaseRecipe((), {})


def runtime_class(owner, *, arm='crun-wamr'):
    """One explicit name, created rather than updating or adopting an existing object."""
    if arm == 'crun-python':
        return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                'metadata': {'name': arm, 'annotations': {'io.continuum.owner': owner,
                    'io.continuum.crun': descriptor.PYTHON_CRUN_SHA256,
                    'io.continuum.embedded-commit': check_runtime.PYTHON_COMMIT}}, 'handler': arm}
    if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
        shim = check_runtime.shim_spec(arm)
        return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                'metadata': {'name': shim['class'], 'annotations': {'io.continuum.owner': owner,
                    'io.continuum.artifact': shim['sha256'],
                    'io.continuum.engine-observation': shim['engine_annotation']}},
                'handler': shim['handler']}
    if arm == 'crun-wasmtime':
        return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                'metadata': {'name': arm, 'annotations': {'io.continuum.owner': owner,
                    'io.continuum.source': descriptor.SOURCE,
                    'io.continuum.patch': descriptor.WASMTIME_PATCH,
                    'io.continuum.crun': descriptor.WASMTIME_CRUN_SHA256,
                    'io.continuum.library': descriptor.WASMTIME_LIBRARY_SHA256}}, 'handler': arm}
    if arm == 'crun-wasmer':
        return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                'metadata': {'name': arm, 'annotations': {'io.continuum.owner': owner,
                    'io.continuum.source': descriptor.SOURCE,
                    'io.continuum.patch': descriptor.WASMER_PATCH,
                    'io.continuum.environment-patch': descriptor.WASMER_ENV_PATCH,
                    'io.continuum.crun': descriptor.WASMER_CRUN_SHA256,
                    'io.continuum.library': descriptor.WASMER_LIBRARY_SHA256}}, 'handler': arm}
    if arm == 'crun-wasmedge':
        return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                'metadata': {'name': arm, 'annotations': {'io.continuum.owner': owner,
                    'io.continuum.source': descriptor.SOURCE,
                    'io.continuum.patch': descriptor.WASMEDGE_PATCH,
                    'io.continuum.crun': descriptor.WASMEDGE_CRUN_SHA256,
                    'io.continuum.library': descriptor.WASMEDGE_LIBRARY_SHA256}}, 'handler': arm}
    require(arm == 'crun-wamr', 'Unsupported Wasm runtime arm')
    return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
            'metadata': {'name': 'crun-wamr', 'annotations': {'io.continuum.owner': owner,
                'io.continuum.source': descriptor.SOURCE, 'io.continuum.patch': descriptor.PATCH}},
            'handler': 'crun-wamr'}


def prepare(context):
    """Materialize bounded immutable inputs before any software playbook starts."""
    artifacts = verify_artifacts(context.selection.config)
    shim = next((key for key in ('shim_wasmtime', 'shim_wasmer', 'shim_wasmedge')
                 if key in context.selection.config), None)
    arm = ('shim-'+shim.removeprefix('shim_') if shim else
           'crun-python' if 'crun_python' in context.selection.config else
           'crun-wasmedge' if 'crun_wasmedge' in context.selection.config else
           'crun-wasmer' if 'crun_wasmer' in context.selection.config else
           'crun-wasmtime' if 'crun_wasmtime' in context.selection.config else 'crun-wamr')
    spec = check_runtime.shim_spec(arm) if shim else None
    crun = check_runtime.crun_spec(arm) if not shim else None
    prefix = spec['prefix'] if shim else crun['prefix']
    files = (((shim, spec['name']),) if shim else
             (('crun_python', 'crun'), ('libyajl', 'libyajl.so.2')) if arm == 'crun-python' else
             (('crun_wasmtime', 'crun'), ('libwasmtime', 'libwasmtime.so'),
              ('libyajl', 'libyajl.so.2')) if arm == 'crun-wasmtime' else
             (('crun_wasmer', 'crun'), ('libwasmer', 'libwasmer.so'),
              ('libyajl', 'libyajl.so.2')) if arm == 'crun-wasmer' else
             (('crun_wasmedge', 'crun'), ('libwasmedge', 'libwasmedge.so.0'),
              ('libyajl', 'libyajl.so.2')) if arm == 'crun-wasmedge' else
             (('crun', 'crun'), ('libiwasm', 'libiwasm.so'), ('libyajl', 'libyajl.so.2')))
    for key, name in files:
        write_private_receipt(context.scratch/name, artifacts[key], 'Wasm prepared artifact')
    owner = 'software.module:'+context.selection.id
    controller, = (guest for resource, guest in context.targets
                   if resource.tags.get('role') == 'controller')
    worker, = (guest for resource, guest in context.targets
               if resource.tags.get('role') == 'worker')
    variables = {'wasm_runtime_source': str(context.scratch), 'wasm_runtime_owner': owner,
                 'wasm_runtime_class': json.dumps(runtime_class(owner, arm=arm)),
                 'wasm_runtime_arm': arm,
                 'wasm_runtime_files': [{'name': name,
                     'mode': '0755' if key in (
                         'crun', 'crun_python', 'crun_wasmtime',
                         'crun_wasmer', 'crun_wasmedge', shim)
                             else '0644'}
                     for key, name in files]}

    def inventory(guest, group):
        return {'all': {'vars': variables, 'children': {group: {'hosts': {f'vm_{guest.vm_id}': {
            'ansible_host': guest.ip, 'ansible_user': guest_login_name(guest.name),
            'ansible_ssh_private_key_file': str(context.ssh_key)}}}}}}

    require(isinstance(context.forwards, RegistryForwards)
            and isinstance(context.forwards.registry, (OwnedRegistry, SharedRegistry))
            and (isinstance(context.forwards.registry, SharedRegistry)
                 or context.forwards.registry.listener_nonce is not None)
            and context.forwards.registry.guest_authority == context.forwards.registry.loopback
            and all(guest in context.forwards.guests for _resource, guest in context.targets),
            'Wasm requires the existing exact owned registry forwards')
    pause, = (image for image in context.images if image.role == 'pause')
    staged, = (image for image in context.staged_images
               if isinstance(image, StagedImage) and image.local_name == pause.local_name)
    require((pause.owner, 'pause') in staged.bindings
            and pause.target_vm_ids == context.selection.assigned_vm_ids
            and staged.identity.manifest_digest == pause.source_manifest_digest
            and staged.identity.config_digest == pause.expected_config_digest
            and staged.identity.platform == pause.platform == 'linux/amd64',
            'Wasm provider pause image identity differs')
    authority = context.forwards.registry.loopback
    pause_ref = verified_image_ref(context.images, {staged.local_name: staged.immutable_ref},
                                   authority, pause.owner, 'pause',
                                   mapped_repository=context.forwards.registry.destination(pause))

    def query(guest, arguments):
        policy = accept_kubectl_trace_stderr if arguments[0] == '/usr/bin/kubectl' else None
        return retained_query(context, guest, arguments, stderr_policy=policy)

    def after_action(index):
        context.forwards.assert_live()
        if index == 0:
            receipt = json.loads('\n'.join(query(worker, ['sudo', '-n', 'cat',
                                                           prefix+'/receipt.json'])))
            require(check_runtime.render(receipt['before'].encode(), arm=arm).decode()
                    == receipt['after'],
                    'Wasm guest config receipt differs')
            raw = '\n'.join(query(worker, ['sudo', '-n', 'cat', '/etc/containerd/config.toml']))
            require(tomllib.loads(raw) == tomllib.loads(receipt['after']),
                    'Installed Wasm config differs')
            if arm == 'crun-wasmtime':
                provenance = receipt['wasmtime_provenance']
                require(all(provenance[key] == value for key, value in {
                    'version': '23.0.1', 'input_archive_sha256':
                        check_runtime.WASMTIME_ARCHIVE_SHA256,
                    'library_member': 'lib/libwasmtime.so', 'library_sha256':
                        descriptor.WASMTIME_LIBRARY_SHA256,
                    'crun_sha256': descriptor.WASMTIME_CRUN_SHA256,
                    'source_commit': descriptor.SOURCE, 'patch_sha256': descriptor.WASMTIME_PATCH,
                    'notice_sha256': check_runtime.WASMTIME_NOTICE_SHA256,
                    'resolved_symbols': list(check_runtime.WASMTIME_SYMBOLS),
                    'guest_runtime_qualified': False}.items()),
                    'Installed Wasmtime v23 provenance differs')
            if arm == 'crun-wasmer':
                provenance = receipt['wasmer_provenance']
                require(all(provenance[key] == value for key, value in {
                    'version': '4.3.5', 'input_archive_sha256':
                        check_runtime.WASMER_ARCHIVE_SHA256,
                    'library_member': 'lib/libwasmer.so', 'library_sha256':
                        descriptor.WASMER_LIBRARY_SHA256,
                    'crun_sha256': descriptor.WASMER_CRUN_SHA256,
                    'source_commit': descriptor.SOURCE, 'patch_sha256': descriptor.WASMER_PATCH,
                    'environment_patch_sha256': descriptor.WASMER_ENV_PATCH,
                    'notice_sha256': check_runtime.WASMER_NOTICE_SHA256,
                    'resolved_symbols': list(check_runtime.WASMER_SYMBOLS),
                    'guest_runtime_qualified': False}.items()),
                    'Installed corrected Wasmer 4.3.5 provenance differs')
            if arm == 'crun-wasmedge':
                provenance = receipt['wasmedge_provenance']
                require(all(provenance[key] == value for key, value in {
                    'version': '0.14.0', 'input_archive_sha256':
                        check_runtime.WASMEDGE_ARCHIVE_SHA256,
                    'library_member': 'lib/libwasmedge.so.0.1.0',
                    'installed_library': 'libwasmedge.so.0', 'library_sha256':
                        descriptor.WASMEDGE_LIBRARY_SHA256,
                    'crun_sha256': descriptor.WASMEDGE_CRUN_SHA256,
                    'source_commit': descriptor.SOURCE, 'patch_sha256': descriptor.WASMEDGE_PATCH,
                    'notice_sha256': check_runtime.WASMEDGE_NOTICE_SHA256,
                    'notice_source_commit': check_runtime.WASMEDGE_NOTICE_SOURCE,
                    'archive_bundled_notice': False, 'redistribution_qualified': False,
                    'resolved_symbols': list(check_runtime.WASMEDGE_SYMBOLS),
                    'guest_runtime_qualified': False}.items()),
                    'Installed WasmEdge 0.14.0 provenance differs')
            if arm == 'crun-python':
                require(receipt['python_provenance'] == {
                    'version': check_runtime.PYTHON_VERSION,
                    'embedded_commit': check_runtime.PYTHON_COMMIT,
                    'crun_sha256': descriptor.PYTHON_CRUN_SHA256, 'dirty_build': True,
                    'source_correspondence_qualified': False, 'license_closure_qualified': False,
                    'historical_equivalence': False, 'guest_runtime_qualified': False,
                    'engine_library_loaded': False}, 'Installed native crun provenance differs')
            hashes = ((('bin/'+spec['name'], spec['sha256']),) if shim else
                      (('bin/crun', crun['sha256']), ('lib/libyajl.so.2', descriptor.YAJL_SHA256),
                       ('bin/crun-python', hashlib.sha256(check_runtime.WRAPPER_BYTES.replace(
                           PREFIX.encode(), prefix.encode())).hexdigest()))
                      if arm == 'crun-python' else
                      (('bin/crun', crun['sha256']),
                       ('lib/'+crun['library'], crun['library_sha256']),
                       ('lib/libyajl.so.2', descriptor.YAJL_SHA256)))
            if arm == 'crun-wasmtime':
                hashes += (('lib/wasmtime.LICENSE', check_runtime.WASMTIME_NOTICE_SHA256),)
            if arm == 'crun-wasmer':
                hashes += (('lib/wasmer.LICENSE', check_runtime.WASMER_NOTICE_SHA256),)
            if arm == 'crun-wasmedge':
                hashes += (('lib/wasmedge.LICENSE', check_runtime.WASMEDGE_NOTICE_SHA256),)
            for relative, digest in hashes:
                output = query(worker, ['sudo', '-n', 'sha256sum', prefix+'/'+relative])
                require(len(output) == 1 and output[0].split() == [digest, prefix+'/'+relative],
                        'Installed Wasm hash differs')
            if shim:
                expected_artifact = {'sha256': spec['sha256'], 'bytes': spec['bytes'],
                                     'mode': 0o755}
                require(receipt['engine_observation'] == spec['engine']
                        and receipt['artifacts'] == {spec['name']: expected_artifact}
                        and receipt['installed'] == expected_artifact,
                        'Installed shim artifact/mode or selected engine observation differs')
                require(query(worker, ['sudo', '-n', 'test', '-x', spec['path']]) == [],
                        'Installed Wasm shim is not executable')
            else:
                closure = '\n'.join(query(worker, ['/usr/bin/env', '-i', 'PATH=/usr/bin:/bin',
                    'LANG=C', 'LC_ALL=C', 'LD_BIND_NOW=1', 'LD_LIBRARY_PATH='+prefix+'/lib',
                    '/usr/bin/ldd', '-r', prefix+'/bin/crun']))
                check_runtime.private_yajl(closure, Path(prefix)/'lib/libyajl.so.2')
            live = json.loads('\n'.join(query(worker, ['sudo', '-n', 'crictl', 'info'])))
            check_containerd_config(live, authority, pause_ref)
            check_loaded(live, arm=arm)
            write_private_receipt(context.evidence_root/'runtime.json', canonical_json(receipt),
                                  'Wasm native receipt')
        elif index == 1:
            expected = runtime_class(owner, arm=arm)
            actual = json.loads('\n'.join(query(controller, ['/usr/bin/kubectl',
                '--request-timeout=10s', 'get', 'runtimeclass', expected['metadata']['name'],
                '-o', 'json'])))
            require(actual['handler'] == expected['handler']
                    and actual['metadata']['name'] == expected['metadata']['name']
                    and actual['metadata']['annotations'] == expected['metadata']['annotations']
                    and actual['metadata'].get('uid') and not actual.get('overhead')
                    and not actual.get('scheduling'), 'Wasm RuntimeClass identity differs')
        else:
            raise ValueError('Wasm action index differs')

    return PreparedSoftware((inventory(worker, 'wasm_workers'),
                             inventory(controller, 'cloudcontroller')), after_action)


def check_loaded(live, *, arm='crun-wamr'):
    """Compare effective fields without treating normal containerd defaults as extra changes."""
    cri = live['config']['containerd']
    shim = (check_runtime.shim_spec(arm)
            if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge') else None)
    require(shim is not None or arm in ('crun-python', 'crun-wamr', 'crun-wasmtime',
                                        'crun-wasmer', 'crun-wasmedge'),
            'Unsupported Wasm runtime arm')
    route = cri['runtimes'][shim['handler'] if shim else arm]
    require(cri['defaultRuntimeName'] == 'runc' and cri['snapshotter'] == 'overlayfs'
            and route.get('snapshotter', '') in ('', 'overlayfs')
            and route.get('runtimePath', '') == (shim['path'] if shim else '')
            and all(route.get(key, '') == '' for key in (
                'runtimeEngine', 'runtimeRoot', 'baseRuntimeSpec'))
            and route.get('ContainerAnnotations', []) == [], 'Active Wasm handler differs')
    if shim:
        require(route['runtimeType'] == shim['runtime_type']
                and route.get('PodAnnotations', []) == []
                and route.get('options') in (None, {}), 'Active Wasm shim handler differs')
        return
    require(route['runtimeType'] == 'io.containerd.runc.v2'
            and route['PodAnnotations'] == ([] if arm == 'crun-python'
                                            else ['module.wasm.image/variant'])
            and route['options']['BinaryName'] == check_runtime.crun_spec(arm)['wrapper']
            and route['options']['SystemdCgroup'] is True, 'Active crun handler differs')


RUNTIME = SoftwareRuntime('wasm_runtime', preflight, base_recipe, prepare)
