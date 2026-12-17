"""Normal-CLI collection for the finite kubecontrol R03 call_1 trace.

Raw functional collection preserves its current UID/source joins. Versioned native
clock handshakes supply conservative causal bounds. Missing coverage or overlapping
cross-domain intervals keep timing held.
"""

# Concrete siblings share the existing transport/image and UID primitives only.
# pylint: disable=protected-access

import base64
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import shlex
import time

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import verified_image_ref
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.empty.descriptor import OPTIONS, _resolve_options
from modules.benchmarks.empty import trace
from modules.benchmarks.empty import clock
from modules.benchmarks.image_classification import runtime as shared
from modules.infrastructure.qemu.runtime import Deployment
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import BenchmarkRuntime
from modules.software.kubecontrol import runtime as kubecontrol
from modules.software.kubecontrol.node_artifact import verify_node_artifact, NodeArtifact
from modules.software.kubernetes.runtime_assets import check_cri_image, static_mirror_native_uid
from modules.benchmarks.empty import analysis
from resource_manager.owned_plan import ModuleInvocation

_CID = re.compile(r'[0-9a-f]{64}')
_NAME = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,251}[a-z0-9])?')
_ROLES = ('apiserver', 'controller-manager', 'scheduler', 'proxy')
_FILES = ('controller-manager.log', 'scheduler.log', 'kubelet.log', 'application.log',
          'manifest.json', 'proof.json', 'annotated.json', 'timings.csv')
_APPLY = '''import json,os,pathlib,time
print(json.dumps({'wall_ns':time.time_ns(),
                  'boot_id':pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()}),
      flush=True)
os.execv('/usr/bin/kubectl',['/usr/bin/kubectl','--namespace=default','--request-timeout=10s',
                           'apply','-f','-','-o','json'])
'''


def planned_scope(experiment, plan):
    """Admit only exact fresh R03 resources, inputs and owned invocation before effects."""
    benchmark = experiment.benchmark
    trace.require(benchmark is not None and benchmark.descriptor.name == 'empty'
                  and 'benchmark' in plan.targets and plan.targets == experiment.run.targets,
                  'Expected selected R03 empty benchmark')
    _resolve_options(benchmark.config, 'empty', 'config')
    trace.require(experiment.provider.descriptor.name == 'qemu'
                  and experiment.provider.config.get('cpu_pin') is True
                  and not experiment.provider.config.get('netperf', False)
                  and not experiment.infrastructure.network.emulation
                  and experiment.run.required_prior_phase is None
                  and not experiment.run.prepare_for_resume, 'R03 requires fresh pinned QEMU')
    resources = experiment.infrastructure.resources
    trace.require(len(resources) == 2 and all(
        vm.tier == 'cloud' and vm.spec.cores == 8 and vm.spec.memory_gb == 32
        and vm.spec.cpu_quota == 1 for vm in resources), 'R03 requires two 8-core/32-GiB guests')
    controller, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'controller')
    worker, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'worker')
    assigned = {controller, worker}
    software, = experiment.software
    trace.require(software.descriptor.name == 'kubecontrol'
                  and set(software.assigned_vm_ids) == assigned
                  and set(benchmark.assigned_vm_ids) == assigned
                  and software.config['kube_version'] == 'v1.27.0'
                  and software.config['kube_deployment'] == 'call'
                  and software.config['cache_worker'] is True,
                  'R03 requires exact kubecontrol call/cache assignments')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    entry, = phase.actions
    trace.require(entry.owner.kind == ModuleKind.BENCHMARK and entry.owner.id == benchmark.id
                  and entry.owner_type == 'empty' and isinstance(entry.action, ModuleInvocation)
                  and entry.action.participant_capability is None
                  and set(entry.action.vm_ids) == assigned, 'Unexpected R03 invocation')
    binding, = (binding for binding in experiment.capability_bindings
                if binding.consumer == entry.owner
                and binding.capability == 'orchestrator.kubernetes')
    trace.require(len(binding.providers) == 1 and binding.providers[0].kind == ModuleKind.SOFTWARE
                  and binding.providers[0].id == software.id, 'Unexpected R03 capability provider')
    owner = 'benchmark.stage:'+benchmark.id
    image, = phase.images
    pin = benchmark.config['image_pins']['worker']
    trace.require(image.owner == owner and image.role == 'worker'
                  and image.target_vm_ids == (worker,) and image.platform == 'linux/amd64'
                  and image.source_ref == pin['source_ref']
                  and image.expected_config_digest == pin['config_digest'],
                  'Unexpected R03 image binding')
    software_phase, = (phase for phase in plan.phases if phase.phase == 'software')
    trace.require(len(software_phase.images) == 9, 'Expected nine kubecontrol/Flannel images')
    return owner, controller, worker, software, {'worker': image}


def preflight(prepared):
    """Pure configuration/plan admission; no file reads or guest commands."""
    planned_scope(prepared.experiment, prepared.plan)


def software_images(phase, selection, staged, forwards):
    """Bind instrumented software against its actual phase, without phase impersonation."""
    owner = 'software.module:'+selection.id
    declarations = {image.role: image for image in phase.images if image.owner == owner
                    and image.role.removeprefix('kube-') in _ROLES}
    trace.require(len(declarations) == 4, 'Missing selected instrumented software images')
    refs = {image.local_name: image.immutable_ref for image in staged}
    result = {}
    for role, declaration in declarations.items():
        reference = verified_image_ref(phase.images, refs, forwards.registry.guest_authority,
                                       owner, role,
                                       mapped_repository=forwards.registry.destination(declaration))
        matches = [image for image in staged if (owner, role) in image.bindings]
        trace.require(len(matches) == 1, 'Missing/duplicate staged software identity')
        image, = matches
        pin = selection.config['image_pins'][role]
        trace.require(declaration.source_ref == pin['source_ref']
                      and declaration.expected_config_digest == pin['config_digest']
                      and image.local_name == declaration.local_name
                      and image.immutable_ref == reference
                      and image.identity.manifest_digest == declaration.source_manifest_digest
                      and image.identity.config_digest == declaration.expected_config_digest
                      and image.identity.platform == declaration.platform == 'linux/amd64',
                      'Unexpected staged instrumented software identity')
        result[role.removeprefix('kube-')] = (declaration, image)
    return result


def job(name, labels, worker, reference):
    """One scheduler-managed cached empty Job; no nodeName or cache warm-up Job."""
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
            'metadata': {'name': name, 'namespace': 'default', 'labels': labels},
            'spec': {'backoffLimit': 0, 'completions': 1, 'parallelism': 1,
                     'activeDeadlineSeconds': 180,
                     'template': {'metadata': {'labels': labels}, 'spec': {
                         'restartPolicy': 'Never',
                         'affinity': {'nodeAffinity': {
                             'requiredDuringSchedulingIgnoredDuringExecution': {
                                 'nodeSelectorTerms': [{'matchFields': [{
                                     'key': 'metadata.name', 'operator': 'In',
                                     'values': [worker]}]}]}}},
                         'containers': [{'name': 'empty', 'image': reference,
                                         'imagePullPolicy': 'Never',
                                         'resources': {
                                             'requests': {'cpu': '50m', 'memory': '500Mi'}},
                                         'env': [{'name': 'SLEEP_TIME', 'value': '30'}]}]}}}}


def owned_pod(pod, job_uid, labels, worker, reference, *, allow_pending=False):
    """Bind exact API owner UID, placement and workload, retaining attempt zero only."""
    metadata, spec = pod['metadata'], pod['spec']
    trace.require(shared._uid(metadata['uid']) and _NAME.fullmatch(metadata['name'])
                  and shared._matches_labels(metadata, labels)
                  and any(ref.get('kind') == 'Job' and ref.get('uid') == job_uid
                          and ref.get('controller') is True
                          for ref in metadata.get('ownerReferences', []))
                  and spec.get('nodeName') in ((None, worker) if allow_pending else (worker,))
                  and len(spec['containers']) == 1
                  and spec['containers'][0]['name'] == 'empty'
                  and spec['containers'][0]['image'] == reference,
                  'Pod is not the exact owned scheduled empty workload')
    trace.require(pod['status'].get('phase') != 'Failed', 'Current workload Pod failed')
    statuses = pod['status'].get('containerStatuses', [])
    if not statuses:
        trace.require(allow_pending and pod['status'].get('phase') == 'Pending',
                      'Missing current workload container status')
        return None
    status, = statuses
    trace.require(status['name'] == 'empty' and status['restartCount'] == 0,
                  'Workload container name/restart changed')
    if not status.get('containerID'):
        reason = status.get('state', {}).get('waiting', {}).get('reason')
        trace.require(allow_pending and pod['status'].get('phase') == 'Pending'
                      and reason in ('ContainerCreating', 'PodInitializing'),
                      'Current workload container failed to start')
        return None
    prefix, _, cid = status.get('containerID', '').partition('://')
    trace.require(status['name'] == 'empty' and status['restartCount'] == 0
                  and prefix == 'containerd' and _CID.fullmatch(cid),
                  'Expected initial current empty container')
    return cid


# pylint: disable-next=too-many-positional-arguments
def cri_identity(record, sandbox, pod, cid, reference, config_digest):
    """Require current inspect/inspectp identities, including sandbox and attempt zero."""
    status, info = record['status'], record['info']
    meta = pod['metadata']
    sandbox_id = info['sandboxID']
    expected_path = f"/var/log/pods/default_{meta['name']}_{meta['uid']}/empty/0.log"
    trace.require(status['id'] == cid and status['metadata'] == {'name': 'empty', 'attempt': 0}
                  and status['labels'].get('io.kubernetes.pod.uid') == meta['uid']
                  and status['logPath'] == expected_path
                  and status['imageRef'] in (reference, config_digest)
                  and _CID.fullmatch(sandbox_id), 'Current CRI container differs')
    inspected = sandbox['status']
    trace.require(inspected['id'] == sandbox_id
                  and inspected['metadata']['uid'] == meta['uid']
                  and inspected['metadata']['name'] == meta['name']
                  and inspected['metadata']['namespace'] == 'default'
                  and inspected['metadata']['attempt'] == 0, 'Current initial sandbox differs')
    return {'pod_uid': meta['uid'], 'container_id': 'containerd://'+cid,
            'container_name': 'empty', 'container_attempt': 0,
            'sandbox_id': sandbox_id, 'sandbox_attempt': 0,
            'container_inspect_sha256': analysis.sha(canonical_json(record)),
            'sandbox_inspect_sha256': analysis.sha(canonical_json(sandbox))}


def _component_pod_uids(pod, node, component):
    """Identify both the API Pod and the file-defined UID used by native CRI."""
    metadata = pod['metadata']
    api_uid = metadata['uid']
    trace.require(metadata['namespace'] == 'kube-system' and shared._uid(api_uid),
                  'Invalid system Pod API identity')
    if component == 'kube-proxy':
        return api_uid, api_uid
    node_name = node['metadata']['name']
    owners = metadata.get('ownerReferences', ())
    trace.require(len(owners) == 1 and metadata['name'] == component+'-'+node_name,
                  'Unexpected static Pod component or owner')
    owner, = owners
    trace.require(owner.get('kind') == 'Node' and owner.get('controller') is True
                  and owner.get('name') == node_name
                  and owner.get('uid') == node['metadata']['uid'], 'Static Pod owner differs')
    return api_uid, static_mirror_native_uid(metadata.get('annotations', {}))


@dataclass
# pylint: disable-next=too-many-public-methods
class _Run:  # pylint: disable=too-many-instance-attributes
    directory: Path
    deployment: Deployment
    forwards: RegistryForwards
    controller: GuestBinding
    worker: GuestBinding
    images: dict
    software_images: dict
    artifact: NodeArtifact
    artifacts: dict = field(default_factory=dict)
    job_uid: str | None = None
    attempted: bool = False
    pod: dict | None = None
    nodes: dict = field(default_factory=dict)
    components: dict = field(default_factory=dict)
    processes: dict = field(default_factory=dict)
    streams: dict = field(default_factory=dict)
    app: dict | None = None
    origin: dict | None = None
    cursor: str | None = None
    observed_images: list = field(default_factory=list)
    placements: list = field(default_factory=list)
    command_index: int = 0
    clock_window: clock.Window | None = None
    clock_start: dict | None = None
    clock_holds: list = field(default_factory=list)
    clock_start_attempts: int = 0

    @property
    def root(self):
        """Private owned evidence directory."""
        return self.directory/'benchmark'

    @property
    def name(self):
        """Unique workload name for this admitted invocation."""
        return 'columbo-'+self.directory.name

    @property
    def labels(self):
        """Ownership labels used in selection and cleanup."""
        return {'continuum.io/run': self.directory.name, 'continuum.io/benchmark': 'columbo-r03'}

    @property
    def reference(self):
        """Verified immutable workload reference."""
        return self.images['worker'][1].immutable_ref

    @property
    def expected_job(self):
        """The exact scheduler-managed workload request."""
        return job(self.name, self.labels, shared._hostname(self.worker), self.reference)

    def save(self, name, raw):
        """Persist each receipt before interpretation; never overwrite native observations."""
        trace.require(name not in self.artifacts, 'duplicate receipt '+name)
        (self.root/name).write_bytes(raw)
        self.artifacts[name] = 'benchmark/'+name
        return raw

    def command(self, guest, args, *, payload=None, timeout=30, receipt=None):
        """Use existing bounded capture and pinned SSH, retaining requested raw streams."""
        self.command_index += 1
        trace.require(self.command_index <= 1024, 'R03 finite command count exceeded')
        receipt = receipt or f'command.{self.command_index:04d}'
        if payload is not None:
            self.save(receipt+'.stdin', payload)
        argv = ['/usr/bin/ssh', *scoped_ssh_options(self.deployment.known_hosts), '-T', '-i',
                str(self.deployment.ssh_key), '--',
                f'{guest_login_name(guest.name)}@{guest.ip}', shlex.join(args)]
        try:
            status, output, error = execution.capture(argv, payload, timeout)
        except execution.CaptureFailure as exc:
            self.save(receipt, exc.stdout)
            self.save(receipt+'.stderr', exc.stderr)
            raise
        with (self.root/'commands.jsonl').open('ab') as stream:
            stream.write(canonical_json({'vm_id': guest.vm_id, 'command': list(args[:3]),
                                         'receipt': receipt,
                                         'status': status,
                                         'stderr': error[:4096].decode(errors='replace')})+b'\n')
        self.artifacts['commands.jsonl'] = 'benchmark/commands.jsonl'
        self.save(receipt, output)
        self.save(receipt+'.stderr', error)
        trace.require(status == 0, f'VM {guest.vm_id}: {args[:3]} exited {status}')
        if error:
            if args == ('python3', '-c', _APPLY):
                accepted = kubecontrol.accept_kubectl_apply_stderr(error, self.name)
            else:
                accepted = (args[0] == '/usr/bin/kubectl'
                            and kubecontrol.accept_kubectl_trace_stderr(error))
            trace.require(accepted,
                          f'VM {guest.vm_id}: unexpected stderr from {args[:3]}')
        return output

    def native(self, guest, request, receipt, *, timeout=30):
        """Execute only the fixed domain-specific stdlib observation helper."""
        return json.loads(self.command(guest, ('sudo', '-n', 'python3', '-c', trace.NATIVE),
                                       payload=canonical_json(request), receipt=receipt,
                                       timeout=timeout))

    def kube(self, *args, payload=None, receipt=None):
        """Issue a finite API command through the admitted controller."""
        return self.command(self.controller, ('/usr/bin/kubectl', '--namespace=default',
                                              '--request-timeout=10s', *args),
                            payload=payload, receipt=receipt)

    def node(self, guest):
        """Look up the observed Node corresponding to a bound guest."""
        return self.nodes[guest.vm_id]

    def process(self, component, guest, pid, *, cid=None, expected=None, suffix='before'):
        """Observe native process identity and reject changes across the trace window."""
        raw = self.native(guest, {'action': 'process', 'pid': pid}, component+'.process.'+suffix)
        identity = trace.process_identity(
            raw, boot=self.node(guest)['status']['nodeInfo']['bootID'],
            executable_sha256=expected, container_id=cid)
        if suffix == 'after':
            trace.require(identity == self.processes[component], component+' process changed')
        else:
            self.processes[component] = identity

    def read_log(self, component, guest, path, suffix, *, timeout=None):
        """Read a bounded regular unrotated CRI file through its owned native path."""
        options = {} if timeout is None else {'timeout': timeout}
        row = self.native(guest, {'action': 'log', 'path': path},
                          component+'.log.'+suffix+'.json', **options)
        trace.require(row['boot_id'] == self.node(guest)['status']['nodeInfo']['bootID'],
                      'log boot changed')
        raw = base64.b64decode(row['data'], validate=True)
        trace.require(len(raw) == row['bytes'] <= trace.RAW_CAP
                      and analysis.sha(raw) == row['sha256'], 'incomplete native log receipt')
        return row, raw

    def stream(self, component, guest, name, source):
        """Associate one retained stream with its observed node, boot and source."""
        node = self.node(guest)
        self.streams[component] = {'path': name, 'node_uid': node['metadata']['uid'],
                                   'boot_id': node['status']['nodeInfo']['bootID'],
                                   'clock_id': 'node-'+str(guest.vm_id), 'source_sha256': source}

    def inspect(self, guest, cid, receipt):
        """Preserve an exact native CRI inspect before decoding it."""
        args = ('sudo', '-n', '/usr/bin/crictl', 'inspect', '-o', 'json', cid)
        return json.loads(self.command(guest, args, receipt=receipt))

    def ready_nodes(self, suffix):
        """Prove both Ready Node identities and continuity across collection."""
        raw = self.kube('get', 'nodes', '-o', 'json', receipt='nodes.'+suffix+'.json')
        nodes = json.loads(raw)['items']
        trace.require(len(nodes) == 2, 'R03 cluster must contain exactly two Nodes')
        for guest in (self.controller, self.worker):
            node, = (item for item in nodes if item['metadata']['name'] == shared._hostname(guest))
            trace.require(shared._uid(node['metadata']['uid'])
                          and [a['address'] for a in node['status']['addresses']
                               if a['type'] == 'InternalIP'] == [guest.ip]
                          and any(c['type'] == 'Ready' and c['status'] == 'True'
                                  for c in node['status']['conditions']), 'Node not Ready/bound')
            if suffix == 'after':
                before = self.node(guest)
                trace.require(node['metadata']['uid'] == before['metadata']['uid']
                              and node['status']['nodeInfo']['bootID']
                              == before['status']['nodeInfo']['bootID'], 'Node/boot changed')
            else:
                self.nodes[guest.vm_id] = node

    def installed(self):
        """Read back all six installed node binaries against the admitted archive."""
        names = tuple(sorted(self.artifact.member_hashes))
        for guest in (self.controller, self.worker):
            raw = self.command(guest, ('sha256sum', *(f'/usr/bin/{name}' for name in names)),
                               receipt=f'node.{guest.vm_id}.binaries')
            expected = ''.join(f'{self.artifact.member_hashes[name]}  /usr/bin/{name}\n'
                               for name in names).encode()
            trace.require(raw == expected, 'Installed node binary differs from pinned archive')

    def control_plane(self, suffix, only_role=None):
        """Bind all four selected component images and the two timing processes."""
        raw = self.kube('get', 'pods', '--namespace=kube-system', '-o', 'json',
                        receipt='system-pods.'+(only_role or 'all')+'.'+suffix+'.json')
        pods = json.loads(raw)['items']
        for role in (only_role,) if only_role else _ROLES:
            component = 'kube-'+role
            selected = [pod for pod in pods if component in (
                pod['metadata'].get('labels', {}).get('component'),
                pod['metadata'].get('labels', {}).get('k8s-app'))]
            expected_guests = ((self.controller, self.worker) if role == 'proxy'
                               else (self.controller,))
            trace.require(len(selected) == len(expected_guests), 'Unexpected '+component+' Pods')
            declaration, staged = self.software_images[role]
            for guest in expected_guests:
                pod, = (pod for pod in selected if pod['spec'].get('nodeName')
                         == shared._hostname(guest))
                status, = pod['status']['containerStatuses']
                prefix, _, cid = status['containerID'].partition('://')
                trace.require(prefix == 'containerd' and _CID.fullmatch(cid)
                              and status['restartCount'] == 0 and status.get('ready') is True
                              and len(pod['spec']['containers']) == 1
                              and pod['spec']['containers'][0]['image']
                              == (self.forwards.registry.guest_authority + '/'
                                  + self.forwards.registry.destination(declaration)),
                              'Unpinned/restarted '+component)
                tag = role+'.'+str(guest.vm_id)
                api_uid, native_uid = _component_pod_uids(pod, self.node(guest), component)
                record = self.inspect(guest, cid, tag+'.inspect.'+suffix+'.json')
                observed = record['status']
                trace.require(observed['id'] == cid
                              and observed['labels']['io.kubernetes.pod.uid'] == native_uid
                              and observed['metadata']['attempt'] == 0
                              and observed['imageRef'] in (staged.immutable_ref,
                                                           staged.identity.config_digest),
                              'CRI component identity differs')
                identity = (api_uid, cid, record['info']['pid'], observed['logPath'], native_uid)
                if suffix == 'after':
                    trace.require(identity == self.components[tag]['identity'],
                                  'Component identity changed')
                else:
                    self.components[tag] = {'identity': identity, 'guest': guest}
                if role in ('controller-manager', 'scheduler'):
                    self.process(role, guest, record['info']['pid'], cid='containerd://'+cid,
                                 suffix=suffix)
                    if suffix == 'before':
                        log, contents = self.read_log(role, guest, observed['logPath'], suffix)
                        self.components[tag]['log'] = log
                        self.components[tag]['prefix'] = contents
                if suffix == 'before':
                    self.observed_images.append({
                        'role': role, 'vm_id': guest.vm_id, 'source_ref': declaration.source_ref,
                        'staged_ref': staged.immutable_ref,
                        'manifest_digest': staged.identity.manifest_digest,
                        'config_digest': staged.identity.config_digest,
                        'observed_image_id': observed['imageRef']})
                    self.placements.append({'role': role, 'vm_id': guest.vm_id,
                                             'guest_name': guest.name,
                                             'runtime_node': shared._hostname(guest)})

    def prepare(self):
        """Verify identities and cache the pinned workload before the apply origin."""
        self.forwards.assert_live()
        self.ready_nodes('before')
        self.installed()
        self.control_plane('before')
        raw = self.command(self.worker, ('systemctl', 'show', 'kubelet', '--property=MainPID',
                                         '--value'), receipt='kubelet.pid')
        pid = int(raw)
        self.components['kubelet'] = {'pid': pid}
        self.process('kubelet', self.worker, pid, expected=self.artifact.member_hashes['kubelet'])
        raw = self.command(self.worker, ('sudo', '-n', 'journalctl', '-u', 'kubelet', '-n', '1',
                                         '--show-cursor', '--no-pager', '-o', 'json'),
                           receipt='kubelet.cursor')
        cursors = re.findall(rb'^-- cursor: (\S+)$', raw, re.MULTILINE)
        trace.require(len(cursors) == 1, 'Missing exact kubelet journal cursor')
        self.cursor = cursors[0].decode('ascii')
        # cache_worker=True is an image pull/readback, never an unobserved warm-up workload.
        self.command(self.worker, ('sudo', '-n', '/usr/bin/crictl', 'pull', self.reference),
                     receipt='cache.pull')
        raw = self.command(self.worker, ('sudo', '-n', '/usr/bin/crictl', 'inspecti', '-o', 'json',
                                         self.reference), receipt='cache.image.json')
        declaration, staged = self.images['worker']
        record = json.loads(raw)
        check_cri_image(record, self.reference, staged.identity.config_digest)
        self.observed_images.append({'role': 'worker', 'vm_id': self.worker.vm_id,
                                     'source_ref': declaration.source_ref,
                                     'staged_ref': self.reference,
                                     'manifest_digest': staged.identity.manifest_digest,
                                     'config_digest': staged.identity.config_digest,
                                     'observed_image_id': record['status']['id']})
        self.placements.append({'role': 'worker', 'vm_id': self.worker.vm_id,
                                 'guest_name': self.worker.name,
                                 'runtime_node': shared._hostname(self.worker)})

    def check_job(self, record):
        """Accept API defaults while rejecting changed ownership or executable policy."""
        metadata = record['metadata']
        trace.require(metadata['name'] == self.name and shared._uid(metadata['uid'])
                      and shared._matches_labels(metadata, self.labels)
                      and self.job_uid in (None, metadata['uid'])
                      and all(record['spec'].get(key) == value
                              for key, value in self.expected_job['spec'].items()
                              if key != 'template')
                      and not record['spec']['template']['spec'].get('nodeName'),
                      'Refusing unproved Job identity/spec')
        actual = record['spec']['template']['spec']
        wanted = self.expected_job['spec']['template']['spec']
        trace.require(actual['affinity'] == wanted['affinity']
                      and actual['restartPolicy'] == 'Never'
                      and not actual.get('initContainers') and not actual.get('volumes')
                      and len(actual['containers']) == 1, 'Job scheduling/workload changed')
        container, = actual['containers']
        trace.require(not any(container.get(key) for key in ('command', 'args', 'envFrom',
                                                            'volumeMounts', 'lifecycle'))
                      and all(container.get(key) == value
                              for key, value in wanted['containers'][0].items()),
                      'Job container changed')
        return record

    def get_job(self):
        """Retrieve only this invocation's Job, checking its exact UID and request."""
        raw = self.kube('get', 'job', self.name, '--ignore-not-found', '-o', 'json')
        return self.check_job(json.loads(raw)) if raw.strip() else None

    def pods(self):
        """Retrieve all Pods with this invocation's ownership labels."""
        selector = ','.join(key+'='+value for key, value in sorted(self.labels.items()))
        return json.loads(self.kube('get', 'pods', '-l', selector, '-o', 'json'))['items']

    def execute(self):
        """Watch the finite event window without interrupting a launched workload on timing loss."""
        self.clock_window = clock.Window(self.deployment,
            ((guest, self.node(guest)) for guest in (self.controller, self.worker)),
            self.directory.name, self.save)
        primary = None
        try:
            self.clock_window.start()
            self._execute_workload()
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                self.clock_window.finish()
            except Exception as error:
                self.clock_holds.append('clock finalization: '+type(error).__name__+': '+str(error))
                if primary is not None:
                    primary.add_note(self.clock_holds[-1])
            except BaseException as error:
                if primary is None:
                    raise
                primary.add_note('clock finalization: '+type(error).__name__)

    def clock_application_start(self, deadline):
        """Confirm the actual owned CRI Start before requesting the final samples."""
        if self.clock_window.closed:
            return
        self.clock_start_attempts += 1
        try:
            remaining = deadline-time.monotonic()
            trace.require(remaining > 0, 'current CRI Start capture deadline exhausted')
            before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            suffix = 'clock-start-'+str(self.clock_start_attempts)
            _read, raw = self.read_log('application', self.worker, self.app['path'], suffix,
                                      timeout=min(30, remaining))
            after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            starts = [line for line in raw.decode().splitlines()
                      if 'Start the application' in line]
            if starts:
                trace.require(len(starts) == 1 and analysis.parse_event(starts[0])['event']
                              == 'application', 'Current CRI Start is ambiguous')
                name = 'application.'+suffix+'.cri'
                self.save(name, raw)
                self.clock_start = {'log': trace.pin(name, raw),
                    'read': trace.pin('application.log.'+suffix+'.json',
                        (self.root/('application.log.'+suffix+'.json')).read_bytes()),
                    'owner_before_ns': before, 'owner_after_ns': after}
                self.clock_window.finish()
            elif self.clock_start_attempts >= 8:
                raise ValueError('finite current CRI Start capture exhausted')
        except Exception as error:
            self.clock_holds.append('clock Start: '+type(error).__name__+': '+str(error))
            try:
                self.clock_window.finish()
            except Exception as secondary:
                self.clock_holds.append('clock stop: '+type(secondary).__name__+': '+str(secondary))

    def _execute_workload(self):
        """Apply once, bind the initial running container, and await finite completion."""
        trace.require(self.get_job() is None and not self.pods(), 'Workload already exists')
        self.save('job.request.json', canonical_json(self.expected_job))
        self.attempted = True
        raw = self.command(self.controller, ('python3', '-c', _APPLY),
                           payload=canonical_json(self.expected_job), receipt='apply.raw')
        origin, separator, body = raw.partition(b'\n')
        trace.require(separator, 'Missing apply origin')
        self.origin = json.loads(origin)
        self.save('origin.json', origin+b'\n')
        trace.require(self.origin['boot_id']
                      == self.node(self.controller)['status']['nodeInfo']['bootID'],
                      'Origin boot changed')
        created = json.loads(self.save('job.applied.json', body))
        self.check_job(created)
        self.job_uid = created['metadata']['uid']
        deadline = time.monotonic()+180
        while time.monotonic() < deadline:
            pods = self.pods()
            trace.require(len(pods) <= 1, 'Multiple current workload Pods')
            if pods:
                pod, = pods
                cid = owned_pod(pod, self.job_uid, self.labels,
                                shared._hostname(self.worker), self.reference, allow_pending=True)
                trace.require(self.pod is None or self.pod['metadata']['uid']
                              == pod['metadata']['uid'], 'Current Pod replaced')
                self.pod = pod
                if cid is not None:
                    trace.require(pod['spec'].get('nodeName') == shared._hostname(self.worker),
                                  'Running Pod is not on the assigned worker')
                    state = pod['status']['containerStatuses'][0]['state']
                    trace.require('running' in state or 'terminated' in state,
                                  'Current container is not running/terminated')
                    if self.app is None:
                        self.bind_application(cid)
                    trace.require(cid == self.app['cid'], 'Current container replaced')
                    self.clock_application_start(deadline)
                    if 'terminated' in state:
                        trace.require(state['terminated']['exitCode'] == 0, 'Empty workload failed')
                        completed = self.get_job()
                        trace.require(completed is not None, 'Current Job disappeared')
                        trace.require(not completed.get('status', {}).get('failed'),
                                      'Current Job has failed attempts')
                        if completed.get('status', {}).get('succeeded') == 1:
                            self.save('pod.completed.json', canonical_json(pod))
                            self.save('job.completed.json', canonical_json(completed))
                            return
            time.sleep(0.5)
        raise TimeoutError('Finite R03 workload did not complete')

    def bind_application(self, cid):
        """Tie the application process and raw path to current API/CRI identities."""
        self.save('pod.current.json', canonical_json(self.pod))
        record = self.inspect(self.worker, cid, 'application.inspect.before.json')
        sandbox_id = record['info']['sandboxID']
        trace.require(_CID.fullmatch(sandbox_id), 'Invalid sandbox ID')
        sandbox = json.loads(self.command(self.worker, ('sudo', '-n', '/usr/bin/crictl', 'inspectp',
                                                       '-o', 'json', sandbox_id),
                                          receipt='sandbox.inspect.before.json'))
        current = cri_identity(record, sandbox, self.pod, cid, self.reference,
                               self.images['worker'][1].identity.config_digest)
        current['container_inspect_sha256'] = analysis.sha(
            (self.root/'application.inspect.before.json').read_bytes())
        current['sandbox_inspect_sha256'] = analysis.sha(
            (self.root/'sandbox.inspect.before.json').read_bytes())
        self.app = {'cid': cid, 'current_cri': current, 'path': record['status']['logPath']}
        self.process('application', self.worker, record['info']['pid'], cid='containerd://'+cid)

    def collect(self):
        """Attempt all independent native collections before cleanup, preserving failures."""
        errors = list(self.clock_holds)
        actions = [('nodes', lambda: self.ready_nodes('after'))]
        actions.extend((role+' raw', lambda role=role: self.collect_component_log(role))
                       for role in ('controller-manager', 'scheduler')
                       if role+'.'+str(self.controller.vm_id) in self.components)
        actions.extend((role, lambda role=role: self.control_plane('after', role))
                       for role in _ROLES)
        if self.cursor:
            actions.append(('kubelet', self.collect_kubelet))
        if self.app:
            actions.append(('application', self.collect_application))
        for label, action in actions:
            try:
                action()
            except Exception as error:  # Native collection failure must not skip another source.
                errors.append(label+': '+str(error))
        self.save('collection.json', canonical_json({
            'errors': errors, 'complete': set(self.streams) == set(trace.COMPONENTS)}))
        return errors

    def collect_component_log(self, role):
        """Preserve the previously owned path even when later identity checks fail."""
        before = self.components[role+'.'+str(self.controller.vm_id)]
        guest = before['guest']
        row, raw = self.read_log(role, guest, before['identity'][3], 'after')
        self.save(role+'.cri', raw)
        messages = trace.cri_messages(raw)
        self.save(role+'.log', messages)
        self.stream(role, guest, role+'.log',
                    self.software_images[role][1].identity.manifest_digest[7:])
        projection = {'input': trace.pin(role+'.cri', raw),
                      'output': trace.pin(role+'.log', messages),
                      'operation': 'exact payload of complete native CRI F records',
                      'line_mapping': 'identical one-based line numbers'}
        self.save(role+'.projection.json', canonical_json(projection))
        self.streams[role]['projection'] = projection
        trace.require((row['device'], row['inode'])
                      == (before['log']['device'], before['log']['inode'])
                      and raw.startswith(before['prefix']), 'Component log rotated/truncated')

    def collect_kubelet(self, *, native_cap=trace.RAW_CAP):
        """Require the exact retained cursor before projecting native journal MESSAGEs."""
        pid = self.components['kubelet']['pid']
        raw = self.command(self.worker, ('sudo', '-n', 'journalctl', '-u', 'kubelet',
                                         '--cursor='+self.cursor, '--no-pager', '-o', 'json'),
                           receipt='kubelet.journal.jsonl')
        trace.require(len(raw) <= native_cap, 'native journal byte cap')
        lines = raw.splitlines(keepends=True)
        trace.require(lines and analysis.decode(lines[0])['__CURSOR'] == self.cursor,
                      'Exact kubelet journal boundary no longer available')
        messages = trace.journal_messages(b''.join(lines[1:]),
                                          self.processes['kubelet']['boot_id'], pid,
                                          native_cap=native_cap)
        trace.require(len(messages) <= trace.RAW_CAP, 'journal projection byte cap')
        self.save('kubelet.log', messages)
        self.stream('kubelet', self.worker, 'kubelet.log', self.artifact.member_hashes['kubelet'])
        self.streams['kubelet']['projection'] = {
            'native_file': 'kubelet.journal.jsonl', 'native_sha256': analysis.sha(raw),
            'operation': 'exact JSON MESSAGE fields after the retained first cursor record'}
        self.process('kubelet', self.worker, pid, expected=self.artifact.member_hashes['kubelet'],
                     suffix='after')

    def collect_application(self):
        """Preserve application bytes before rechecking current CRI continuity."""
        cid = self.app['cid']
        _row, raw = self.read_log('application', self.worker, self.app['path'], 'after')
        self.save('application.log', raw)
        self.stream('application', self.worker, 'application.log',
                    self.images['worker'][1].identity.manifest_digest[7:])
        record = self.inspect(self.worker, cid, 'application.inspect.after.json')
        args = ('sudo', '-n', '/usr/bin/crictl', 'inspectp', '-o', 'json',
                self.app['current_cri']['sandbox_id'])
        sandbox = json.loads(self.command(self.worker, args, receipt='sandbox.inspect.after.json'))
        observed = cri_identity(record, sandbox, self.pod, cid, self.reference,
                                self.images['worker'][1].identity.config_digest)
        trace.require(observed == self.app['current_cri'] or all(
            value == self.app['current_cri'][key] for key, value in observed.items()
            if key not in ('container_inspect_sha256', 'sandbox_inspect_sha256')),
            'Current application CRI identity changed')

    def annotate(self):
        """Retain raw correlation and explicit clock/collection holds before cleanup."""
        meta = self.pod['metadata'] if self.pod else {}
        result = trace.assemble(
            self.root, run_id=self.directory.name, source=self.artifact.source,
            current={'namespace': 'default', 'job': self.name, 'job_uid': self.job_uid,
                     'pod': meta.get('name'), 'pod_uid': meta.get('uid'),
                     'owner_job_uid': self.job_uid,
                     'container_id': 'containerd://'+self.app['cid'] if self.app else None,
                     'attempt_id': None},
            current_cri=self.app['current_cri'] if self.app else {},
            origin={'timestamp_ns': self.origin['wall_ns'],
                    'clock_id': 'node-'+str(self.controller.vm_id)} if self.origin else {},
            streams=self.streams, processes=self.processes,
            clock_files=self.clock_window.files if self.clock_window is not None else None,
            clock_start=self.clock_start)
        for name in _FILES:
            if (self.root/name).is_file():
                self.artifacts[name] = 'benchmark/'+name
        if 'collection.json' in self.artifacts:
            collection = json.loads((self.root/'collection.json').read_bytes())
            result['native_collection_holds'] = collection['errors']
            if collection['errors']:
                result['analysis_complete'] = False
            (self.root/'annotated.json').write_bytes(analysis.encode(result))
        logging.info('CLOUD OUTPUT\n%s', (self.root/'timings.csv').read_text(encoding='utf-8'))
        logging.info('Columbo R03 timing holds: %s', result['holds'])
        return result

    def cleanup(self):
        """Delete only the exact owned Job UID and verify its Pods disappear."""
        if not self.attempted:
            return
        trace.require(self.job_uid is not None, 'Cleanup uncertain after unconfirmed apply')
        record = self.get_job()
        if record is not None:
            uri = '/apis/batch/v1/namespaces/default/jobs/'+self.name
            self.kube('delete', '--raw', uri, '-f', '-',
                      payload=canonical_json(shared._delete_options(self.job_uid)))
        deadline = time.monotonic()+30
        while time.monotonic() < deadline:
            record, pods = self.get_job(), self.pods()
            if record is None and not pods:
                return
            for pod in pods:
                trace.require(shared._uid(pod['metadata']['uid'])
                              and shared._matches_labels(pod['metadata'], self.labels)
                              and any(ref.get('uid') == self.job_uid and ref.get('kind') == 'Job'
                                      and ref.get('controller') is True
                                      for ref in pod['metadata'].get('ownerReferences', [])),
                              'Refusing cleanup acknowledgement for foreign Pod')
            time.sleep(0.5)
        raise TimeoutError('Owned Job/Pods did not disappear')


def expected_roles(guests=()):
    """Required analysis products also remain explicit on early native failure."""
    roles = [*_FILES, 'collection.json', 'commands.jsonl', 'origin.json', 'apply.raw',
             'job.request.json', 'job.applied.json', 'job.completed.json',
             'pod.current.json', 'pod.completed.json', 'cache.pull', 'cache.image.json',
             'nodes.before.json', 'nodes.after.json', 'application.process.before',
             'application.inspect.before.json', 'application.inspect.after.json',
             'sandbox.inspect.before.json', 'sandbox.inspect.after.json',
             'application.log.after.json', 'kubelet.cursor', 'kubelet.journal.jsonl']
    for component in ('controller-manager', 'scheduler', 'kubelet'):
        roles.extend(component+'.process.'+suffix for suffix in ('before', 'after'))
    for component in ('controller-manager', 'scheduler'):
        roles.extend((component+'.cri', component+'.projection.json',
                      component+'.log.before.json', component+'.log.after.json'))
    if guests:
        controller, _worker = guests
        roles.extend(f'node.{guest.vm_id}.binaries' for guest in guests)
        for role in _ROLES:
            targets = guests if role == 'proxy' else (controller,)
            roles.extend(f'{role}.{guest.vm_id}.inspect.{suffix}.json'
                         for guest in targets for suffix in ('before', 'after'))
    return tuple(roles)


# Established dispatcher interface.
# pylint: disable-next=too-many-positional-arguments
def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Collect current native evidence, annotate before cleanup, and preserve strict holds."""
    # Explicit independent lifecycle stages retain their failure/cleanup state here.
    # pylint: disable=too-many-locals
    del runner
    run = None
    status, detail, cause = 'invalid_input', None, None
    cleanup, cleanup_detail = 'not_started', None
    counts, metrics = {}, {}
    try:
        directory = Path(directory)
        trace.require(re.fullmatch('[0-9a-f]{32}', directory.name),
                      'Expected fresh invocation token')
        owner, controller, worker, software, declarations = planned_scope(experiment, plan)
        guests, images = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                              owner, declarations)
        software_phase, = (phase for phase in plan.phases if phase.phase == 'software')
        bound_software = software_images(software_phase, software, staged, forwards)
        artifact = verify_node_artifact(software.config['node_artifact'])
        trace.require(artifact.source['patch_sha256'] == trace.PATCH_SHA256,
                      'R03 requires the corrected correlated instrumentation source')
        (directory/'benchmark').mkdir(mode=0o700)
        run = _Run(directory, deployment, forwards, guests[controller], guests[worker], images,
                   bound_software, artifact)
        status = 'launch_failed'
        run.prepare()
        status = 'execution_failed'
        run.execute()
        status = 'missing_required_data'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
    finally:
        if run is not None:
            secondary = []
            try:
                secondary.extend(run.collect())
                result = run.annotate()
                counts = {'trace.required_events': 6,
                          'trace.observed_events': len(result['events'])}
                metrics = {'trace.'+row['event']+'.offset_seconds': row['offset_seconds']
                           for row in result['timings']
                           if row['offset_seconds'] is not None}
                for row in result['timings']:
                    if 'elapsed_lower_ns' in row:
                        metrics['trace.'+row['event']+'.elapsed_lower_seconds'] = (
                            row['elapsed_lower_ns']/1000000000)
                        metrics['trace.'+row['event']+'.elapsed_upper_seconds'] = (
                            row['elapsed_upper_ns']/1000000000)
                if cause is None:
                    trace.require(not secondary and result['analysis_complete'],
                                  'R03 trace held: '+'; '.join([*secondary, *result['holds']]))
                    # Timing acceptance is replayed from the pinned proof operands.
                    status = 'succeeded'
            except Exception as error:
                if cause is None:
                    cause, detail = error, str(error)
                else:
                    secondary.append(str(error))
            finally:
                try:
                    run.cleanup()
                    cleanup = 'succeeded'
                except Exception as error:
                    cleanup, cleanup_detail = 'failed', str(error)
                try:
                    run.save('secondary.json', canonical_json({'errors': secondary}))
                except Exception as error:
                    cleanup_detail = '; '.join(filter(None, (cleanup_detail,
                                                             'secondary receipt: '+str(error))))
    required = expected_roles((run.controller, run.worker)) if run else expected_roles()
    evidence = execution.BenchmarkExecution(
        'empty', dict(OPTIONS), required,
        dict(run.artifacts) if run else {},
        tuple(run.observed_images) if run else (), tuple(run.placements) if run else (),
        counts, metrics, status, detail, cleanup, cleanup_detail)
    if cause is not None or cleanup != 'succeeded':
        raise execution.BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Publish held or successful R03 results with the standard portable contract."""
    return execution.publish_completion(
        completion, procedure_id='empty', expected_artifact_roles=expected_roles(),
        missing_detail='R03 current trace evidence is missing', label='Columbo R03')


RUNTIME = BenchmarkRuntime('empty', preflight, run_benchmark, finalize_result)
