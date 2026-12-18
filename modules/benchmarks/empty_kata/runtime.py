"""Finite Kata runtime proofs through the normal benchmark dispatcher."""

# Existing benchmark primitives deliberately share exact guest/image/UID contracts.
# pylint: disable=protected-access

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
import base64
import hashlib
import ipaddress
import json
import logging
from pathlib import Path
import re
import shlex
import tarfile
import time
import tomllib
from urllib.parse import urlencode

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration.runtime_receipt import canonical_json, decode_json
from input.configuration.image_requirements import verified_image_ref
from input.configuration.descriptor_discovery import ModuleKind
from modules.benchmarks import execution
from modules.benchmarks.empty import trace as raw_trace
from modules.benchmarks.empty_kata import clock_witness
from modules.benchmarks.empty_kata import trace
from modules.benchmarks.empty_kata import timing_inputs
from modules.benchmarks.empty_kata import resource_producer
from modules.benchmarks.empty_kata.descriptor import OPTIONS, _resolve_options
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.wasm_memory import metrics_producer
from modules.runtime_dispatch import BenchmarkRuntime
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.infrastructure.qemu.runtime import Deployment
from modules.software.kube_kata.artifact import WITNESS_EXECUTABLE, WITNESS_SHA256, verify_archive
from modules.software.kube_kata.descriptor import JAEGER_CONFIG
from modules.software.kube_kata import metrics as kata_metrics
from modules.software.kube_kata.runtime import FIRECRACKER_SHA256, POOL_HELPER
from modules.software.kubecontrol.runtime import (
    accept_kubectl_apply_stderr, accept_kubectl_trace_stderr,
)
from modules.software.kubecontrol.node_artifact import NodeArtifact
from modules.software.kubernetes.runtime_assets import check_cri_image
from resource_manager.owned_plan import ModuleInvocation

CONFIG = '/opt/kata/share/defaults/kata-containers/configuration-qemu.toml'
QEMU = '/opt/kata/bin/qemu-system-x86_64'
SHIM = '/opt/kata/bin/containerd-shim-kata-v2'
CONTAINERD = '/run/containerd/containerd.sock'
FIRECRACKER = '/opt/kata/bin/firecracker'
FC_EXECUTABLE = '/firecracker'
FC_CONFIG = '/opt/kata/share/defaults/kata-containers/configuration-fc.toml'
MOUNT_TARGET = '/run/continuum-empty-kata-mount'
ROLES = ('protocol.json', 'warmup.completed.json', 'measured.completed.json',
         'runtime-proof.json', 'trace-proof.json', 'commands.jsonl')
HUNDRED_ROLES = ROLES+('worker-capacity.json', 'measured.snapshots.json', 'measured.cleanup.json',
                      'timing-inputs.json')
WITNESS_ROLE = 'clock-witness.json'
SUCCESSOR_NODE_SHA256 = '1a93540528d0b68c41294f997d09c75ad682d383693d0470254571de7781b2b7'
SUCCESSOR_MANIFEST_SHA256 = '3ced1e3c3b523bf227cff953c1ba58dd65b25755057c554e16c7c23bcdc618d3'


def result_roles(options):
    """Keep the private witness mandatory only on its exact development route."""
    roles = HUNDRED_ROLES if options.get('applications_per_worker') == 100 else ROLES
    return roles+(WITNESS_ROLE,) if options.get('clock_witness_sha256') is not None else roles


def _clock_witness_scope(config, applications, provider, targets):
    """Admit the local shim with stock one-Pod or exact successor hundred-Pod inputs."""
    trace.require(targets == ('infrastructure', 'software', 'benchmark')
                  and not provider.get('external_physical_machines'),
                  'Private Kata clock witness requires all phases on one local owner')
    metrics = config.get('resource_metrics')
    if applications == 1:
        trace.require(metrics in (None, {'kubelet_insecure_tls': True}),
                      'Private Kata one-Pod clock witness requires stock or absent Metrics')
        return
    node = config.get('node_artifact', {})
    pin = config['image_pins'].get('metrics-server', {})
    trace.require(metrics == {'kubelet_insecure_tls': True, 'r04_selection_capture': True}
                  and node.get('sha256') == SUCCESSOR_NODE_SHA256
                  and node.get('manifest_sha256') == SUCCESSOR_MANIFEST_SHA256
                  and pin.get('source_ref', '').rpartition('@')[2]
                  == kata_metrics.R04_TRANSPORT_LEAF
                  and pin.get('config_digest') == kata_metrics.R04_TRANSPORT_CONFIG,
                  'Private Kata hundred-Pod clock witness requires the exact successor inputs')


def _ctr_registry_warnings(arguments, stderr, *, snapshotter='overlayfs'):
    """Admit only the pinned registry warning pair on this collector's ctr readbacks."""
    prefix = ('sudo', '-n', 'ctr', '--address', CONTAINERD, '-n', 'k8s.io')
    if arguments[:7] != prefix:
        return False
    tail = arguments[7:]
    command = (len(tail) == 3 and tail[:2] == ('containers', 'info')
               and trace.CID.fullmatch(tail[2]) is not None
               or len(tail) == 5 and tail[:4] == ('snapshots', '--snapshotter', snapshotter, 'info')
               and isinstance(tail[4], str) and bool(tail[4])
               or snapshotter == 'devmapper' and len(tail) == 6
               and tail[:5] == ('snapshots', '--snapshotter', 'devmapper', 'mounts', MOUNT_TARGET)
               and isinstance(tail[5], str) and bool(tail[5])
               or tail == ('tasks', 'list'))
    if not command or not stderr.endswith(b'\n') or b'\r' in stderr:
        return False
    lines = stderr.splitlines()
    if len(lines) != 2:
        return False
    # containerd v1.7.27 commands.NewClient reports these daemon deprecations.
    messages = {json.dumps(
        'DEPRECATION: The `'+key+'` property of '
        '`[plugins."io.containerd.grpc.v1.cri".registry]` is deprecated since containerd '
        'v1.5 and will be removed in containerd v2.1. Use `config_path` instead.'
    ).encode() for key in ('configs', 'mirrors')}
    for line in lines:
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


def planned_scope(experiment, plan):
    """Reject unsupported counts/topologies before native effects."""
    selection = experiment.benchmark
    trace.require(selection is not None and selection.descriptor.name == 'empty_kata',
                  'Expected one-pod empty_kata benchmark')
    _resolve_options(selection.config, 'empty_kata', 'config')
    provider = experiment.provider.config
    trace.require(experiment.provider.descriptor.name == 'qemu'
                  and provider.get('cpu_pin') is True and provider.get('delete_on_exit') is True
                  and provider.get('guest_release') == '22.04'
                  and not provider.get('netperf', False)
                  and not experiment.infrastructure.network.emulation
                  and experiment.run.required_prior_phase is None
                  and not experiment.run.prepare_for_resume, 'Expected fresh pinned Jammy QEMU')
    resources = experiment.infrastructure.resources
    trace.require(len(resources) == 2 and all(vm.tier == 'cloud' and vm.spec.cores == 8
                  and vm.spec.memory_gb == 64 and vm.spec.cpu_quota == 1 for vm in resources),
                  'One-pod proof requires two 8-core/64-GiB cloud guests')
    controller, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'controller')
    worker, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'worker')
    software, = experiment.software
    route = (software.config['runtime'], software.config['runtime_filesystem'])
    supported = {('kata-qemu', 'overlayfs')}
    if selection.config['applications_per_worker'] == 1:
        supported.update({('kata-qemu', 'devmapper'), ('kata-fc', 'devmapper')})
    trace.require(software.descriptor.name == 'kube_kata'
                  and route in supported
                  and set(software.assigned_vm_ids) == set(selection.assigned_vm_ids)
                  == {controller, worker}, 'Expected supported exact Kata runtime assignments')
    if 'clock_witness' in software.config:
        trace.require(route == ('kata-qemu', 'overlayfs'),
                      'Private Kata clock witness requires Kata-QEMU overlayfs')
        _clock_witness_scope(software.config, selection.config['applications_per_worker'],
                             provider, experiment.run.targets)
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    action, = phase.actions
    trace.require(action.owner.kind == ModuleKind.BENCHMARK and action.owner.id == selection.id
                  and action.owner_type == 'empty_kata'
                  and isinstance(action.action, ModuleInvocation)
                  and action.action.participant_capability is None
                  and set(action.action.vm_ids) == {controller, worker},
                  'Unexpected one-pod invocation')
    image, = phase.images
    pin = selection.config['image_pins']['worker']
    trace.require(image.owner == 'benchmark.stage:'+selection.id
                  and image.role == 'worker' and image.target_vm_ids == (worker,)
                  and image.platform == 'linux/amd64' and image.source_ref == pin['source_ref']
                  and image.expected_config_digest == pin['config_digest'],
                  'Unexpected one-pod image target')
    return 'benchmark.stage:'+selection.id, controller, worker, software, {'worker': image}


def preflight(prepared):
    """Pure admission through the existing dispatch boundary."""
    planned_scope(prepared.experiment, prepared.plan)


def job(name, labels, worker, reference, *, warmup=False, applications=1, runtime='kata-qemu'):
    """Separate warmup from the exact parallel measured Pod count."""
    trace.require(isinstance(applications, int) and not isinstance(applications, bool)
                  and applications in (1, 100),
                  'Unsupported Kata application count')
    trace.require(runtime in ('kata-qemu', 'kata-fc')
                  and (applications == 1 or runtime == 'kata-qemu'),
                  'Unsupported Kata application runtime')
    count = 1 if warmup else applications
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
            'metadata': {'name': name, 'namespace': 'default', 'labels': labels},
            'spec': {'completions': count, 'parallelism': count, 'backoffLimit': 0,
                     'activeDeadlineSeconds': OPTIONS['worker_ready_timeout_seconds'],
                     'template': {'metadata': {'labels': labels}, 'spec': {
                         'runtimeClassName': runtime, 'restartPolicy': 'Never',
                         'affinity': {'nodeAffinity': {
                             'requiredDuringSchedulingIgnoredDuringExecution': {
                                 'nodeSelectorTerms': [{'matchFields': [{
                                     'key': 'metadata.name', 'operator': 'In',
                                     'values': [worker]}]}]}}},
                         'containers': [{'name': 'empty', 'image': reference,
                             'imagePullPolicy': 'Never', 'resources': {'requests': {
                                 'cpu': '4' if warmup else '50m', 'memory': '500Mi'}},
                             'env': [{'name': 'SLEEP_TIME',
                                      'value': '10' if warmup else '180'}]}]}}}}


def service_account_projection(spec):
    """Accept only the default service-account admission projection, without changing policy."""
    volumes = spec.get('volumes', [])
    mounts = spec['containers'][0].get('volumeMounts', [])
    if not volumes and not mounts:
        return True
    if len(volumes) != 1 or len(mounts) != 1:
        return False
    name = volumes[0].get('name', '')
    expected = {'name': name, 'projected': {'defaultMode': 420, 'sources': [
        {'serviceAccountToken': {'expirationSeconds': 3607, 'path': 'token'}},
        {'configMap': {'name': 'kube-root-ca.crt',
                       'items': [{'key': 'ca.crt', 'path': 'ca.crt'}]}},
        {'downwardAPI': {'items': [{'path': 'namespace', 'fieldRef': {
            'apiVersion': 'v1', 'fieldPath': 'metadata.namespace'}}]}}]}}
    return (re.fullmatch(r'kube-api-access-[a-z0-9]{5}', name) is not None
            and spec.get('serviceAccountName', 'default') == 'default'
            and volumes[0] == expected and mounts[0] == {
                'name': name, 'readOnly': True,
                'mountPath': '/var/run/secrets/kubernetes.io/serviceaccount'})


def cri_identity(record, sandbox, pod, cid, reference, config_digest):
    """Current UID and attempt-zero joins do not assume a host-visible application PID."""
    # pylint: disable=too-many-positional-arguments
    status, info = record['status'], record['info']
    sid = info['sandboxID']
    metadata = pod['metadata']
    trace.require(trace.CID.fullmatch(cid) and trace.CID.fullmatch(sid)
                  and status['id'] == cid and status['metadata'] == {'name': 'empty', 'attempt': 0}
                  and status['labels'].get('io.kubernetes.pod.uid') == metadata['uid']
                  and status['logPath'] == '/var/log/pods/default_'+metadata['name']+'_'+
                  metadata['uid']+'/empty/0.log'
                  and status['imageRef'] in (reference, config_digest),
                  'Current CRI application identity differs')
    state = sandbox['status']
    trace.require(state['id'] == sid and state['metadata']['uid'] == metadata['uid']
                  and state['metadata']['name'] == metadata['name']
                  and state['metadata']['namespace'] == 'default'
                  and state['metadata']['attempt'] == 0, 'Current CRI sandbox identity differs')
    return {'pod_uid': metadata['uid'], 'container_id': cid, 'sandbox_id': sid,
            'container_attempt': 0, 'sandbox_attempt': 0}


def process_identity(native, pid, sid, boot, hashes, *, runtime='kata-qemu', shim_path=SHIM):
    """Accept only the source-supported direct VMM-parent-shim relationship observed now."""
    # Bool is not a valid native start tick.
    # pylint: disable=unidiomatic-typecheck
    vmm, shim = native['vmm'], native['shim']
    trace.require(native['boot_id'] == boot and vmm['pid'] == pid
                  and vmm['ppid'] == shim['pid'] and native['kvm_fds'],
                  'VMM/parent/KVM/boot identity differs')
    executable = FC_EXECUTABLE if runtime == 'kata-fc' else QEMU
    configuration = FC_CONFIG if runtime == 'kata-fc' else CONFIG
    for record, path in ((vmm, executable), (shim, shim_path)):
        trace.require(record['executable'] == path
                      and record['executable_sha256'] == hashes[path]
                      and type(record['start_ticks']) is int and record['start_ticks'] > 0,
                      'Pinned host executable/start identity differs')
    args = shim['argv']
    for flag, value in (('-namespace', 'k8s.io'), ('-id', sid),
                        ('-address', CONTAINERD)):
        trace.require(args.count(flag) == 1 and args.index(flag)+1 < len(args)
                      and args[args.index(flag)+1] == value, 'Current shim argv differs')
    trace.require(native['shim_configuration'] == configuration,
                  'Current shim configuration differs')
    if runtime == 'kata-fc':
        args = vmm['argv']
        trace.require(args.count('--id') == 1 and args.index('--id')+1 < len(args)
                      and args[args.index('--id')+1] == sid[:32],
                      'Current Firecracker sandbox ID differs')
    return native


def devmapper_mount(raw, pool):
    """Parse one ctr printMounts record; the printed mount is never executed."""
    text = raw.decode('ascii')
    trace.require(text.endswith('\n') and len(text.splitlines()) == 1 and len(raw) <= 4096,
                  'Devmapper mount record differs')
    fields = shlex.split(text)
    trace.require(len(fields) in (6, 7) and fields[:3] == ['mount', '-t', 'ext4']
                  and fields[4:6] == [MOUNT_TARGET, '-o']
                  and (len(fields) == 6 or re.fullmatch(r'[a-zA-Z0-9_=,.-]+', fields[6])),
                  'Devmapper mount shape differs')
    match = re.fullmatch(re.escape('/dev/mapper/'+pool)+r'-snap-([1-9][0-9]*)', fields[3])
    trace.require(match is not None, 'Devmapper mount source differs')
    return pool+'-snap-'+match[1], match[1]


def qemu_configuration(raw):
    """Check the observed QEMU configuration before comparing its digest across reads."""
    trace.require(len(raw) <= 65536, 'Kata configuration exceeds its bound')
    config = tomllib.loads(raw.decode())
    trace.require(config['hypervisor']['qemu']['path'] == QEMU
                  and config['runtime']['enable_tracing'] is True, 'QEMU config differs')
    return hashlib.sha256(raw).hexdigest()


def _binding_output(record, expected):
    trace.require(record['argv'] == expected and isinstance(record['returncode'], int)
                  and not isinstance(record['returncode'], bool)
                  and record['returncode'] == 0 and not record.get('cleanup_errors'),
                  'Native batch command identity or completion differs')
    error = base64.b64decode(record['stderr'], validate=True)
    trace.require(not error or _ctr_registry_warnings(('sudo', '-n', *expected), error),
                  'Unexpected Kata native batch stderr')
    return decode_json(base64.b64decode(record['stdout'], validate=True))


def _qemu_binding(row, reference):
    commands, cid, sid = row['commands'], row['cid'], row['sid']
    trace.require(len(commands) == 6 and trace.CID.fullmatch(sid),
                  'Native Kata command count or sandbox differs')
    record = _binding_output(commands[0], ['crictl', 'inspect', '-o', 'json', cid])
    sandbox = _binding_output(commands[1], ['crictl', 'inspectp', '-o', 'json', sid])
    trace.require(record['info']['sandboxID'] == sid, 'Native sandbox differs from inspect')
    prefix = ['ctr', '--address', CONTAINERD, '-n', 'k8s.io']
    containers = {}
    for index, identifier in ((2, sid), (4, cid)):
        info = _binding_output(commands[index], prefix+['containers', 'info', identifier])
        trace.require(info['ID'] == identifier
                      and info['Runtime']['Name'] == 'io.containerd.kata-qemu.v2'
                      and info['Snapshotter'] == 'overlayfs'
                      and isinstance(info['SnapshotKey'], str) and info['SnapshotKey'],
                      'Container runtime/snapshot binding differs')
        if identifier == cid:
            trace.require(info['Image'] == reference, 'Current image differs')
        snapshot = _binding_output(commands[index+1], prefix+[
            'snapshots', '--snapshotter', 'overlayfs', 'info', info['SnapshotKey']])
        containers[identifier] = {'container': info, 'snapshot': snapshot}
    return record, sandbox, containers


def qemu_bindings(command, worker, cids, boot, reference):
    """Read the exact CRI, container and snapshot commands for one worker in order."""
    trace.require(1 <= len(cids) <= 16 and len(set(cids)) == len(cids)
                  and all(trace.CID.fullmatch(cid) for cid in cids), 'Kata batch IDs differ')
    document = decode_json(command(worker,
        ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.BINDINGS),
        payload=canonical_json({'cids': cids}), timeout=45))
    trace.require(document.get('boot_id') == boot, 'Native Kata worker boot changed')
    trace.require('error_type' not in document, 'Native Kata identity batch failed')
    rows = document['containers']
    trace.require([row['cid'] for row in rows] == cids, 'Native container batch differs')
    trace.require(len(set(cids+[row['sid'] for row in rows])) == 2*len(cids),
                  'Kata batch reused a sandbox or container')
    digest = qemu_configuration(base64.b64decode(document['configuration'], validate=True))
    return digest, [_qemu_binding(row, reference) for row in rows]


@dataclass
class _Run:
    directory: Path
    deployment: Deployment
    controller: GuestBinding
    worker: GuestBinding
    reference: str
    config_digest: str
    hashes: dict
    jaeger_reference: str
    software_owner: str
    artifacts: dict = field(default_factory=dict)
    current: dict | None = None
    proof: dict | None = None
    boot: str | None = None
    serial: int = 0
    collector_id: str | None = None
    node_identities: dict = field(default_factory=dict)
    proofs: dict = field(default_factory=dict)
    applications: int = 1
    completed_ids: set = field(default_factory=set)
    peak_running: int = 0
    trace_count: int = 0
    phase_deadline: float | None = None
    runtime: str = 'kata-qemu'
    snapshotter: str = 'overlayfs'
    shim_path: str = SHIM
    node_artifact: NodeArtifact | None = None
    causal_capture: object | None = None

    def save(self, name, raw, *, artifact_role=None):
        """Retain every receipt before interpreting it."""
        role = name if artifact_role is None else artifact_role
        trace.require(role not in self.artifacts, 'Duplicate one-pod receipt')
        (self.directory/'benchmark'/name).write_bytes(raw)
        self.artifacts[role] = 'benchmark/'+name
        return raw

    def command(self, guest, arguments, *, payload=None, timeout=30, stream_limit=None):
        """Existing bounded transport and strict status/stderr policy, with raw receipts."""
        if self.phase_deadline is not None:
            timeout = min(timeout, self.phase_deadline-time.monotonic())
            if timeout <= 0:
                raise TimeoutError('Kata measured operation deadline exhausted')
        self.serial += 1
        trace.require(self.serial <= 4096, 'One-pod command bound exceeded')
        name = f'command-{self.serial:04d}'
        if payload is not None:
            self.save(name+'.stdin', payload)
        argv = ['/usr/bin/ssh', *scoped_ssh_options(self.deployment.known_hosts), '-T', '-i',
                str(self.deployment.ssh_key), '--',
                guest_login_name(guest.name)+'@'+guest.ip, shlex.join(arguments)]
        try:
            if stream_limit is None:
                status, output, error = execution.capture(argv, payload, timeout)
            else:
                status, output, error = execution.capture(argv, payload, timeout,
                                                          stream_limit=stream_limit)
        except execution.CaptureFailure as failure:
            self.save(name+'.stdout', failure.stdout)
            self.save(name+'.stderr', failure.stderr)
            raise
        self.save(name+'.stdout', output)
        self.save(name+'.stderr', error)
        with (self.directory/'benchmark/commands.jsonl').open('ab') as stream:
            stream.write(canonical_json({'receipt': name, 'vm_id': guest.vm_id,
                                         'argv': list(arguments), 'returncode': status})+b'\n')
        self.artifacts['commands.jsonl'] = 'benchmark/commands.jsonl'
        trace.require(status == 0, 'One-pod native command failed')
        successor_create = (timing_inputs.successor_source(self.node_artifact)
                            and arguments == ('/usr/bin/kubectl', '--namespace=default',
                                '--request-timeout=10s', 'create', '-f', '-', '-o', 'json'))
        if successor_create:
            trace.require(self._accept_measured_create(guest, payload, output, error),
                          'Unexpected successor measured-create stderr or identity')
        elif error:
            if guest.vm_id == self.worker.vm_id and _ctr_registry_warnings(
                    arguments, error, snapshotter=self.snapshotter):
                accepted = True
            elif arguments == ('/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                             'apply', '-f', '-', '-o', 'json') and self.current is not None:
                accepted = accept_kubectl_apply_stderr(error, self.current['name'])
            else:
                accepted = (arguments[0] == '/usr/bin/kubectl'
                            and accept_kubectl_trace_stderr(error))
            trace.require(accepted, 'Unexpected one-pod stderr')
        return output

    def _accept_measured_create(self, guest, payload, output, error):
        """Keep successor stderr admission on this exact current hundred-Pod request."""
        current = self.current
        if guest.vm_id != self.controller.vm_id or self.applications != 100 or current is None:
            return False
        # pylint: disable-next=unidiomatic-typecheck
        if (type(current.get('count')) is not int or current['count'] != 100
                or current.get('attempted') is not True
                or re.fullmatch('[0-9a-f]{32}', self.directory.name) is None):
            return False
        name = 'kata-'+self.directory.name+'-measured'
        labels = {'continuum.io/run': self.directory.name, 'continuum.io/phase': 'measured'}
        expected = job(name, labels, shared._hostname(self.worker), self.reference,
                       applications=100)
        return (current.get('name') == name and current.get('labels') == labels
                and current.get('request') == expected and payload == canonical_json(expected)
                and timing_inputs.accept_create_stderr(error, output, expected))

    def kube(self, *arguments, payload=None, command=None):
        """Controller-only bounded API access."""
        return (command or self.command)(self.controller, ('/usr/bin/kubectl',
            '--namespace=default', '--request-timeout=10s', *arguments), payload=payload)

    def native(self, request):
        """Only the fixed process observation, through the existing capture path."""
        return json.loads(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
                                       payload=canonical_json(request)))

    def application_log(self, pod, phase):
        """Reuse the existing complete-CRI projection at the exact UID/attempt-zero path."""
        path = '/var/log/pods/default_'+pod['metadata']['name']+'_'+pod['metadata']['uid']
        path += '/empty/0.log'
        row = json.loads(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', raw_trace.NATIVE),
            payload=canonical_json({'action': 'log', 'path': path})))
        raw = base64.b64decode(row['data'], validate=True)
        trace.require(row['boot_id'] == self.boot and row['path'] == path
                      and row['bytes'] == len(raw)
                      and row['sha256'] == hashlib.sha256(raw).hexdigest(),
                      'Current CRI log identity/hash differs')
        self.save(phase+'.application.cri', raw)
        messages = raw_trace.cri_messages(raw)
        self.save(phase+'.application.log', messages)
        return messages.decode().splitlines()

    def nodes(self, *, query=None):
        """Bind Ready node boot/UID and the selected RuntimeClass before workload effects."""
        query = query or self.kube
        rows = json.loads(query('get', 'nodes', '-o', 'json'))['items']
        trace.require(len(rows) == 2, 'Expected exactly two Ready nodes')
        for guest in (self.controller, self.worker):
            node, = (row for row in rows if row['metadata']['name'] == shared._hostname(guest))
            trace.require(shared._uid(node['metadata']['uid'])
                          and [x['address'] for x in node['status']['addresses']
                               if x['type'] == 'InternalIP'] == [guest.ip]
                          and any(x['type'] == 'Ready' and x['status'] == 'True'
                                  for x in node['status']['conditions']), 'Node not Ready/bound')
            identity = {'node_uid': node['metadata']['uid'],
                        'boot_id': node['status']['nodeInfo']['bootID']}
            trace.require(self.node_identities.get(guest.vm_id) in (None, identity),
                          'Node UID/boot changed')
            self.node_identities[guest.vm_id] = identity
            if guest == self.worker:
                trace.require(self.boot in (None, node['status']['nodeInfo']['bootID']),
                              'Worker rebooted')
                self.boot = node['status']['nodeInfo']['bootID']
        runtime_class = json.loads(query('get', 'runtimeclass', self.runtime, '-o', 'json'))
        trace.require(runtime_class['handler'] == self.runtime, 'RuntimeClass handler differs')

    def capacity(self):
        """Check current worker slots, CNI readiness and available resources before 100 Pods."""
        if self.applications == 1:
            return
        name = shared._hostname(self.worker)
        node, = (row for row in json.loads(self.kube('get', 'nodes', '-o', 'json'))['items']
                 if row['metadata']['name'] == name)
        assigned = [row for row in json.loads(self.kube('get', 'pods', '--all-namespaces',
                    '-o', 'json'))['items'] if row['spec'].get('nodeName') == name]
        pods = [row for row in assigned
                if row.get('status', {}).get('phase') not in ('Succeeded', 'Failed')]
        trace.require(node['spec'].get('podCIDR') and any(
            row['metadata'].get('labels', {}).get('app') == 'flannel'
            and row['status'].get('phase') == 'Running'
            and any(condition['type'] == 'Ready' and condition['status'] == 'True'
                    for condition in row['status'].get('conditions', [])) for row in pods),
            'Worker PodCIDR or current Ready CNI is missing')
        pool = ipaddress.IPv4Network(node['spec']['podCIDR'], strict=True)
        trace.require(node['spec'].get('podCIDRs', [str(pool)]) == [str(pool)],
                      'Worker requires one consistent IPv4 PodCIDR')
        consumers = [row for row in assigned if not row['spec'].get('hostNetwork', False)]
        for pod in consumers:
            addresses = pod.get('status', {}).get('podIPs', [])
            if not addresses and pod.get('status', {}).get('podIP'):
                addresses = [{'ip': pod['status']['podIP']}]
            trace.require(len(addresses) <= 1 and all(
                ipaddress.IPv4Address(row['ip']) in pool for row in addresses),
                'Current worker Pod IP is outside its selected IPv4 pool')
        # Flannel host-local reserves network, broadcast and the first usable
        # address for its bridge gateway. Keep even terminal Pod allocations charged.
        cni_free = pool.num_addresses-3-len(consumers)
        trace.require(cni_free >= 100, 'Worker IPv4 PodCIDR has fewer than 100 free addresses')
        def quantity(value, resource):
            value = str(value)
            pattern = (r'([0-9]+(?:\.[0-9]+)?)(m?)' if resource == 'cpu'
                       else r'([0-9]+)(Ki|Mi|Gi|Ti|k|M|G|T)?')
            match = re.fullmatch(pattern, value)
            trace.require(match is not None, 'Unsupported current Kubernetes quantity')
            scales = {'': 1, None: 1, 'm': Decimal('.001'), 'Ki': 1024,
                      'Mi': 1024**2, 'Gi': 1024**3, 'Ti': 1024**4,
                      'k': 1000, 'M': 1000**2, 'G': 1000**3, 'T': 1000**4}
            return Decimal(match[1])*scales[match[2]]
        allocated = node['status']['allocatable']
        trace.require(int(allocated['pods'])-len(pods) >= 100,
                      'Worker has fewer than 100 free Pod slots')
        totals = {'cpu': Decimal(5), 'memory': Decimal(500*1024**2*100)}
        for pod in pods:
            spec = pod['spec']
            for resource in totals:
                regular = sum(quantity(container.get('resources', {}).get('requests', {}).get(
                    resource, '0'), resource) for container in spec['containers'])
                initial = max([quantity(container.get('resources', {}).get('requests', {}).get(
                    resource, '0'), resource) for container in spec.get('initContainers', [])]
                              or [Decimal(0)])
                totals[resource] += max(regular, initial)+quantity(
                    spec.get('overhead', {}).get(resource, '0'), resource)
        trace.require(all(quantity(allocated[key], key) >= value
                          for key, value in totals.items()),
                      'Worker allocatable resources cannot admit the selected Job')
        memory = self.command(self.worker, ('cat', '/proc/meminfo')).decode()
        available, = re.findall(r'^MemAvailable:\s+([0-9]+) kB$', memory, re.MULTILINE)
        trace.require(int(available)*1024 >= 500*1024**2*100,
                      'Worker available memory is below the selected request footprint')
        self.save('worker-capacity.json', canonical_json({'node': node, 'pods': pods,
            'cni_allocations_charged': len(consumers), 'cni_free_addresses': cni_free,
            'meminfo': memory, 'required_requests': {key: str(value)
                for key, value in totals.items()},
            'scope': 'current admission headroom only; actual Kata memory remains observed'}))

    def collector(self):
        """Bind the existing software-owned collector before and after workload cleanup."""
        name = 'continuum-kata-'+self.worker.uuid
        raw = self.command(self.worker, ('sudo', '-n', 'docker', 'inspect', name))
        self.collector_id = collector_identity(raw, self.worker, self.software_owner,
                                               self.jaeger_reference, self.collector_id)

    def get_job(self):
        """Read only the current unique name, retaining UID/spec checks even during cleanup."""
        raw = self.kube('get', 'job', self.current['name'], '--ignore-not-found', '-o', 'json')
        if not raw.strip():
            return None
        return self.check_job(json.loads(raw))

    def check_job(self, record):
        """Validate an apply response or reread against the same UID/spec contract."""
        wanted = self.current['request']
        metadata = record['metadata']
        trace.require(shared._uid(metadata['uid']) and metadata['name'] == self.current['name']
                      and shared._matches_labels(metadata, self.current['labels'])
                      and self.current.get('uid') in (None, metadata['uid']), 'Foreign Job UID')
        for key in ('completions', 'parallelism', 'backoffLimit', 'activeDeadlineSeconds'):
            trace.require(record['spec'][key] == wanted['spec'][key], 'Job protocol differs')
        actual, expected = record['spec']['template']['spec'], wanted['spec']['template']['spec']
        trace.require(not any(actual.get(key) for key in ('nodeName', 'initContainers', 'volumes'))
                      and actual['runtimeClassName'] == self.runtime
                      and actual['restartPolicy'] == 'Never'
                      and actual['affinity'] == expected['affinity']
                      and len(actual['containers']) == 1, 'Job scheduling differs')
        container = actual['containers'][0]
        trace.require(all(container.get(key) == value
                          for key, value in expected['containers'][0].items())
                      and not any(container.get(key) for key in ('command', 'args', 'envFrom',
                                                                'lifecycle', 'volumeMounts')),
                      'Job application differs')
        return record

    def pods(self):
        """Select only invocation/phase labels and validate the exact owning UID."""
        selector = ','.join(key+'='+value for key, value in sorted(self.current['labels'].items()))
        rows = json.loads(self.kube('get', 'pods', '-l', selector, '-o', 'json'))['items']
        count = self.current.get('count', 1)
        trace.require(len(rows) <= count, 'Too many current Kata Pod attempts')
        trace.require(len({pod['metadata']['uid'] for pod in rows}) == len(rows)
                      and len({pod['metadata']['name'] for pod in rows}) == len(rows),
                      'Duplicate Kata Pod identity')
        for pod in rows:
            metadata = pod['metadata']
            trace.require(shared._uid(metadata['uid'])
                          and shared._matches_labels(metadata, self.current['labels'])
                          and any(ref.get('kind') == 'Job' and ref.get('controller') is True
                                  and ref.get('uid') == self.current.get('uid')
                                  for ref in metadata.get('ownerReferences', [])),
                          'Foreign Pod UID')
            spec = pod['spec']
            wanted = self.current['request']['spec']['template']['spec']
            trace.require(spec.get('nodeName') in (None, shared._hostname(self.worker))
                          and spec.get('runtimeClassName') == self.runtime
                          and spec.get('restartPolicy') == 'Never'
                          and spec.get('affinity') == wanted['affinity']
                          and len(spec['containers']) == 1
                          and not spec.get('initContainers')
                          and service_account_projection(spec),
                          'Current Pod protocol differs')
            container = spec['containers'][0]
            trace.require(all(container.get(key) == value
                              for key, value in wanted['containers'][0].items())
                          and not any(container.get(key) for key in ('command', 'args',
                              'envFrom', 'lifecycle')), 'Current Pod image differs')
        return rows

    def bind(self, pod, cid, measured):
        """Capture while the initial task still runs; never infer a nested application PID."""
        record = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid)))
        sid = record['info']['sandboxID']
        trace.require(trace.CID.fullmatch(sid), 'Invalid sandbox ID')
        sandbox = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'inspectp', '-o', 'json', sid)))
        identity = cri_identity(record, sandbox, pod, cid, self.reference, self.config_digest)
        self.current['cri'] = identity
        if not measured:
            return
        containers = {}
        for identifier in (sid, cid):
            info = json.loads(self.command(self.worker,
                ('sudo', '-n', 'ctr', '--address', CONTAINERD, '-n', 'k8s.io',
                 'containers', 'info', identifier)))
            trace.require(info['ID'] == identifier
                          and info['Runtime']['Name'] == 'io.containerd.'+self.runtime+'.v2'
                          and info['Snapshotter'] == self.snapshotter
                          and isinstance(info['SnapshotKey'], str) and info['SnapshotKey'],
                          'Container runtime/snapshot binding differs')
            if identifier == cid:
                trace.require(info['Image'] == self.reference, 'Current container image differs')
            snapshot = json.loads(self.command(self.worker,
                ('sudo', '-n', 'ctr', '--address', CONTAINERD, '-n', 'k8s.io',
                 'snapshots', '--snapshotter', self.snapshotter,
                 'info', info['SnapshotKey'])))
            trace.require(snapshot['Name'] == info['SnapshotKey'], 'Snapshot key differs')
            containers[identifier] = {'container': info, 'snapshot': snapshot}
            if self.snapshotter == 'devmapper':
                containers[identifier]['devmapper'] = self.devmapper(info['SnapshotKey'])
        configuration = FC_CONFIG if self.runtime == 'kata-fc' else CONFIG
        executable = FIRECRACKER if self.runtime == 'kata-fc' else QEMU
        hypervisor = 'firecracker' if self.runtime == 'kata-fc' else 'qemu'
        config_raw = self.command(self.worker, ('sudo', '-n', 'cat', configuration))
        config = tomllib.loads(config_raw.decode())
        trace.require(config['hypervisor'][hypervisor]['path'] == executable
                      and config['runtime']['enable_tracing'] is True, 'Kata config differs')
        if (self.runtime, self.snapshotter) == ('kata-qemu', 'devmapper'):
            trace.require(config['runtime'].get('sandbox_cgroup_only') is True,
                          'QEMU devmapper sandbox cgroup configuration differs')
        pid = trace.task_pid(self.command(self.worker,
            ('sudo', '-n', 'ctr', '--address', CONTAINERD, '-n', 'k8s.io', 'tasks', 'list')),
            cid, sid)
        native = process_identity(self.native({'pid': pid}), pid, sid, self.boot, self.hashes,
                                  runtime=self.runtime, shim_path=self.shim_path)
        self.proof = {'current': identity, 'job_uid': self.current['uid'],
                      'nodes': self.node_identities,
                      'containerd': containers, 'processes': native,
                      'configuration_sha256': hashlib.sha256(config_raw).hexdigest()}
        if (self.runtime, self.snapshotter) == ('kata-qemu', 'devmapper'):
            self.proof['sandbox_cgroup_only'] = config['runtime']['sandbox_cgroup_only']
        self.save('runtime-proof.json', canonical_json(self.proof))

    def devmapper(self, key):
        """Join the current snapshot mount to its thin device and inspected owned guest pool."""
        prefix = ('sudo', '-n', 'ctr', '--address', CONTAINERD, '-n', 'k8s.io')
        pool = 'continuum-kata-'+self.worker.uuid.replace('-', '')
        mount = self.command(self.worker, prefix+('snapshots', '--snapshotter', 'devmapper',
                                                'mounts', MOUNT_TARGET, key))
        device, _snapshot_id = devmapper_mount(mount, pool)
        observed = json.loads(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', POOL_HELPER, 'inspect',
             '--owner', self.software_owner, '--guest-uuid', self.worker.uuid)))
        source = (Path(__file__).resolve().parents[3]
                  /'roles/resource_manager/kata_containers/files/devmapper.py')
        pool_uuid = ('CONTINUUM-KATA-'+self.worker.uuid.replace('-', '')+'-'+
                     hashlib.sha256(self.software_owner.encode()).hexdigest()[:16])
        trace.require(observed['status_result'] == 'verified'
                      and observed['owner'] == self.software_owner
                      and observed['guest_uuid'] == self.worker.uuid
                      and observed['pool_name'] == pool and observed['pool_uuid'] == pool_uuid
                      and observed['source_sha256'] == hashlib.sha256(
                          source.read_bytes()).hexdigest(),
                      'Current owned devmapper pool identity differs')
        expected = ['0', str(20*1024**3//512), 'thin-pool',
                    observed['loops']['meta']['device'], observed['loops']['data']['device'],
                    '128', '32768']
        trace.require(observed['table'].split() in (expected, expected+['0']),
                      'Inspected devmapper pool table differs')
        info = self.command(self.worker, ('sudo', '-n', 'dmsetup', 'info', '-c', '--noheadings',
            '--separator', '|', '-o', 'name,major,minor,uuid', pool)).decode().strip().split('|')
        trace.require(len(info) == 4 and info[0] == pool and info[3] == pool_uuid
                      and all(re.fullmatch(r'[0-9]+', item) for item in info[1:3]),
                      'Current devmapper pool device differs')
        table = self.command(self.worker,
            ('sudo', '-n', 'dmsetup', 'table', pool)).decode().strip()
        trace.require(table == observed['table'], 'Current devmapper pool table differs')
        thin = self.command(self.worker,
            ('sudo', '-n', 'dmsetup', 'table', device)).decode().split()
        trace.require(len(thin) == 5 and thin[0] == '0'
                      and re.fullmatch(r'[1-9][0-9]*', thin[1])
                      and thin[2:4] == ['thin', info[1]+':'+info[2]]
                      and re.fullmatch(r'[1-9][0-9]*', thin[4]),
                      'Current devmapper thin mapping differs')
        device_info = self.command(self.worker, ('sudo', '-n', 'dmsetup', 'info', '-c',
            '--noheadings', '--separator', '|', '-o', 'name,major,minor', device))
        fields = device_info.decode().strip().split('|')
        trace.require(len(fields) == 3 and fields[0] == device
                      and all(re.fullmatch(r'[0-9]+', item) for item in fields[1:]),
                      'Current devmapper snapshot device differs')
        stat = self.command(self.worker, ('sudo', '-n', '/usr/bin/stat', '-L',
            '--format=%F:%t:%T', '/dev/mapper/'+device)).decode().strip().split(':')
        trace.require(len(stat) == 3 and stat[0] == 'block special file'
                      and all(re.fullmatch(r'[0-9a-f]+', item) for item in stat[1:])
                      and [int(item, 16) for item in stat[1:]]
                      == [int(item) for item in fields[1:]],
                      'Current devmapper source block identity differs')
        return {'device': '/dev/mapper/'+device, 'thin_id': thin[4], 'thin_table': thin,
                'device_number': fields[1]+':'+fields[2],
                'pool_device': info[1]+':'+info[2], 'pool': observed}

    def bind_batch(self, pending):
        """Bind at most sixteen current Pods using the fixed native read batch."""
        cids = [cid for _pod, cid in pending]
        config_digest, rows = qemu_bindings(self.command, self.worker, cids, self.boot,
                                           self.reference)
        parsed, pids = [], []
        existing = tuple(self.proofs.values())
        known_cids = {proof['current']['container_id'] for proof in existing}
        known_sids = {proof['current']['sandbox_id'] for proof in existing}
        for (pod, cid), (record, sandbox, containers) in zip(pending, rows, strict=True):
            identity = cri_identity(record, sandbox, pod, cid, self.reference, self.config_digest)
            sid = identity['sandbox_id']
            trace.require(cid not in known_cids and sid not in known_sids
                          and pod['metadata']['uid'] not in self.proofs,
                          'Kata identity batch reused a Pod, container or sandbox')
            trace.require(all(v['snapshot']['Name'] == v['container']['SnapshotKey']
                              for v in containers.values()), 'Snapshot key differs')
            pids.append(trace.cri_vmm_pid(record, sandbox))
            parsed.append((pod, identity, containers))
            known_cids.add(cid)
            known_sids.add(sid)
        trace.require(len(set(pids)) == len(pids)
                      and not set(pids).intersection(
                          proof['processes']['vmm']['pid'] for proof in existing),
                      'Distinct sandboxes share a VMM task')
        native = self.native({'pids': pids})
        trace.require(isinstance(native, list) and len(native) == len(parsed),
                      'Native process batch differs')
        for (pod, identity, containers), pid, observation in zip(parsed, pids, native):
            processes = process_identity(observation, pid, identity['sandbox_id'],
                                         self.boot, self.hashes, shim_path=self.shim_path)
            proof = {'current': identity, 'job_uid': self.current['uid'],
                'nodes': self.node_identities, 'containerd': containers, 'processes': processes,
                'configuration_sha256': config_digest}
            uid = pod['metadata']['uid']
            self.proofs[uid] = proof
            self.current.setdefault('records', {})[uid] = {
                'pod': pod, 'cri': identity, 'seen_running': True}
            self.save('runtime-pod-'+uid+'.json', canonical_json(proof))

    def execute(self, *, warmup):
        """Apply once, bind the running initial attempt, and retain completion plus raw logs."""
        if not warmup and self.applications == 100:
            self.execute_hundred()
            return
        phase = 'warmup' if warmup else 'measured'
        name = 'kata-'+self.directory.name+'-'+phase
        labels = {'continuum.io/run': self.directory.name, 'continuum.io/phase': phase}
        request = job(name, labels, shared._hostname(self.worker), self.reference, warmup=warmup,
                      runtime=self.runtime)
        self.current = {'name': name, 'labels': labels, 'request': request, 'attempted': False}
        trace.require(self.get_job() is None and not self.pods(), 'Workload already exists')
        self.save(phase+'.request.json', canonical_json(request))
        self.current['attempted'] = True
        applied = self.check_job(json.loads(self.kube(
            'apply', '-f', '-', '-o', 'json', payload=canonical_json(request))))
        self.current['uid'] = applied['metadata']['uid']
        created = self.get_job()
        trace.require(created is not None, 'Applied Job is missing')
        deadline = time.monotonic()+OPTIONS['worker_ready_timeout_seconds']
        while time.monotonic() < deadline:
            pods = self.pods()
            if pods:
                pod, = pods
                trace.require(self.current.get('pod_uid') in (None, pod['metadata']['uid']),
                              'Pod replaced')
                self.current['pod_uid'] = pod['metadata']['uid']
                trace.require(pod['status'].get('phase') != 'Failed', 'Pod failed')
                statuses = pod['status'].get('containerStatuses', [])
                if statuses:
                    status, = statuses
                    trace.require(status['name'] == 'empty' and status['restartCount'] == 0,
                                  'Current application restarted')
                    identity = status.get('containerID', '')
                    if identity:
                        trace.require(identity.startswith('containerd://')
                                      and trace.CID.fullmatch(
                                          identity.removeprefix('containerd://')),
                                      'Current container runtime/ID differs')
                    else:
                        trace.require(status.get('state', {}).get('waiting', {}).get('reason')
                                      in ('ContainerCreating', 'PodInitializing'),
                                      'Application failed before creation')
                    cid = identity.removeprefix('containerd://')
                    if trace.CID.fullmatch(cid):
                        trace.require(pod['spec']['nodeName'] == shared._hostname(self.worker)
                                      and pod['spec']['runtimeClassName'] == self.runtime,
                                      'Pod placement/runtime differs')
                        trace.require(self.current.get('pod_uid') in (None, pod['metadata']['uid']),
                                      'Pod replaced')
                        self.current['pod_uid'] = pod['metadata']['uid']
                        if 'cri' not in self.current:
                            trace.require('running' in status['state'],
                                          'Missed while-running identity observation')
                            self.bind(pod, cid, not warmup)
                        trace.require(cid == self.current['cri']['container_id'],
                                      'Container replaced')
                        if 'terminated' in status['state']:
                            completed = self.get_job()
                            trace.require(status['state']['terminated']['exitCode'] == 0
                                          and not completed.get('status', {}).get('failed'),
                                          'Application/Job failed')
                            if completed.get('status', {}).get('succeeded') == 1:
                                logs = self.kube('logs', pod['metadata']['name'], '-c', 'empty',
                                                 '--timestamps=true')
                                api_lines = [line.partition(' ')[2]
                                             for line in logs.decode().splitlines()]
                                lines = self.application_log(pod, phase)
                                trace.require(lines.count('Start the application') == 1
                                              and lines.count('End the application') == 1
                                              and lines.index('Start the application')
                                              < lines.index('End the application')
                                              and lines == api_lines,
                                              'Start/End markers incomplete')
                                self.save(phase+'.completed.json', canonical_json({
                                    'job': completed, 'pod': pod, 'cri': self.current['cri']}))
                                return
            time.sleep(.5)
        raise TimeoutError('One-pod Job did not complete within its bound')

    def execute_hundred(self):  # pylint: disable=too-many-locals
        """Observe every initial Pod through one parallel Job, without a simultaneity rule."""
        name = 'kata-'+self.directory.name+'-measured'
        labels = {'continuum.io/run': self.directory.name, 'continuum.io/phase': 'measured'}
        request = job(name, labels, shared._hostname(self.worker), self.reference, applications=100)
        self.current = {'name': name, 'labels': labels, 'request': request, 'attempted': False,
                        'count': 100, 'records': {}, 'observed': {}}
        trace.require(self.get_job() is None and not self.pods(), 'Workload already exists')
        self.save('measured.request.json', canonical_json(request))
        self.phase_deadline = time.monotonic()+OPTIONS['worker_ready_timeout_seconds']
        snapshots, peak, primary = [], 0, None
        try:
            if self.causal_capture is not None:
                self.causal_capture.start_window()
            self.current['attempted'] = True
            applied = self.check_job(json.loads(self.kube(
                'create', '-f', '-', '-o', 'json', payload=canonical_json(request))))
            self.current['uid'] = applied['metadata']['uid']
            while time.monotonic() < self.phase_deadline:
                if self.causal_capture is not None:
                    self.causal_capture.check_window()
                current_job = self.get_job()
                trace.require(current_job is not None
                              and not current_job.get('status', {}).get('failed'),
                              'Current measured Job disappeared or failed')
                rows = (self.causal_capture.resources.read_population()
                        if self.causal_capture is not None else self.pods())
                ids = {pod['metadata']['uid'] for pod in rows}
                trace.require(set(self.current['observed'].values()) <= ids,
                              'An initial Kata Pod disappeared')
                pending, running, cids = [], 0, set()
                for pod in rows:
                    metadata, status = pod['metadata'], pod.get('status', {})
                    uid, pod_name = metadata['uid'], metadata['name']
                    trace.require(self.current['observed'].get(pod_name) in (None, uid),
                                  'An initial Kata Pod was replaced')
                    self.current['observed'][pod_name] = uid
                    trace.require(len(self.current['observed']) <= 100
                                  and status.get('phase') != 'Failed', 'Kata Pod failed/retried')
                    statuses = status.get('containerStatuses', [])
                    if not statuses:
                        continue
                    trace.require(len(statuses) == 1, 'Multiple Kata container statuses')
                    container, = statuses
                    trace.require(container['name'] == 'empty' and container['restartCount'] == 0,
                                  'Current application restarted')
                    identifier = container.get('containerID', '')
                    if not identifier:
                        trace.require(container.get('state', {}).get('waiting', {}).get('reason')
                                      in ('ContainerCreating', 'PodInitializing'),
                                      'Application failed before creation')
                        continue
                    trace.require(identifier.startswith('containerd://')
                                  and trace.CID.fullmatch(identifier.removeprefix('containerd://')),
                                  'Current container identity differs')
                    cid = identifier.removeprefix('containerd://')
                    trace.require(pod['spec'].get('nodeName') == shared._hostname(self.worker),
                                  'Current Kata application is on another node')
                    trace.require(cid not in cids, 'Container identity shared by distinct Pods')
                    cids.add(cid)
                    state = container['state']
                    running += int('running' in state)
                    if uid not in self.current['records']:
                        trace.require('running' in state and status.get('phase') == 'Running',
                                      'Missed while-running Kata identity')
                        pending.append((pod, cid))
                    else:
                        record = self.current['records'][uid]
                        trace.require(cid == record['cri']['container_id'], 'Container replaced')
                        record['pod'] = pod
                        if 'terminated' in state and uid not in self.completed_ids:
                            trace.require(state['terminated']['exitCode'] == 0,
                                          'Current application failed')
                            api = self.kube('logs', pod_name, '-c', 'empty', '--timestamps=true')
                            api_lines = [line.partition(' ')[2]
                                         for line in api.decode().splitlines()]
                            lines = self.application_log(pod, 'measured-'+uid)
                            trace.require(lines.count('Start the application') == 1
                                          and lines.count('End the application') == 1
                                          and lines.index('Start the application')
                                          < lines.index('End the application')
                                          and lines == api_lines,
                                          'Start/End markers incomplete')
                            self.completed_ids.add(uid)
                peak = max(peak, running)
                self.peak_running = peak
                snapshots.append({'monotonic_ns': time.monotonic_ns(), 'observed': len(rows),
                                  'running': running, 'completed': len(self.completed_ids)})
                if self.causal_capture is not None:
                    retry = [record for uid, record in self.current['records'].items()
                             if uid not in self.completed_ids]
                    for offset in range(0, len(retry), 16):
                        self.causal_capture.observe_starts(retry[offset:offset+16])
                for offset in range(0, len(pending), 16):
                    if self.causal_capture is not None:
                        self.causal_capture.check_window()
                    batch = pending[offset:offset+16]
                    self.bind_batch(batch)
                    if self.causal_capture is not None:
                        self.causal_capture.observe_starts([
                            self.current['records'][pod['metadata']['uid']] for pod, _cid in batch])
                        self.causal_capture.resource_due()
                if self.causal_capture is not None:
                    self.causal_capture.resource_due()
                if len(self.completed_ids) == 100:
                    final = self.get_job()
                    if final.get('status', {}).get('succeeded') == 100:
                        trace.require(len(self.proofs) == 100
                                      and len(self.current['observed']) == 100,
                                      'Incomplete initial Kata identity set')
                        self.proof = {'nodes': self.node_identities,
                                      'pods': [self.proofs[uid] for uid in sorted(self.proofs)]}
                        self.save('runtime-proof.json', canonical_json(self.proof))
                        self.save('measured.completed.json', canonical_json({
                            'job': final, 'pods': [self.current['records'][uid]
                                                  for uid in sorted(self.completed_ids)],
                            'observed_peak_running': peak, 'applications_completed': 100}))
                        if self.causal_capture is not None:
                            self.causal_capture.resources.complete(final, self.serial)
                        return
                time.sleep(1)
            raise TimeoutError('Hundred-pod Job did not complete within its bound')
        except BaseException as error:
            primary = error
            raise
        finally:
            self.phase_deadline = None
            try:
                self.save('measured.snapshots.json', canonical_json(snapshots))
            except BaseException as error:
                if primary is None:
                    raise
                primary.add_note('Kata snapshot persistence failed: '+type(error).__name__)

    def cleanup(self):
        """Delete only the current Job UID, then require its Pod and sandbox to disappear."""
        if self.current is None or not self.current['attempted']:
            return
        if self.current.get('count') == 100:
            try:
                self.cleanup_hundred()
            finally:
                self.phase_deadline = None
            return
        trace.require(self.current.get('uid') is not None, 'Unconfirmed apply cleanup')
        record = self.get_job()
        if record is not None:
            uri = '/apis/batch/v1/namespaces/default/jobs/'+self.current['name']
            self.kube('delete', '--raw', uri, '-f', '-',
                      payload=canonical_json(shared._delete_options(self.current['uid'])))
        # The API objects can disappear before the runtime removes their sandbox.
        deadline = time.monotonic()+90
        while time.monotonic() < deadline:
            remaining = self.get_job() is not None or bool(self.pods())
            if not remaining:
                cri = self.current.get('cri')
                if cri:
                    sandboxes = json.loads(self.command(self.worker,
                        ('sudo', '-n', 'crictl', 'pods', '-o', 'json')))['items']
                    remaining = any(row['id'] == cri['sandbox_id'] for row in sandboxes)
                if not remaining:
                    if self.proof:
                        gone = self.native({'action': 'gone', 'processes': self.proof['processes']})
                        if not gone['absent']:
                            time.sleep(.5)
                            continue
                    self.current = None
                    return
            time.sleep(.5)
        raise TimeoutError('Owned Job/Pod/sandbox/process cleanup is unverified')

    def cleanup_hundred(self):
        """Remove one exact Job and verify all captured sandboxes and process starts gone."""
        trace.require(self.current.get('uid') is not None, 'Unconfirmed apply cleanup')
        self.phase_deadline = None
        record = self.get_job()
        if record is not None:
            uri = '/apis/batch/v1/namespaces/default/jobs/'+self.current['name']
            self.kube('delete', '--raw', uri, '-f', '-',
                      payload=canonical_json(shared._delete_options(self.current['uid'])))
        observed = set(self.current['observed'].values())
        sandboxes = {proof['current']['sandbox_id'] for proof in self.proofs.values()}
        deadline = time.monotonic()+90
        self.phase_deadline = deadline
        while time.monotonic() < deadline:
            remaining = self.get_job() is not None or bool(self.pods())
            rows = json.loads(self.command(self.worker,
                ('sudo', '-n', 'crictl', 'pods', '-o', 'json')))['items']
            remaining = remaining or any(row['id'] in sandboxes
                or row.get('metadata', {}).get('uid') in observed for row in rows)
            if not remaining:
                trace.require(len(observed) == len(sandboxes) == len(self.proofs) == 100,
                              'Incomplete hundred-pod runtime cleanup identities')
                gone = self.native({'action': 'gone_many', 'processes': [
                    self.proofs[uid]['processes'] for uid in sorted(self.proofs)]})
                trace.require(gone['boot_id'] == self.boot, 'Worker rebooted during cleanup')
                if gone['absent']:
                    self.save('measured.cleanup.json', canonical_json({
                        'job_uid': self.current['uid'], 'pod_uids_absent': sorted(observed),
                        'sandboxes_absent': len(sandboxes), 'native_processes': gone}))
                    self.current = None
                    return
            time.sleep(.5)
        raise TimeoutError('Owned hundred-pod Job/Pod/sandbox/process cleanup is unverified')

    def traces(self):
        """Reread only the current CID/SID anchor after its sandbox/agent has exited."""
        if self.applications == 100:
            self.traces_hundred()
            return
        current = self.proof['current']
        self.collector()
        query = urlencode({'service': 'kata', 'operation': 'CreateContainer', 'limit': 100,
                           'tags': json.dumps({'container_id': current['container_id'],
                                               'sandbox_id': current['sandbox_id']})})
        deadline = time.monotonic()+30
        while time.monotonic() < deadline:
            document = json.loads(self.command(self.worker, ('curl', '--fail', '--silent',
                '--show-error', '--max-time', '10', 'http://127.0.0.1:16686/api/traces?'+query)))
            if document['data']:
                selected = trace.anchor(document, current['container_id'], current['sandbox_id'])
                exact = '/api/traces/'+selected['trace_id']
                private = self.shim_path == WITNESS_EXECUTABLE
                if private:
                    exact += '?raw=true'
                complete = json.loads(self.command(self.worker, ('curl', '--fail', '--silent',
                    '--show-error', '--max-time', '10',
                    'http://127.0.0.1:16686'+exact)))
                final = trace.anchor(complete, current['container_id'], current['sandbox_id'])
                trace.require(all(final[key] == selected[key]
                                  for key in ('trace_id', 'span_id', 'container_id', 'sandbox_id')),
                              'Current trace identity changed during exact-ID reread')
                if private:
                    operands = trace._r04_kata_operands(complete, final)
                    observed = clock_witness.verify(complete, operands, self.proof,
                                                    self.directory.name)
                    observed['trace_receipt'] = self.artifacts[f'command-{self.serial:04d}.stdout']
                    self.save(WITNESS_ROLE, canonical_json(observed))
                final['scope'] = 'current identity anchor only; no complete agent/timing claim'
                self.save('trace-proof.json', canonical_json(final))
                self.trace_count = 1
                self.collector()
                return
            time.sleep(.5)
        raise TimeoutError('Current Kata trace was not exported after owned agent exit')

    def trace_documents(self, paths):
        """Read a finite set of exact local collector paths with retained raw responses."""
        trace.require(1 <= len(paths) <= 100, 'Current collector path count differs')
        documents = []
        for start in range(0, len(paths), 16):
            batch = paths[start:start+16]
            value = json.loads(self.command(self.worker,
                ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.R04_RAW_TRACES),
                payload=canonical_json({'paths': batch}), timeout=30))
            trace.require('error_type' not in value and len(value['responses']) == len(batch),
                          'Current collector batch failed or is incomplete')
            for expected, row in zip(batch, value['responses']):
                trace.require(row['path'] == expected, 'Current collector path differs')
                documents.append(json.loads(base64.b64decode(row['body'], validate=True)))
        return documents

    def _trace_hundred_anchors(self, pending, accepted, observe):
        """Collect exact raw documents and retain each verified current anchor."""
        while pending and time.monotonic() < self.phase_deadline:
            identities = list(pending.items())
            paths = ['/api/traces?'+urlencode({'service': 'kata',
                'operation': 'CreateContainer', 'limit': 100,
                'tags': json.dumps({'container_id': current['container_id'],
                                    'sandbox_id': current['sandbox_id']})})
                for _uid, current in identities]
            selected = []
            for (uid, current), document in zip(identities, self.trace_documents(paths)):
                if document['data']:
                    selected.append((uid, current, trace.anchor(document,
                        current['container_id'], current['sandbox_id'])))
            if selected:
                documents = self.trace_documents([
                    '/api/traces/'+anchor['trace_id']+'?raw=true'
                    for _uid, _current, anchor in selected])
                for (uid, current, anchor), document in zip(selected, documents):
                    final = trace.anchor(document, current['container_id'],
                                         current['sandbox_id'])
                    trace.require(all(final[key] == anchor[key] for key in (
                        'trace_id', 'span_id', 'container_id', 'sandbox_id')),
                        'Current trace identity changed during exact-ID reread')
                    accepted[uid] = final
                    del pending[uid]
                    if observe is not None:
                        observe(uid, document, final)
            if pending:
                time.sleep(.5)

    def traces_hundred(self):
        """Require the hundred exact anchors and optionally verify every private clock witness."""
        trace.require(len(self.proofs) == 100, 'Incomplete current Kata proof set')
        self.collector()
        pending = {uid: proof['current'] for uid, proof in self.proofs.items()}
        accepted = {}
        private = self.shim_path == WITNESS_EXECUTABLE
        witnesses, failures, shim_starts, trace_ids = {}, {}, set(), set()

        def observe(uid, document, final):
            try:
                operands = trace._r04_kata_operands(document, final)
                witness = clock_witness.verify(document, operands, self.proofs[uid],
                                                self.directory.name)
                shim = witness['shim']
                start = (witness['boot_id'], shim['pid'], shim['start_ticks'])
                trace.require(start not in shim_starts and witness['trace_id'] not in trace_ids,
                              'Kata clock witness trace or shim start reused')
                shim_starts.add(start)
                trace_ids.add(witness['trace_id'])
                witnesses[uid] = witness
            except (ValueError, KeyError, TypeError, IndexError) as error:
                failures[uid] = str(error)[:512]

        def retain():
            if private:
                failures.update({uid: 'Missing current Kata trace anchor' for uid in pending})
                self.save(WITNESS_ROLE, canonical_json({
                    'kind': 'R04KataHundredLocalShimClockWitness',
                    'invocation_nonce': self.directory.name,
                    'owner_clock_aligned': False,
                    'pods': witnesses,
                    'failures': failures,
                }))
            self.save('trace-proof.json', canonical_json({'pods': accepted,
                'scope': 'current identity anchors only; complete agent/clock timing held'}))
            self.trace_count = len(accepted)

        self.phase_deadline = time.monotonic()+30
        try:
            try:
                self._trace_hundred_anchors(pending, accepted, observe if private else None)
            except BaseException as primary:
                if private:
                    try:
                        retain()
                    except (OSError, ValueError) as error:
                        primary.add_note('R04 partial clock witness retention: '+str(error)[:512])
                raise
            trace.require(private or not pending, 'Missing current Kata trace anchors')
            retain()
            self.collector()
            trace.require(not failures, 'Incomplete hundred-Pod private clock witness')
        finally:
            self.phase_deadline = None


def collector_identity(raw, worker, software_owner, reference, previous):
    """Check that the same software-owned Jaeger collector still runs on this guest."""
    name = 'continuum-kata-'+worker.uuid
    rows = decode_json(raw)
    trace.require(isinstance(rows, list) and len(rows) == 1, 'Missing exact Jaeger collector')
    record, = rows
    labels = record['Config']['Labels']
    trace.require(trace.CID.fullmatch(record['Id'])
                  and record['Name'] == '/'+name and record['State']['Running'] is True
                  and labels.get('io.continuum.owner') == software_owner
                  and labels.get('io.continuum.guest_uuid') == worker.uuid
                  and record['Config']['Image'] == reference
                  and record['Image'] == JAEGER_CONFIG
                  and previous in (None, record['Id']),
                  'Software-owned Jaeger collector changed')
    return record['Id']


def jaeger_reference(images, staged, forwards, software_owner):
    """Resolve the software owner's Jaeger pin through the staged registry mapping."""
    return verified_image_ref(images, {item.local_name: item.immutable_ref
        for item in staged}, forwards.registry.guest_authority, software_owner, 'jaeger',
        mapped_repository=forwards.registry.destination(next(declaration
            for declaration in images if declaration.owner == software_owner
            and declaration.role == 'jaeger'))
            if isinstance(forwards.registry, SharedRegistry) else None)


def archive_hashes(path):
    """Hash the two actual executables from the already verified pinned release archive."""
    hashes = {}
    with tarfile.open(path) as archive:
        for name in (QEMU, SHIM):
            member = archive.getmember('.'+name)
            trace.require(member.isfile() and 0 < member.size <= 256*1024*1024,
                          'Pinned Kata executable archive member differs')
            stream = archive.extractfile(member)
            with stream:
                hashes[name] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return hashes


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Preserve primary failures and independent cleanup uncertainty in the standard bundle."""
    # Established benchmark dispatcher interface.
    # pylint: disable=too-many-positional-arguments,too-many-locals
    del runner
    run, cause, detail = None, None, None
    status, cleanup, cleanup_detail = 'invalid_input', 'not_started', None
    images, placements = (), ()
    options = dict(OPTIONS)
    try:
        directory = Path(directory)
        trace.require(re.fullmatch('[0-9a-f]{32}', directory.name), 'Invalid invocation token')
        owner, controller, worker, software, declarations = planned_scope(experiment, plan)
        options = {key: experiment.benchmark.config[key] for key in OPTIONS}
        if options['applications_per_worker'] == 1:
            options.update(runtime=software.config.get('runtime', 'kata-qemu'),
                           runtime_filesystem=software.config.get(
                               'runtime_filesystem', 'overlayfs'))
            if (options['runtime'], options['runtime_filesystem']) == ('kata-qemu', 'devmapper'):
                options['sandbox_cgroup_only'] = True
        guests, bound = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                             owner, declarations)
        hashes = archive_hashes(verify_archive(software.config['kata_artifact']))
        if options.get('runtime') == 'kata-fc':
            hashes[FC_EXECUTABLE] = FIRECRACKER_SHA256
        if 'clock_witness' in software.config:
            trace.require(guests[controller].owner_id == guests[worker].owner_id == 'local',
                          'Private Kata clock witness requires one local deployment owner')
            options['clock_witness_sha256'] = WITNESS_SHA256
            hashes[WITNESS_EXECUTABLE] = WITNESS_SHA256
        (directory/'benchmark').mkdir(mode=0o700)
        image = bound['worker'][1]
        phase, = (phase for phase in plan.phases if phase.phase == 'software')
        software_owner = 'software.module:'+software.id
        jaeger = jaeger_reference(phase.images, staged, forwards, software_owner)
        run = _Run(directory, deployment, guests[controller], guests[worker],
                   image.immutable_ref, image.identity.config_digest, hashes,
                   jaeger, software_owner)
        run.applications = options['applications_per_worker']
        run.runtime = software.config.get('runtime', 'kata-qemu')
        run.snapshotter = software.config.get('runtime_filesystem', 'overlayfs')
        if 'clock_witness_sha256' in options:
            run.shim_path = WITNESS_EXECUTABLE
        run.save('protocol.json', canonical_json({
            'kind': ('KataHundredPodFunctionalDevelopmentProof' if run.applications == 100
                     else 'KataOnePodDevelopmentProof'), 'options': options,
            'scope': ('functional identities/completion only; R04 CSV/clock/timing held'
                      if run.applications == 100 else
                      'one-pod-only; no R04-100/CSV/scientific timing acceptance')}))
        status = 'launch_failed'
        run.nodes()
        if run.applications == 100:
            run.capacity()
        run.collector()
        run.command(run.worker, ('sudo', '-n', 'crictl', 'pull', run.reference), timeout=120)
        inspected = json.loads(run.command(run.worker,
            ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', run.reference)))
        check_cri_image(inspected, run.reference, run.config_digest)
        images = ({'role': 'worker', 'vm_id': run.worker.vm_id,
                   'source_ref': declarations['worker'].source_ref,
                   'manifest_digest': image.identity.manifest_digest,
                   'config_digest': image.identity.config_digest,
                   'staged_ref': image.immutable_ref,
                   'observed_image_id': inspected['status']['id']},)
        placements = ({'role': 'worker', 'vm_id': run.worker.vm_id,
                       'guest_name': run.worker.name,
                       'runtime_node': shared._hostname(run.worker)},)
        run.execute(warmup=True)
        run.cleanup()
        status = 'execution_failed'
        capture = timing_inputs.Capture(run, software, phase, staged, forwards) \
            if run.applications == 100 else None
        producer = None
        if software.config.get('resource_metrics', {}).get('r04_selection_capture'):
            producer = resource_producer.Capture(run, lambda: metrics_producer.bind_image(
                experiment, plan, staged, forwards, capture_option='r04_selection_capture'))
        primary = None
        try:
            if producer is not None:
                producer.observe('before')
            if capture is not None:
                time.sleep(capture.resources.start_clock_window())
                capture.resources.begin()
                capture.begin()
                if 'clock_witness_sha256' in options:
                    trace.require(timing_inputs.successor_source(run.node_artifact),
                                  'Private Kata hundred-Pod successor source is unverified')
            else:
                time.sleep(10)
            run.execute(warmup=False)
            run.nodes()
        except BaseException as error:
            primary = error
            raise
        finally:
            if capture is not None:
                interrupted = primary is not None and not isinstance(primary, Exception)
                try:
                    try:
                        if capture.started:
                            capture.finish()
                        else:
                            capture.resources.finish()
                    finally:
                        capture.resources.finish_clock_window()
                except BaseException as error:
                    interrupted = interrupted or not isinstance(error, Exception)
                    if primary is None:
                        raise
                    primary.add_note('R04 raw timing collection: '+str(error))
                finally:
                    if producer is not None:
                        try:
                            if not interrupted:
                                producer.observe('after')
                        finally:
                            try:
                                producer.finish()
                            except OSError:
                                logging.exception('R04 producer receipt could not be retained')
        run.cleanup()
        cleanup = 'succeeded'
        status = 'missing_required_data'
        run.traces()
        status = 'succeeded'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
    finally:
        if run is not None and cleanup != 'succeeded':
            try:
                run.cleanup()
                cleanup = 'succeeded'
            except BaseException as error:
                cleanup, cleanup_detail = 'failed', str(error)
    count = options['applications_per_worker']
    completed = run is not None and 'measured.completed.json' in run.artifacts
    metrics = {'runtime.bound_sandboxes': float(len(run.proofs) if count == 100 and run else
                                               run is not None and run.proof is not None),
               'trace.current_anchors': float(run.trace_count if run is not None else 0)}
    if count == 100:
        metrics['kubernetes.observed_peak_running'] = float(run.peak_running if run else 0)
    evidence = execution.BenchmarkExecution('empty_kata', options, result_roles(options),
        dict(run.artifacts) if run else {}, images, placements,
        {'applications.requested': count, 'applications.completed': count if completed else 0},
        metrics,
        status, detail, cleanup, cleanup_detail)
    if cause is not None or cleanup != 'succeeded':
        raise execution.BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Use the established portable result and deployment teardown receipt."""
    evidence = completion.benchmark
    if isinstance(completion.primary_failure, execution.BenchmarkFailure):
        evidence = completion.primary_failure.evidence
    options = evidence.resolved_inputs if isinstance(evidence, execution.BenchmarkExecution) else {}
    return execution.publish_completion(completion, procedure_id='empty_kata',
        expected_artifact_roles=result_roles(options),
        missing_detail='Kata functional proof is missing',
        label='Kata functional development proof')


RUNTIME = BenchmarkRuntime('empty_kata', preflight, run_benchmark, finalize_result)
