"""Owned runc/Kata software preparation, without workload qualification."""

from collections.abc import Mapping
import copy
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import tomllib

from infrastructure.orchestration_schema import guest_login_name
from input.configuration.image_requirements import verified_image_ref
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.software.kube_kata import artifact, descriptor, metrics
from modules.software.kubecontrol import runtime as kubecontrol
from modules.software.kubernetes.runtime_assets import (
    check_containerd_config, prepare_kubernetes_assets,
)
from modules.software.phase_execution import retained_query

POOL_HELPER = '/usr/local/libexec/continuum-kata-devmapper.py'
PLUGIN_QUERY = ('sudo', '-n', 'ctr', '--address', '/run/containerd/containerd.sock',
                'plugins', 'ls')
FIRECRACKER_SHA256 = 'ae6adef23e7cf5ee46b8710f09c17f6e9c7d3a6f8e92c36b6ff30f44d5d2e6c6'
JAILER_SHA256 = 'ff7bfa9621a3567f7f3425b12c4477d796657b9dba1568a745709faea97409cc'


def _plugin_stderr(stderr):
    """Only the pinned client's two exact registry warnings on the plugin query."""
    if not stderr.endswith(b'\n') or b'\r' in stderr or len(stderr.splitlines()) != 2:
        return False
    messages = {json.dumps('DEPRECATION: The `'+name+'` property of '
        '`[plugins."io.containerd.grpc.v1.cri".registry]` is deprecated since containerd '
        'v1.5 and will be removed in containerd v2.1. Use `config_path` instead.').encode()
        for name in ('configs', 'mirrors')}
    for line in stderr.splitlines():
        match = re.fullmatch(
            rb'time="([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
            rb'(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]))" '
            rb'level=warning msg=(.+)', line)
        if match is None or match[2] not in messages:
            return False
        try:
            datetime.fromisoformat(match[1].decode('ascii'))
        except ValueError:
            return False
        messages.remove(match[2])
    return not messages


def _require(value, message):
    if not value:
        raise ValueError(message)


def preflight(experiment, plan, selection, actions):
    """Validate the complete exact owner's actions and image obligations, without effects."""
    options = dict(selection.config)
    if options['runtime'] == 'kata-fc' and 'benchmark' in plan.targets:
        from modules.benchmarks.empty_kata.runtime import planned_scope  # pylint: disable=import-outside-toplevel
        _require(experiment.benchmark is not None,
                 'Kata Firecracker is admitted for software-only or exact empty_kata targets')
        planned_scope(experiment, plan)
    if 'clock_witness' in options:
        from modules.benchmarks.empty_kata.runtime import planned_scope  # pylint: disable=import-outside-toplevel
        planned_scope(experiment, plan)
    if isinstance(options.get("image_pins"), Mapping):
        options["image_pins"] = {name: dict(pin) if isinstance(pin, Mapping) else pin
                                 for name, pin in options["image_pins"].items()}
    descriptor.DESCRIPTOR.resolve_options(options, "kube_kata", "options")
    metrics_option = options.get('resource_metrics', {})
    pods = metrics.r12_capture_pods(metrics_option)
    if pods is not None:
        from modules.benchmarks.wasm_memory.runtime import planned_scope as r12_scope  # pylint: disable=import-outside-toplevel
        benchmark = experiment.benchmark
        cohort = {10: 'ten-Pod', 100: 'hundred-Pod', 400: '400-Pod'}[pods]
        _require('benchmark' in plan.targets and benchmark is not None
                 and benchmark.descriptor.name == 'wasm_memory'
                 and (benchmark.config['pods'], benchmark.config['pass']) == (pods, 'memory')
                 and metrics.r12_capture_supported(benchmark.config['arm'], pods),
                 f'capture requires the {cohort} R12 memory pilot')
        r12_scope(experiment, plan)
    if metrics_option.get('r04_selection_capture'):
        from modules.benchmarks.empty_kata.runtime import planned_scope as r04_scope  # pylint: disable=import-outside-toplevel
        benchmark = experiment.benchmark
        _require('benchmark' in plan.targets and benchmark is not None
                 and benchmark.descriptor.name == 'empty_kata'
                 and benchmark.config.get('applications_per_worker') == 100,
                 'R04 capture requires the fresh hundred-Pod empty_kata benchmark')
        r04_scope(experiment, plan)
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    roles = descriptor.DESCRIPTOR.placement_tags(resources, selection.config)
    _require(all(vm.tags.get("role") == roles[vm.vm_id]["role"] for vm in resources),
             "Kata placement differs from its exact controller/worker assignment")
    expected = descriptor.DESCRIPTOR.plan_actions(selection, resources)
    _require(tuple(entry.action for entry in actions) == expected,
             "Kata requires its complete exact owned action sequence")
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    owner = "software.module:" + selection.id
    actual = tuple(image for image in phase.images if image.owner == owner)
    images = descriptor.DESCRIPTOR.plan_images(selection, owner, resources, expected)
    _require(sorted(actual, key=lambda image: image.role)
             == sorted(images, key=lambda image: image.role),
             "Kata image obligations differ from the exact owned cohort")


def base_recipe(selection, registry_authority):
    """Admit the Kata archive before base effects; install it only in software."""
    if selection.config["runtime"] != "runc":
        artifact.verify_archive(selection.config["kata_artifact"])
    if 'clock_witness' in selection.config:
        artifact.verify_clock_witness(selection.config['clock_witness'])
    return kubecontrol.base_recipe(selection, registry_authority)


def _kubernetes_context(context):
    # The same owner, selection, targets and staged transport survive this finite projection.
    return replace(context, actions=context.actions[:2],
                   images=tuple(image for image in context.images
                                if image.role not in ("jaeger", "metrics-server")))


def _jaeger_reference(context, assets):
    owner = "software.module:" + context.selection.id
    workers = tuple(guest.vm_id for resource, guest in context.targets
                    if resource.tags.get("role") == "worker")
    declarations = tuple(image for image in context.images
                         if image.owner == owner and image.role == "jaeger")
    _require(len(declarations) == 1, "Kata requires exactly one owned Jaeger declaration")
    declaration = declarations[0]
    _require(declaration.source_ref == descriptor.JAEGER_SOURCE
             and declaration.expected_config_digest == descriptor.JAEGER_CONFIG
             and declaration.target_vm_ids == workers
             and declaration.local_name == "jaeger:1.47" and declaration.platform == "linux/amd64",
             "Jaeger declaration differs from the selected worker inputs")
    staged = tuple(image for image in context.staged_images
                   if image.local_name == declaration.local_name)
    _require(len(staged) == 1, "Missing or duplicated staged Jaeger input")
    image = staged[0]
    _require((owner, "jaeger") in image.bindings
             and image.identity.platform == "linux/amd64"
             and image.identity.manifest_digest == declaration.source_manifest_digest
             and image.identity.config_digest == descriptor.JAEGER_CONFIG,
             "Staged Jaeger identity differs")
    return verified_image_ref(context.images, {image.local_name: image.immutable_ref},
                              assets.authority, owner, "jaeger",
                              mapped_repository=context.forwards.registry.destination(declaration))


def _query(context, guest, arguments, *, timeout=30):
    policy = kubecontrol.accept_kubectl_trace_stderr if arguments[0] == "/usr/bin/kubectl" else None
    if tuple(arguments) == PLUGIN_QUERY and any(
            resource.tags.get('role') == 'worker' and binding == guest
            for resource, binding in context.targets):
        policy = _plugin_stderr
    return retained_query(context, guest, arguments, timeout=timeout, stderr_policy=policy)


def _pool_readback(context, guest):
    """Retain actual worker pool and service state, including physical allocation counters."""
    owner = 'software.module:'+context.selection.id
    output = _query(context, guest, ['sudo', '-n', '/usr/bin/python3', POOL_HELPER, 'inspect',
                                    '--owner', owner, '--guest-uuid', guest.uuid], timeout=60)
    observed = json.loads('\n'.join(output))
    pool = 'continuum-kata-'+guest.uuid.replace('-', '')
    root = '/var/lib/continuum-kata-devmapper/'+guest.uuid
    source = (Path(__file__).resolve().parents[3]
              /'roles/resource_manager/kata_containers/files/devmapper.py')
    _require(observed['status_result'] == 'verified' and observed['owner'] == owner
             and observed['guest_uuid'] == guest.uuid and observed['pool_name'] == pool
             and observed['root_path'] == root
             and observed['source_sha256'] == hashlib.sha256(source.read_bytes()).hexdigest(),
             'Devmapper helper, guest or pool identity differs')
    receipt = observed['receipt']
    _require(isinstance(receipt['uid'], int) and not isinstance(receipt['uid'], bool)
             and receipt['uid'] == 0 and receipt['schema_version'] == 1
             and receipt['pool_name'] == pool
             and receipt['owner'] == owner and receipt['guest_uuid'] == guest.uuid
             and set(receipt['files']) == {'data', 'meta'}, 'Devmapper root receipt differs')
    for name, size in (('data', 20*1024**3), ('meta', 10*1024**3)):
        _require(receipt['files'][name]['name'] == name
                 and receipt['files'][name]['bytes'] == size
                 and observed['loops'][name]['bytes'] == size
                 and observed['loops'][name]['backing'] == root+'/'+name
                 and observed['loops'][name]['backing_inode'] == receipt['files'][name]['inode']
                 and observed['loops'][name]['backing_device'] == (
                     f"{os.major(receipt['files'][name]['device'])}:"
                     f"{os.minor(receipt['files'][name]['device'])}")
                 and re.fullmatch(r'[0-9]+:[0-9]+', observed['loops'][name]['device'])
                 and all(isinstance(receipt['files'][name][key], int)
                         and not isinstance(receipt['files'][name][key], bool)
                         and receipt['files'][name][key] > 0 for key in ('device', 'inode')),
                 'Devmapper backing identity or logical shape differs')
    physical = observed['physical']
    values = [physical[key] for key in ('filesystem_available_before_bytes',
                                      'filesystem_available_bytes')]
    values.extend(physical['backing_allocated_bytes'][key] for key in ('data', 'meta'))
    _require(all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
                 for value in values), 'Devmapper physical allocation observation differs')
    service = dict(line.split('=', 1) for line in _query(context, guest,
        ['systemctl', 'show', 'continuum-kata-devmapper.service', '--property=ActiveState',
         '--property=Result', '--property=ExecMainStatus']))
    _require(service == {'ActiveState': 'active', 'Result': 'success', 'ExecMainStatus': '0'},
             'Owned devmapper restore service is not active/successful')
    ordering = dict(line.split('=', 1) for line in _query(context, guest,
        ['systemctl', 'show', 'containerd.service', '--property=Requires', '--property=After']))
    _require(all('continuum-kata-devmapper.service' in ordering[key].split()
                 for key in ('Requires', 'After')), 'Containerd restore ordering differs')
    plugins = _query(context, guest, list(PLUGIN_QUERY))
    selected = [line.split() for line in plugins
                if line.split()[:2] == ['io.containerd.snapshotter.v1', 'devmapper']]
    _require(selected == [['io.containerd.snapshotter.v1', 'devmapper', 'linux/amd64', 'ok']],
             'Devmapper snapshotter plugin is not loaded')


def _docker_package_readback(context):
    """Retain exact worker package provenance before the delegated CRI configuration check."""
    expected = sorted(('docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
                       'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy', 'containerd.io=1.7.27-1'))
    for resource, guest in context.targets:
        if resource.tags.get('role') == 'worker':
            observed = _query(context, guest, ['/usr/bin/dpkg-query', '--show',
                '--showformat=${Package}=${Version}\\n', 'containerd.io', 'docker-ce',
                'docker-ce-cli'])
            _require(sorted(observed) == expected,
                     'Installed canonical Docker/containerd package versions differ')


def _witness_nonce(context):
    root = context.evidence_root
    nonce = root.parents[1].name
    _require(root.parent.name == 'software' and re.fullmatch(r'module-[0-9]+', root.name)
             and re.fullmatch(r'[0-9a-f]{32}', nonce), 'Invalid Kata witness invocation directory')
    return nonce


def _shim_wrapper(hypervisor, nonce=None):
    config = ("KATA_CONF_FILE=/opt/kata/share/defaults/kata-containers/"
              f"configuration-{hypervisor}.toml")
    if nonce is not None and hypervisor == "qemu":
        return (f"#!/bin/bash\nCONTINUUM_R04_CLOCK_WITNESS={nonce} \\\n"
                f'{config} \\\n  exec {artifact.WITNESS_EXECUTABLE} "$@"\n')
    return f'#!/bin/bash\n{config} /opt/kata/bin/containerd-shim-kata-v2 "$@"\n'


def _postcheck(context, inventory, reference, assets):
    controller, = (guest for resource, guest in context.targets
                   if resource.tags.get("role") == "controller")
    document = json.loads("\n".join(_query(context, controller, [
        "/usr/bin/kubectl", "--request-timeout=10s", "get", "runtimeclass",
        "kata-qemu", "kata-fc", "runc", "-o", "json",
    ])))
    _require({row["metadata"]["name"]: row["handler"] for row in document["items"]}
             == {name: name for name in ("kata-qemu", "kata-fc", "runc")}
             and len(document["items"]) == 3, "Kata RuntimeClass handlers differ")
    workers = inventory["all"]["children"]["clouds"]["children"]
    nonce = _witness_nonce(context) if 'clock_witness' in context.selection.config else None
    for resource, guest in context.targets:
        if resource.tags.get("role") != "worker":
            continue
        variables = workers[f"kata_worker_{guest.vm_id}"]["vars"]
        _query(context, guest, ["sudo", "-n", "/bin/sh", "-c",
            "test -c /dev/kvm && test -r /dev/kvm && test -w /dev/kvm && "
            "test -x /opt/kata/bin/containerd-shim-kata-v2 && "
            "test -x /usr/local/bin/containerd-shim-kata-qemu-v2 && "
            "test -x /usr/local/bin/containerd-shim-kata-fc-v2"])
        version = _query(context, guest, ["/opt/kata/bin/kata-runtime", "--version"])
        _require(any(re.fullmatch(r"kata-runtime\s*:\s*3\.1\.3\s*", line) for line in version),
                 "Installed Kata runtime version differs")
        for hypervisor in ("qemu", "fc"):
            wrapper = _query(context, guest, ["cat", "/usr/local/bin/containerd-shim-kata-"
                                              + hypervisor + "-v2"])
            _require("\n".join(wrapper) + "\n" == _shim_wrapper(hypervisor, nonce),
                     "Installed Kata shim wrapper differs")
            config = tomllib.loads("\n".join(_query(context, guest, ["sudo", "-n", "cat",
                f"/opt/kata/share/defaults/kata-containers/configuration-{hypervisor}.toml"])))
            _require(config["runtime"]["enable_tracing"] is True, "Kata tracing is disabled")
            if (hypervisor == 'qemu' and context.selection.config['runtime'] == 'kata-qemu'
                    and context.selection.config['runtime_filesystem'] == 'devmapper'):
                _require(config['runtime'].get('sandbox_cgroup_only') is True,
                         'QEMU devmapper requires one systemd sandbox cgroup')
            if context.selection.config['runtime'] == 'kata-fc' and hypervisor == 'fc':
                firecracker = config['hypervisor']['firecracker']
                _require(all(firecracker.get(key) == value for key, value in {
                    'path': '/opt/kata/bin/firecracker', 'jailer_path': '/opt/kata/bin/jailer',
                    'kernel': '/opt/kata/share/kata-containers/vmlinux.container',
                    'image': '/opt/kata/share/kata-containers/kata-containers.img',
                    'rootfs_type': 'ext4', 'block_device_driver': 'virtio-mmio'}.items()),
                    'Installed Firecracker configuration differs')
                _query(context, guest, ['sudo', '-n', '/bin/sh', '-c',
                    'test -x /opt/kata/bin/firecracker && test -x /opt/kata/bin/jailer'])
                hashes = _query(context, guest, ['sudo', '-n', 'sha256sum',
                    '/opt/kata/bin/firecracker', '/opt/kata/bin/jailer'])
                _require(hashes == [FIRECRACKER_SHA256+'  /opt/kata/bin/firecracker',
                                    JAILER_SHA256+'  /opt/kata/bin/jailer'],
                         'Installed Firecracker or jailer hash differs')
        if nonce is not None:
            hashes = _query(context, guest, ['sudo', '-n', 'sha256sum',
                                             artifact.WITNESS_EXECUTABLE])
            _require(hashes == [artifact.WITNESS_SHA256+'  '+artifact.WITNESS_EXECUTABLE],
                     'Installed private Kata clock witness differs')
        config = tomllib.loads("\n".join(_query(context, guest, [
            "sudo", "-n", "cat", "/etc/containerd/config.toml"])))
        cri = config["plugins"]["io.containerd.grpc.v1.cri"]["containerd"]
        _require(cri["snapshotter"] == "overlayfs" and cri["default_runtime_name"] == "runc"
                 and all(cri["runtimes"]["kata-" + name]["runtime_type"]
                         == f"io.containerd.kata-{name}.v2" for name in ("qemu", "fc")),
                 "Kata containerd runtime or snapshotter differs")
        filesystem = context.selection.config['runtime_filesystem']
        selected = context.selection.config['runtime']
        _require(all(cri['runtimes'].get(name, {}).get('snapshotter', 'overlayfs')
                     == (filesystem if name == selected else 'overlayfs')
                     for name in ('kata-qemu', 'kata-fc', 'runc')),
                 'Selected Kata or ordinary handler snapshotter differs')
        live = json.loads("\n".join(_query(context, guest, ["sudo", "-n", "crictl", "info"])))
        check_containerd_config(live, assets.authority, assets.image("pause").immutable_ref)
        active = live["config"]["containerd"]
        _require(active["snapshotter"] == "overlayfs" and active["defaultRuntimeName"] == "runc"
                 and all(active["runtimes"]["kata-" + name]["runtimeType"]
                         == f"io.containerd.kata-{name}.v2" for name in ("qemu", "fc")),
                 "Active Kata CRI handler or snapshotter differs")
        _require(all(active['runtimes'].get(name, {}).get('snapshotter', '')
                     in (('devmapper',) if name == selected and filesystem == 'devmapper'
                         else ('', 'overlayfs'))
                     for name in ('kata-qemu', 'kata-fc', 'runc')),
                 'Active selected Kata or ordinary handler snapshotter differs')
        if filesystem == 'devmapper':
            expected_root = '/var/lib/continuum-kata-devmapper/'+guest.uuid
            plugin = config['plugins']['io.containerd.snapshotter.v1.devmapper']
            _require(plugin == {'async_remove': False, 'base_image_size': '10GB',
                'pool_name': 'continuum-kata-'+guest.uuid.replace('-', ''),
                'root_path': expected_root, 'discard_blocks': True},
                'Selected devmapper plugin configuration differs')
            _pool_readback(context, guest)
        name = variables["rm_kata_containers_jaeger_container_name"]
        containers = json.loads("\n".join(_query(context, guest,
                                               ["sudo", "-n", "docker", "inspect", name])))
        _require(len(containers) == 1, "Expected one owned Jaeger container")
        container = containers[0]
        _require(container["State"]["Running"] is True
                 and container["Image"] == descriptor.JAEGER_CONFIG
                 and container["Config"]["Image"] == reference
                 and container["Config"]["Labels"].get("io.continuum.owner")
                 == "software.module:" + context.selection.id
                 and container["Config"]["Labels"].get("io.continuum.guest_uuid") == guest.uuid,
                 "Jaeger running container ownership/image differs")
        images = json.loads("\n".join(_query(context, guest,
            ["sudo", "-n", "docker", "image", "inspect", reference])))
        _require(len(images) == 1 and images[0]["Id"] == descriptor.JAEGER_CONFIG
                 and reference in images[0]["RepoDigests"], "Jaeger image readback differs")
        services = json.loads("\n".join(_query(context, guest, [
            "curl", "--fail", "--silent", "--show-error", "--max-time", "10",
            "http://127.0.0.1:16686/api/services"])))
        _require(isinstance(services.get("data"), list), "Jaeger query API is not ready")


def prepare(context):
    """Prepare exact Kubernetes actions and the explicit owned Kata software action."""
    archive = None
    if context.selection.config["runtime"] != "runc":
        archive = artifact.verify_archive(context.selection.config["kata_artifact"])
    option = context.selection.config.get('resource_metrics')
    capture_targets = {'capture_node': None}
    if option and metrics.capture_path(option):
        worker, = (guest for resource, guest in context.targets
                   if resource.tags.get('role') == 'worker')
        capture_targets['capture_node'] = worker.name.replace('_', '')
        if option.get('r04_selection_capture'):
            controller, = (guest for resource, guest in context.targets
                           if resource.tags.get('role') == 'controller')
            capture_targets.update(capture_node=controller.name.replace('_', ''),
                                   capture_second_node=worker.name.replace('_', ''))
    resource_metrics = metrics.bind(context, **capture_targets) if option is not None else None
    kubernetes_context = _kubernetes_context(context)
    assets = prepare_kubernetes_assets(
        context.selection, context.targets, kubernetes_context.images, context.staged_images,
        context.forwards, context.flannel_source,
    )
    reference = _jaeger_reference(context, assets) if archive is not None else None
    prepared = kubecontrol.prepare(kubernetes_context)
    if archive is None and resource_metrics is None:
        return prepared
    inventories = list(prepared.inventories)
    inventory = copy.deepcopy(prepared.inventories[-1])
    if archive is not None:
        _kata_inventory(context, archive, reference, assets, inventory)
        inventories.append(inventory)
    metrics_index = len(inventories)
    if resource_metrics is not None:
        controller_group = copy.deepcopy(inventory['all']['children']['cloudcontroller'])
        inventories.append({'all': {'children': {'cloudcontroller': controller_group},
                                    'vars': {'rm_kata_metrics_manifest': resource_metrics[1]}}})

    def after_action(index):
        if index in (0, 1):
            prepared.after_action(index)
        elif resource_metrics is not None and index == metrics_index:
            context.forwards.assert_live()
            controller, = (guest for resource, guest in context.targets
                           if resource.tags.get('role') == 'controller')
            metrics.verify(lambda guest, arguments, timeout: _query(
                context, guest, arguments, timeout=timeout), controller,
                tuple(guest for _resource, guest in context.targets), resource_metrics[0],
                option, **capture_targets)
        elif archive is not None and index == 2:
            context.forwards.assert_live()
            _docker_package_readback(context)
            prepared.after_action(1)  # Readiness/images are rechecked after containerd restart.
            _postcheck(context, inventory, reference, assets)
        else:
            raise ValueError("Kata action index is outside the owned sequence")

    return PreparedSoftware(tuple(inventories), after_action)


def _kata_inventory(context, archive, reference, assets, inventory):
    """Add worker-local Kata values without widening the admitted SSH host fields."""
    inventory["all"]["vars"].update({
        "rm_kata_containers_canonical": True,
        "rm_kata_containers_archive": str(archive),
        "rm_kata_containers_archive_sha256": artifact.RELEASE_SHA256,
        "rm_kata_containers_jaeger_image_ref": reference,
        "rm_kata_containers_registry_ip": assets.authority,
        "rm_kata_containers_use_overlayfs":
            context.selection.config['runtime_filesystem'] == 'overlayfs',
        "rm_kata_containers_runtime_filesystem": context.selection.config['runtime_filesystem'],
        "rm_kata_containers_runtime": context.selection.config['runtime'],
        "rm_kata_containers_owner": "software.module:" + context.selection.id,
    })
    if 'clock_witness' in context.selection.config:
        path = artifact.verify_clock_witness(context.selection.config['clock_witness'])
        inventory["all"]["vars"].update(
            rm_kata_containers_clock_witness=str(path),
            rm_kata_containers_clock_witness_nonce=_witness_nonce(context))
    workers = inventory["all"]["children"]["clouds"]
    hosts = workers.pop("hosts")
    workers["children"] = {}
    for resource, guest in context.targets:
        if resource.tags.get("role") == "worker":
            alias = f"vm_{guest.vm_id}"
            workers["children"][f"kata_worker_{guest.vm_id}"] = {
                "hosts": {alias: hosts[alias]},
                "vars": {
                    "rm_kata_containers_username": guest_login_name(guest.name),
                    "rm_kata_containers_guest_uuid": guest.uuid,
                    "rm_kata_containers_jaeger_container_name": "continuum-kata-" + guest.uuid,
                },
            }

RUNTIME = SoftwareRuntime("kube_kata", preflight, base_recipe, prepare)
