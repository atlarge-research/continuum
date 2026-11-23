"""Install only the reviewed additive WAMR route on the exact assigned worker."""

import hashlib
import json
import os
from pathlib import Path
import stat
import tomllib

from infrastructure.orchestration_schema import guest_login_name
from infrastructure.qemu.qemu import BaseRecipe
from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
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
    for name, expected_size in (('crun', 3499664), ('libiwasm', 599896), ('libyajl', 51528)):
        path = Path(options[name]['path'])
        with path.open('rb') as stream:
            metadata = os.fstat(stream.fileno())
            require(stat.S_ISREG(metadata.st_mode) and metadata.st_size == expected_size,
                    'WAMR input is not a bounded regular file')
            raw = stream.read(expected_size+1)
            after = os.fstat(stream.fileno())
            require(all(getattr(after, key) == getattr(metadata, key) for key in (
                'st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')),
                'WAMR input changed during admission')
        require(len(raw) == expected_size
                and hashlib.sha256(raw).hexdigest() == options[name]['sha256'],
                'WAMR input bytes differ')
        result[name] = raw
    return result


def preflight(experiment, plan, selection, actions):
    """Bind the one addon to the complete maintained runc provider, in normal order."""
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
            'WAMR requires one fresh maintained Jammy runc provider before its addon')
    resources = experiment.infrastructure.resources
    expected = descriptor.actions(selection, resources)
    require(tuple(entry.action for entry in actions) == expected
            and all(entry.owner == owner and entry.owner_type == 'wasm_runtime'
                    for entry in actions), 'WAMR action ownership differs')
    phase, = (row for row in plan.phases if row.phase == 'software')
    require(not any(image.owner == 'software.module:'+selection.id for image in phase.images),
            'WAMR addon declares no substitute images')


def base_recipe(selection, _registry_authority):
    """Keep the provider base intact; fail artifact mismatch before base effects."""
    verify_artifacts(selection.config)
    return BaseRecipe((), {})


def runtime_class(owner):
    """One explicit name, created rather than updating or adopting an existing object."""
    return {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
            'metadata': {'name': 'crun-wamr', 'annotations': {'io.continuum.owner': owner,
                'io.continuum.source': descriptor.SOURCE, 'io.continuum.patch': descriptor.PATCH}},
            'handler': 'crun-wamr'}


def prepare(context):
    """Materialize bounded immutable inputs before any software playbook starts."""
    artifacts = verify_artifacts(context.selection.config)
    for key, name in (('crun', 'crun'), ('libiwasm', 'libiwasm.so'), ('libyajl', 'libyajl.so.2')):
        write_private_receipt(context.scratch/name, artifacts[key], 'WAMR prepared artifact')
    owner = 'software.module:'+context.selection.id
    controller, = (guest for resource, guest in context.targets
                   if resource.tags.get('role') == 'controller')
    worker, = (guest for resource, guest in context.targets
               if resource.tags.get('role') == 'worker')
    variables = {'wasm_runtime_source': str(context.scratch), 'wasm_runtime_owner': owner,
                 'wasm_runtime_class': json.dumps(runtime_class(owner))}

    def inventory(guest, group):
        return {'all': {'vars': variables, 'children': {group: {'hosts': {f'vm_{guest.vm_id}': {
            'ansible_host': guest.ip, 'ansible_user': guest_login_name(guest.name),
            'ansible_ssh_private_key_file': str(context.ssh_key)}}}}}}

    require(isinstance(context.forwards, RegistryForwards)
            and isinstance(context.forwards.registry, OwnedRegistry)
            and context.forwards.registry.listener_nonce is not None
            and context.forwards.registry.guest_authority == context.forwards.registry.loopback
            and all(guest in context.forwards.guests for _resource, guest in context.targets),
            'WAMR requires the existing exact owned registry forwards')
    pause, = (image for image in context.images if image.role == 'pause')
    staged, = (image for image in context.staged_images
               if isinstance(image, StagedImage) and image.local_name == pause.local_name)
    require((pause.owner, 'pause') in staged.bindings
            and pause.target_vm_ids == context.selection.assigned_vm_ids
            and staged.identity.manifest_digest == pause.source_manifest_digest
            and staged.identity.config_digest == pause.expected_config_digest
            and staged.identity.platform == pause.platform == 'linux/amd64',
            'WAMR provider pause image identity differs')
    authority = context.forwards.registry.loopback
    pause_ref = verified_image_ref(context.images, {staged.local_name: staged.immutable_ref},
                                   authority, pause.owner, 'pause')

    def query(guest, arguments):
        policy = accept_kubectl_trace_stderr if arguments[0] == '/usr/bin/kubectl' else None
        return retained_query(context, guest, arguments, stderr_policy=policy)

    def after_action(index):
        context.forwards.assert_live()
        if index == 0:
            receipt = json.loads('\n'.join(query(worker, ['sudo', '-n', 'cat',
                                                           PREFIX+'/receipt.json'])))
            require(check_runtime.render(receipt['before'].encode()).decode() == receipt['after'],
                    'WAMR guest config receipt differs')
            raw = '\n'.join(query(worker, ['sudo', '-n', 'cat', '/etc/containerd/config.toml']))
            require(tomllib.loads(raw) == tomllib.loads(receipt['after']),
                    'Installed WAMR config differs')
            for relative, digest in (('bin/crun', descriptor.CRUN_SHA256),
                                     ('lib/libiwasm.so', descriptor.LIBRARY_SHA256),
                                     ('lib/libyajl.so.2', descriptor.YAJL_SHA256)):
                output = query(worker, ['sudo', '-n', 'sha256sum', PREFIX+'/'+relative])
                require(len(output) == 1 and output[0].split() == [digest, PREFIX+'/'+relative],
                        'Installed WAMR hash differs')
            closure = '\n'.join(query(worker, ['/usr/bin/env', '-i', 'PATH=/usr/bin:/bin',
                'LANG=C', 'LC_ALL=C', 'LD_BIND_NOW=1', 'LD_LIBRARY_PATH='+PREFIX+'/lib',
                '/usr/bin/ldd', '-r', PREFIX+'/bin/crun']))
            check_runtime.private_yajl(closure, Path(PREFIX)/'lib/libyajl.so.2')
            live = json.loads('\n'.join(query(worker, ['sudo', '-n', 'crictl', 'info'])))
            check_containerd_config(live, authority, pause_ref)
            check_loaded(live)
            write_private_receipt(context.evidence_root/'runtime.json', canonical_json(receipt),
                                  'WAMR native receipt')
        elif index == 1:
            actual = json.loads('\n'.join(query(controller, ['/usr/bin/kubectl',
                '--request-timeout=10s', 'get', 'runtimeclass', 'crun-wamr', '-o', 'json'])))
            expected = runtime_class(owner)
            require(actual['handler'] == expected['handler']
                    and actual['metadata']['annotations'] == expected['metadata']['annotations']
                    and actual['metadata'].get('uid') and not actual.get('overhead')
                    and not actual.get('scheduling'), 'WAMR RuntimeClass identity differs')
        else:
            raise ValueError('WAMR action index differs')

    return PreparedSoftware((inventory(worker, 'wasm_workers'),
                             inventory(controller, 'cloudcontroller')), after_action)


def check_loaded(live):
    """Compare effective fields without treating normal containerd defaults as extra changes."""
    cri = live['config']['containerd']
    route = cri['runtimes']['crun-wamr']
    require(cri['defaultRuntimeName'] == 'runc' and cri['snapshotter'] == 'overlayfs'
            and route['runtimeType'] == 'io.containerd.runc.v2'
            and route.get('PodAnnotations', []) == []
            and route['ContainerAnnotations'] == ['module.wasm.image/variant']
            and route['options']['BinaryName'] == WRAPPER
            and route['options']['SystemdCgroup'] is True, 'Active WAMR handler differs')


RUNTIME = SoftwareRuntime('wasm_runtime', preflight, base_recipe, prepare)
