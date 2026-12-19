"""Pinned CPU stress with worker placement, owned completion and scoped cleanup."""

# Concrete siblings share existing capture, image, UID and native identity primitives.
# pylint: disable=protected-access
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
import shlex
from threading import Lock
import time

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.analysis import decode
from modules.benchmarks.kubernetes_metrics import read_worker_metrics
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.wasm_memory import runtime as control
from modules.benchmarks.stress import kata as kata_cpu
from modules.benchmarks.stress import workload
from modules.benchmarks.stress.cpu import (
    WORKER_CPU, completion_timing, cpu_observation, worker_counters,
)
from modules.benchmarks.stress.descriptor import FILESYSTEMS, resolve_options, worker_ids
from modules.runtime_dispatch import BenchmarkRuntime
from modules.infrastructure.qemu.runtime import Deployment
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.software.kube_kata.storage import verify_snapshotters
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.software.kubernetes.runtime_assets import check_cri_image
from resource_manager.owned_plan import ModuleInvocation

ROLES = ('protocol.json', 'commands.jsonl', 'request.json', 'created.json', 'runtime-proof.json',
         'cpu-samples.json', 'completed.json', 'cleanup.json', 'warmup-request.json',
         'warmup-created.json', 'warmup-completed.json', 'warmup-runtime-proof.json',
         'warmup-cleanup.json', 'warmup-settled.json')
SOCKET = '/run/containerd/containerd.sock'
STRESS_SHA256 = '08059ca8b0a9530e7ffe2e69ae9b46409b5e7490416050b54f970a6393c37cfd'


def require(condition, message):
    """Refuse mismatches before adopting an object or claiming evidence."""
    if not condition:
        raise ValueError('stress: '+message)


def planned_scope(experiment, plan):
    """Check the selected stress group against its planned software and images."""
    selection = experiment.benchmark
    require(selection is not None and selection.descriptor.name == 'stress', 'wrong benchmark')
    resolve_options(selection.config, 'stress', 'config')
    provider = experiment.provider.config
    require(experiment.provider.descriptor.name == 'qemu' and provider.get('cpu_pin') is True
            and provider.get('delete_on_exit') is True and provider.get('guest_release') == '22.04'
            and not provider.get('netperf', False)
            and not provider.get('external_physical_machines')
            and not experiment.infrastructure.network.emulation
            and experiment.run.required_prior_phase is None
            and not experiment.run.prepare_for_resume,
            'requires fresh local pinned Jammy QEMU without emulation/netperf')
    resources = experiment.infrastructure.resources
    workers = worker_ids(selection, resources)
    require(len(resources) == 1+len(workers) and all(vm.tier == 'cloud' and vm.spec.cores == 2
            and vm.spec.memory_gb == 16 and vm.spec.cpu_quota == 1 for vm in resources),
            'requires a controller and workers with two cores and 16 GiB each')
    controller, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'controller')
    software, = experiment.software
    require(software.descriptor.name == 'kube_kata'
            and software.config['runtime'] == selection.config['runtime']
            and software.config['runtime_filesystem'] == FILESYSTEMS[selection.config['runtime']]
            and software.config['kube_version'] == 'v1.27.0'
            and software.config['kube_deployment'] == 'pod'
            and software.config['cache_worker'] is True
            and set(software.config.get('resource_metrics', {})) == {'kubelet_insecure_tls'}
            and 'pod_capacity' not in software.config and 'clock_witness' not in software.config
            and set(software.assigned_vm_ids) == set(selection.assigned_vm_ids)
            == {controller, *workers},
            'requires matching runtime and snapshotter with stock metrics')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    entry, = phase.actions
    require(plan.targets == experiment.run.targets and entry.owner.kind == ModuleKind.BENCHMARK
            and entry.owner.id == selection.id and entry.owner_type == 'stress'
            and isinstance(entry.action, ModuleInvocation)
            and entry.action.participant_capability is None
            and set(entry.action.vm_ids) == {controller, *workers}, 'invocation differs')
    declaration, = phase.images
    owner = 'benchmark.stage:'+selection.id
    pin = selection.config['image_pins']['worker']
    require(declaration.owner == owner and declaration.role == 'worker'
            and declaration.target_vm_ids == workers and declaration.platform == 'linux/amd64'
            and declaration.source_ref == pin['source_ref']
            and declaration.expected_config_digest == pin['config_digest'],
            'image ownership differs')
    return owner, controller, workers, {'worker': declaration}


def preflight(prepared):
    """Use the existing trusted benchmark dispatcher."""
    planned_scope(prepared.experiment, prepared.plan)


def protocol(options, worker_count):
    """Describe the exact two Jobs and common settings for execution and offline checks."""
    return {'options': options,
            'resources': 'absent requests/limits; baked CMD unchanged; TIMEOUT=60s',
            'preparation': 'pre-pull and one TIMEOUT=10 cache Pod per worker; delete; settle 10s',
            'producer_change': 'one Job, completions=parallelism=pods, backoffLimit=0',
            'pods_per_worker': options['pods']//worker_count,
            'scope': f"maintained {options['runtime']} development control; "
                     'no full R07/scientific claim'}


def cpu_series(samples):
    """Keep the interpretation limits with every aggregate, including partial runs."""
    return {'samples': samples,
            'scope': 'discrete Metrics API scrapes; no CPU/owner clock equivalence',
            'worker_cpu': 'whole guest /proc/stat ticks including background and sampling; '
                          'worker and owner CLOCK_MONOTONIC_RAW brackets'}


def _timeout(warmup):
    return '10' if warmup else '60s'


def job(name, labels, workers, reference, *, count, warmup=False, runtime='runc'):
    """Keep the baked command and distribute one parallel Job over only these nodes."""
    terms = [{'matchFields': [{'key': 'metadata.name', 'operator': 'In', 'values': [worker]}]}
             for worker in workers]
    spec = {
        'restartPolicy': 'Never',
        'affinity': {'nodeAffinity': {
            'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': terms}}},
        'containers': [{'name': 'empty', 'image': reference, 'imagePullPolicy': 'Never',
                        'env': [{'name': 'TIMEOUT', 'value': _timeout(warmup)}]}],
    }
    if runtime != 'runc':
        require(isinstance(runtime, str) and runtime in FILESYSTEMS, 'unsupported runtime')
        spec['runtimeClassName'] = runtime
    if len(workers) > 1:
        spec['topologySpreadConstraints'] = [{
            'maxSkew': 1, 'topologyKey': 'kubernetes.io/hostname',
            'whenUnsatisfiable': 'DoNotSchedule', 'labelSelector': {'matchLabels': labels}}]
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
        'metadata': {'name': name, 'namespace': 'default', 'labels': labels},
        'spec': {'parallelism': count, 'completions': count, 'backoffLimit': 0,
            'activeDeadlineSeconds': workload.JOB_DEADLINE_SECONDS,
            'template': {'metadata': {'labels': labels},
                                                        'spec': spec}}}


def job_complete(record, count):
    """Distinguish a count awaiting confirmation from a completed, failed or deleted Job."""
    require(record is not None and not record['metadata'].get('deletionTimestamp'),
            'Job disappeared or is terminating')
    status = record.get('status', {})
    active, succeeded, failed, ready = (
        status.get(key, 0) for key in ('active', 'succeeded', 'failed', 'ready'))
    require(all(isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= count
                for value in (active, succeeded, failed, ready)), 'invalid Job counts')
    uncounted = status.get('uncountedTerminatedPods', {})
    pending = uncounted.get('succeeded', [])
    require(isinstance(pending, list) and not uncounted.get('failed')
            and ready <= active and active+succeeded+len(pending) <= count,
            'failed or inconsistent Job accounting')
    conditions = status.get('conditions', [])
    require(isinstance(conditions, list)
            and len({row['type'] for row in conditions}) == len(conditions)
            and all(row['status'] in ('True', 'False', 'Unknown') for row in conditions),
            'invalid Job conditions')
    positive = [row['type'] for row in conditions if row['status'] == 'True']
    require(not failed and positive in ([], ['Complete']), 'Job failed or inconsistent')
    if not positive:
        return False
    require(succeeded == count, 'Job completion counts differ')
    return True


@dataclass
class _Run:  # pylint: disable=too-many-instance-attributes
    """One exact Job and its finite API/CRI/CPU observation window."""
    directory: Path
    deployment: Deployment
    controller: GuestBinding
    workers: tuple[GuestBinding, ...]
    reference: str
    config_digest: str
    total: int
    assigned: dict = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock, repr=False)
    command_limit: int = 1024
    byte_limit: int = 32*1024**2
    artifacts: dict = field(default_factory=dict)
    uid: str | None = None
    attempted: bool = False
    pod_uids: dict = field(default_factory=dict)
    exit_phases: dict = field(default_factory=dict)
    cri: dict = field(default_factory=dict)
    pending_cids: dict = field(default_factory=dict)
    processes: dict = field(default_factory=dict)
    kata: kata_cpu.KataRuntime | None = None
    routes: dict = field(default_factory=dict)
    shim_generations: dict = field(default_factory=dict)
    sandboxes: set = field(default_factory=set)
    nodes: dict = field(default_factory=dict)
    samples: list = field(default_factory=list)
    cpu_previous: dict = field(default_factory=dict)
    cpu_seen: set = field(default_factory=set)
    completed: int = 0
    observed_elapsed_ns: int | None = None
    serial: int = 0
    native_bytes: int = 0
    warming: bool = False
    deadline: float = field(default_factory=lambda: time.monotonic()+420)

    @property
    def name(self):
        """Names and labels are fresh invocation-owned selectors."""
        return ('stress-warmup-' if self.warming else 'stress-')+self.directory.name

    @property
    def labels(self):
        """Labels never substitute for current UID ownership."""
        return {'continuum.io/run': self.directory.name+('-warmup' if self.warming else ''),
                'continuum.io/procedure': 'stress'}

    @property
    def count(self):
        """Warm up once per worker before the configured measured Job."""
        return len(self.workers) if self.warming else self.total

    @property
    def per_worker(self):
        """The eligible shapes always divide evenly."""
        return self.count // len(self.workers)

    @property
    def hosts(self):
        """Resolve the Kubernetes node names of the bound workers."""
        return {shared._hostname(guest): guest for guest in self.workers}

    @property
    def runtime(self):
        """Keep the default runc route free of RuntimeClass injection."""
        return self.kata.runtime if self.kata is not None else 'runc'

    @property
    def request(self):
        """Return the single immutable admitted request."""
        return job(self.name, self.labels, self.hosts, self.reference,
                   count=self.count, warmup=self.warming, runtime=self.runtime)

    def save(self, name, raw):
        """Bound and retain original bytes before interpreting them."""
        if self.warming and name != 'cpu-samples.json':
            name = 'warmup-'+name
        with self.lock:
            require(name not in self.artifacts and len(raw) <= 2*1024**2
                    and self.native_bytes+len(raw) <= self.byte_limit, 'receipt byte cap')
            self.native_bytes += len(raw)
            path = self.directory/'benchmark'/name
            path.write_bytes(raw)
            path.chmod(0o600)
            self.artifacts[name] = 'benchmark/'+name
        return raw

    def command(self, guest, arguments, *, payload=None, timeout=30):
        """Use existing scoped SSH/capture and persist streams/RC before strict validation."""
        with self.lock:
            require(self.serial < self.command_limit and time.monotonic() < self.deadline,
                    'command budget')
            self.serial += 1
            name = f'command-{self.serial:04d}'
        if payload is not None:
            self.save(name+'.stdin', payload)
        argv = ['/usr/bin/ssh', *scoped_ssh_options(self.deployment.known_hosts), '-T', '-i',
            str(self.deployment.ssh_key), '--', guest_login_name(guest.name)+'@'+guest.ip,
            shlex.join(arguments)]
        try:
            code, output, error = execution.capture(argv, payload,
                min(timeout, self.deadline-time.monotonic()))
        except (execution.CaptureFailure, OSError) as failure:
            try:
                self._record_command(name, guest, arguments, None)
            except BaseException as secondary:
                failure.add_note('command persistence: '+str(secondary))
            for suffix in ('stdout', 'stderr'):
                raw = getattr(failure, suffix, None)
                if raw is not None:
                    try:
                        self.save(name+'.'+suffix, raw)
                    except BaseException as secondary:
                        failure.add_note('capture persistence: '+str(secondary))
            raise
        self._record_command(name, guest, arguments, code)
        self.save(name+'.stdout', output)
        self.save(name+'.stderr', error)
        require(code == 0, 'native command failed')
        if error:
            accepted = (accept_kubectl_trace_stderr(error) if guest == self.controller
                and arguments[0] == '/usr/bin/kubectl' else guest in self.workers
                and kata._ctr_registry_warnings(arguments, error))
            require(accepted, 'unexpected native stderr')
        return output

    def _record_command(self, name, guest, arguments, code):
        """Keep the request identity even if the SSH streams are incomplete."""
        row = {'receipt': ('warmup-' if self.warming else '')+name,
               'vm_id': guest.vm_id, 'argv': list(arguments), 'returncode': code}
        if code is None:
            row['capture_failed'] = True
        line = canonical_json(row)+b'\n'
        with self.lock:
            require(self.native_bytes+len(line) <= self.byte_limit, 'receipt byte cap')
            self.native_bytes += len(line)
            with (self.directory/'benchmark/commands.jsonl').open('ab') as stream:
                stream.write(line)
            self.artifacts['commands.jsonl'] = 'benchmark/commands.jsonl'

    def kube(self, *arguments, payload=None, timeout=30):
        """Use only the exact bound controller and namespace."""
        return self.command(self.controller, ('/usr/bin/kubectl', '--namespace=default',
            '--request-timeout=10s', *arguments), payload=payload, timeout=timeout)

    def check_job(self, record):
        """Validate the successful create reply before binding its UID."""
        metadata, wanted = record['metadata'], self.request
        require(shared._uid(metadata.get('uid')) and metadata['name'] == self.name
            and metadata.get('namespace') == 'default'
            and shared._matches_labels(metadata, self.labels)
            and self.uid in (None, metadata['uid']), 'foreign Job UID')
        require(all(record['spec'].get(key) == wanted['spec'][key] for key in
            ('completions', 'parallelism', 'backoffLimit', 'activeDeadlineSeconds')),
            'Job completion protocol differs')
        self._check_spec(record['spec']['template']['spec'], pod=False)

    def _check_spec(self, spec, *, pod):
        """Reject command/resource/runtime/placement injections, allowing only standard SA data."""
        wanted = self.request['spec']['template']['spec']
        require(spec.get('restartPolicy') == 'Never'
            and spec.get('affinity') == wanted['affinity']
            and spec.get('topologySpreadConstraints') == wanted.get('topologySpreadConstraints')
            and not spec.get('nodeSelector')
            and spec.get('runtimeClassName') == wanted.get('runtimeClassName')
            and not any(spec.get(key) for key in ('overhead', 'initContainers',
                'hostNetwork', 'hostPID', 'hostIPC', 'securityContext'))
            and (spec.get('nodeName') in self.hosts if pod
                 else not spec.get('nodeName')), 'placement/runtime differs')
        container, = spec['containers']
        require(all(container.get(key) == value for key, value in wanted['containers'][0].items())
            and not any(container.get(key) for key in ('command', 'args', 'resources',
                'securityContext', 'envFrom', 'lifecycle', 'workingDir'))
            and kata.service_account_projection(spec), 'container protocol/resources differs')

    def get_job(self):
        """Never adopt a readback after a lost/invalid create reply."""
        raw = self.kube('get', 'job', self.name, '--ignore-not-found', '-o', 'json')
        if not raw.strip():
            return None
        record = decode(raw)
        self.check_job(record)
        require(self.uid is not None, 'unbound Job readback')
        return record

    def _check_status(self, uid, pod):
        """Check intermediate exits too. The Pod phase may lag a container's exit."""
        phase = pod['phase']
        previous = self.exit_phases.get(uid)
        require(phase in ('Pending', 'Running', 'Succeeded')
                and (phase != 'Pending' or uid not in self.cri)
                and (not previous or phase in (previous, 'Succeeded')), 'invalid Pod transition')
        entries = pod.get('containerStatuses', [])
        if phase == 'Pending' and not entries:
            return
        require(len(entries) == 1, 'missing or extra Pod container')
        status, = entries
        require(status['name'] == 'empty' and status['restartCount'] == 0, 'container restarted')
        container = status.get('containerID')
        if uid in self.cri:
            require(container == 'containerd://'+self.cri[uid]['container_id'],
                    'container replaced')
        state = status['state']
        if previous or phase == 'Succeeded' or 'terminated' in state:
            require(set(state) == {'terminated'} and uid in self.cri,
                    'Pod completed without a bound container exit')
            terminated = state['terminated']
            code = terminated['exitCode']
            require(isinstance(code, int) and not isinstance(code, bool) and code == 0
                    and terminated.get('containerID', container) == container, 'completion differs')
            self.exit_phases[uid] = phase

    def pods(self, *, deleting=False):
        """Bind the phase's exact Pod set and refuse replacement or foreign ancestry."""
        raw = decode(self.kube('get', 'pods', '-l',
                              'continuum.io/run='+self.labels['continuum.io/run'],
                              '-o', 'json'))
        rows, names, uids = raw['items'], set(), set()
        require(isinstance(rows, list) and len(rows) <= self.count, 'invalid Pod inventory')
        for row in rows:
            metadata = row['metadata']
            name, uid = metadata['name'], metadata['uid']
            owner, = metadata['ownerReferences']
            require(name not in names and uid not in uids and shared._uid(uid)
                and metadata.get('namespace') == 'default'
                and shared._matches_labels(metadata, self.labels)
                and owner['kind'] == 'Job' and owner['controller'] is True
                and owner['uid'] == self.uid and owner['name'] == self.name
                and self.pod_uids.get(name) in (None, uid), 'foreign/replaced Pod')
            names.add(name)
            uids.add(uid)
            self.pod_uids[name] = uid
            if not deleting:
                node = row['spec'].get('nodeName')
                self._check_spec(row['spec'], pod=bool(node))
                require(not metadata.get('deletionTimestamp'), 'Pod terminating')
                if node:
                    require(self.assigned.setdefault(uid, node) == node, 'Pod changed worker')
                else:
                    require(uid not in self.assigned and row['status']['phase'] == 'Pending',
                            'Pod has no assigned worker')
                self._check_status(uid, row['status'])
        if not deleting:
            require(names == set(self.pod_uids), 'previously observed Pod disappeared')
            require(all(n <= self.per_worker for n in Counter(self.assigned.values()).values()),
                    'uneven stress Pod placement')
        return rows

    def ready(self):
        """Bind the distinct Ready node and hostname identities on every phase."""
        rows = decode(self.kube('get', 'nodes', '-o', 'json'))['items']
        guests = (self.controller, *self.workers)
        require(len(rows) == len(guests) == len({shared._hostname(g) for g in guests})
                == len({g.ip for g in guests}), 'node count or identity differs')
        for guest in guests:
            row, = (row for row in rows if row['metadata']['name'] == shared._hostname(guest))
            identity = {'node_uid': row['metadata']['uid'],
                        'boot_id': row['status']['nodeInfo']['bootID']}
            require(all(shared._uid(value) for value in identity.values())
                and self.nodes.get(guest.vm_id) in (None, identity)
                and row['metadata']['labels']['kubernetes.io/hostname'] == shared._hostname(guest)
                and [item['address'] for item in row['status']['addresses']
                     if item['type'] == 'InternalIP'] == [guest.ip]
                and any(item['type'] == 'Ready' and item['status'] == 'True'
                        for item in row['status']['conditions']), 'node identity/readiness differs')
            self.nodes[guest.vm_id] = identity
            if guest in self.workers:
                require(int(row['status']['allocatable']['pods']) >= self.total//len(self.workers),
                        'worker Pod slots too small')
        for key in ('node_uid', 'boot_id'):
            require(len({v[key] for v in self.nodes.values()}) == len(guests),
                    'duplicate node UID or boot')
        if self.kata is not None:
            current = decode(self.kube('get', 'runtimeclass', self.runtime, '-o', 'json'))
            uid = current['metadata']['uid']
            require(current['metadata']['name'] == current['handler'] == self.runtime
                    and shared._uid(uid) and self.kata.class_uid in (None, uid)
                    and not current['metadata'].get('deletionTimestamp')
                    and not current.get('overhead') and not current.get('scheduling'),
                    'Kata RuntimeClass differs')
            self.kata.class_uid = uid

    def _worker_cpu(self):
        """Read each worker serially outside binding and keep its own transport bounds."""
        previous = self.samples[-1]['worker_cpu'] if self.samples else {}
        readings = {}
        for node, worker in self.hosts.items():
            start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            raw = self.command(worker, ('/usr/bin/python3', '-I', '-B', '-c', WORKER_CPU))
            end = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            prior = previous.get(node)
            require(start < end and (not prior or prior['owner_after_ns'] <= start),
                    'worker CPU owner clock changed')
            counters = worker_counters(raw, self.nodes[worker.vm_id]['boot_id'], prior)
            readings[node] = dict(counters, receipt=f'command-{self.serial:04d}',
                                  owner_before_ns=start, owner_after_ns=end)
        return readings

    def sample(self, phase, *, terminal_cpu=None):
        """Read baseline counters after the API and terminal counters before logs and API."""
        before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        require((terminal_cpu is not None) == (phase == 'terminal'),
                'terminal worker CPU sample differs')
        rows = self.pods() if self.uid else []
        names = {row['metadata']['name']: row['metadata']['uid'] for row in rows}
        nodes = read_worker_metrics(self.kube, tuple(self.hosts),
                                    min(self.deadline, time.monotonic()+20),
                                    retry_missing=True)
        pods = decode(self.kube('get', '--raw',
                             '/apis/metrics.k8s.io/v1beta1/namespaces/default/pods'))
        if self.uid:
            self.pods()  # Reconfirm every pre-query UID before accepting the scrape.
        labels = {**self.labels, 'controller-uid': self.uid, 'job-name': self.name,
                  'batch.kubernetes.io/controller-uid': self.uid,
                  'batch.kubernetes.io/job-name': self.name}
        observation = cpu_observation(nodes, pods, names, self.cpu_previous,
                                      labels=labels, bindings=self.cri)
        self.cpu_seen.update(names.keys()-set(observation['missing_pods']))
        after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        if terminal_cpu is None:
            counters = self._worker_cpu()
            require(all(before <= after <= row['owner_before_ns'] for row in counters.values()),
                    'worker CPU precedes metrics')
        else:
            counters = terminal_cpu
            require(all(row['owner_after_ns'] <= before <= after for row in counters.values()),
                    'terminal CPU follows metrics')
        observation.update(phase=phase, owner_before_ns=before, owner_after_ns=after,
                           pod_uids=names, worker_cpu=counters)
        self.samples.append(observation)
        self.save('cpu-'+str(len(self.samples))+'.json', canonical_json(observation))

    @staticmethod
    def _container_id(pod):
        """Return the sole current containerd identifier from the observed Pod."""
        state, = pod['status']['containerStatuses']
        cid = state['containerID'].removeprefix('containerd://')
        require(re.fullmatch('[0-9a-f]{64}', cid), 'invalid CID')
        return cid

    def _record_cri(self, pod, cid, record, sandbox):
        """Keep initial CRI identities for cleanup even when later checks reject the Pod."""
        uid = pod['metadata']['uid']
        sid = record['info']['sandboxID']
        identity = kata.cri_identity(record, sandbox, pod, cid, self.reference, self.config_digest)
        with self.lock:
            known = {value[key] for value in self.cri.values()
                     for key in ('container_id', 'sandbox_id')}
            require(record['status']['state'] == 'CONTAINER_RUNNING'
                    and sandbox['status']['state'] == 'SANDBOX_READY'
                    and uid not in self.cri and cid != sid and not known.intersection((cid, sid)),
                    'CRI reuse/state')
            self.cri[uid] = {**identity, 'created_at': record['status'].get('createdAt')}

    def _save_binding(self, pod, record, sandbox, containers, *, snapshots=None):
        """Check all runtimes against the same initial workload and retain the binding."""
        uid = pod['metadata']['uid']
        workload.check_binding(record, sandbox, containers, _timeout(self.warming),
                               self.config_digest, runtime=self.runtime)
        evidence = {'pod': pod, 'cri': record, 'sandbox': sandbox, 'containerd': containers,
                    'process': self.processes[uid]}
        if snapshots is not None:
            evidence['snapshots'] = snapshots
        self.save('binding-'+uid+'.json', canonical_json(evidence))

    def bind(self, pod):
        """Read one runc Pod's CRI, containerd and application process records."""
        require(self.kata is None, 'expected runc binding')
        uid = pod['metadata']['uid']
        worker = self.hosts[self.assigned[uid]]
        cid = self._container_id(pod)
        record = decode(self.command(worker,
            ('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid)))
        sid = record['info']['sandboxID']
        require(re.fullmatch('[0-9a-f]{64}', sid), 'invalid SID')
        sandbox = decode(self.command(worker,
            ('sudo', '-n', 'crictl', 'inspectp', '-o', 'json', sid)))
        self._record_cri(pod, cid, record, sandbox)
        containers = {}
        for identifier in (sid, cid):
            info = decode(self.command(worker, ('sudo', '-n', 'ctr', '--address', SOCKET,
                '-n', 'k8s.io', 'containers', 'info', identifier)))
            require(info['ID'] == identifier and info['Runtime']['Name']
                == f'io.containerd.{self.runtime}.v2'
                and info['Snapshotter'] == 'overlayfs' and info['SnapshotKey'] == identifier
                and (identifier == sid or info['Image'] == self.reference),
                'containerd runtime/image/snapshot differs')
            containers[identifier] = info
        self._runc_process(worker, uid, cid, record, timeout=_timeout(self.warming))
        self._save_binding(pod, record, sandbox, containers)

    def _bind_kata(self, worker, pods):
        """Keep the per-Pod joins while reading a worker's new Running Pods together."""
        node = shared._hostname(worker)
        uids = {pod['metadata']['uid'] for pod in pods}
        require(1 <= len(pods) <= self.per_worker <= 8 and len(uids) == len(pods)
                and all(self.assigned[uid] == node for uid in uids), 'Kata worker batch differs')
        cids = [self._container_id(pod) for pod in pods]
        # A failed batch may have only the container IDs already seen by the API.
        with self.lock:
            self.pending_cids[worker.vm_id] = set(cids)
        digest, rows, pool = kata.live_bindings(
            self.command, worker, cids, self.nodes[worker.vm_id]['boot_id'], self.reference,
            runtime=self.runtime, owner=self.kata.owner)
        for pod, cid, (record, sandbox, _) in zip(pods, cids, rows, strict=True):
            self._record_cri(pod, cid, record, sandbox)
        self.kata.bind(self, worker, rows, digest, pool=pool)
        for pod, (record, sandbox, bindings) in zip(pods, rows, strict=True):
            containers = {key: row['container'] for key, row in bindings.items()}
            snapshots = None
            if pool is not None:
                snapshots = {key: {'snapshot': row['snapshot'], 'devmapper': row['devmapper']}
                             for key, row in bindings.items()}
            self._save_binding(pod, record, sandbox, containers, snapshots=snapshots)

    def _runc_process(self, worker, uid, cid, record, *, timeout):
        """For runc the CPU stressor itself must be PID 1 with the exact baked command."""
        pid = record['info']['pid']
        require(isinstance(pid, int) and not isinstance(pid, bool) and pid > 0,
                'invalid native application PID')
        raw = decode(self.command(worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
            payload=canonical_json({'action': 'process', 'pid': pid})))
        process = trace.process_identity(raw, boot=self.nodes[worker.vm_id]['boot_id'],
                                         container_id=cid)
        require(process['host_pid'] == pid, 'process differs')
        # Cleanup must check this container's observed PID even if the workload differs.
        with self.lock:
            self.processes[uid] = process
        require(process['namespace_pid'] == 1, 'stress-ng must be PID 1')
        cmdline = b'\0'.join((b'stress-ng', b'--cpu', b'1', b'--timeout',
                              timeout.encode('ascii'), b''))
        require(process['executable'] == '/usr/bin/stress-ng'
                and process['executable_sha256'] == STRESS_SHA256
                and process['cmdline_sha256'] == hashlib.sha256(cmdline).hexdigest(),
                'stress-ng process or arguments differ')
        return process

    def _runtime_identity(self, node, phase):
        """Keep the live proof; after exact completion verify any surviving known shims."""
        terminal = phase == 'after'
        worker = self.hosts[node]
        live = self.routes.get(node)
        require(not terminal or (self.completed == self.count and live),
                'terminal runtime observation requires successful completion and live proof')
        uids = {uid for uid, name in self.assigned.items() if name == node}
        require(len(uids) == self.per_worker
                and all(uid in self.cri and uid in self.processes for uid in uids),
                'runtime observation requires all current bindings')
        sandboxes = {self.cri[uid]['sandbox_id'] for uid in uids}
        require(len(sandboxes) == self.per_worker, 'sandbox membership changed')
        config = decode(self.command(worker, ('sudo', '-n', 'crictl', 'info')))
        loaded = config['config']['containerd']
        route = loaded['runtimes'][self.runtime]
        verify_snapshotters(loaded['runtimes'], self.runtime, FILESYSTEMS[self.runtime], live=True)
        if self.runtime == 'kata-fc':
            require(all(loaded['runtimes'][arm]['runtimeType'] == f'io.containerd.{arm}.v2'
                        for arm in ('runc', 'kata-qemu')), 'loaded runtime route differs')
        require(loaded['defaultRuntimeName'] == 'runc' and loaded['snapshotter'] == 'overlayfs'
                and route['runtimeType'] == f'io.containerd.{self.runtime}.v2',
                'loaded runtime route differs')
        if self.kata is not None:
            rows = self._kata_generations(node, uids)
            require(len({row['pid'] for row in rows}) == 2*self.per_worker,
                    'reused Kata VMM or shim')
            native = self.kata.observe(self, worker, route)
            expected = live
        else:
            pids = {self.processes[uid]['host_pid'] for uid in uids}
            require(len(pids) == self.per_worker, 'runc membership changed')
            native = self._runc_identity(node, route, sandboxes, pids, terminal=terminal)
            expected = ({**live, 'shims': {sid: live['shims'][sid] for sid in native['shims']}}
                        if terminal else live)
        require(not live or native == expected, 'runtime/daemon/shim identities changed')
        if not terminal:
            with self.lock:
                self.routes[node] = native
        self.save(f'{self.runtime}-{worker.vm_id}-{phase}.json',
                  canonical_json({'native': native, 'loaded': config}))

    def _kata_generations(self, node, uids):
        boot = self.nodes[self.hosts[node].vm_id]['boot_id']
        return [kata_cpu.generation(self.processes[uid], boot, role)
                for uid in uids for role in ('vmm', 'shim')]

    def _runc_identity(self, node, route, sandboxes, pids, *, terminal):
        worker = self.hosts[node]
        native = decode(self.command(worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', control.NATIVE),
            payload=canonical_json({'action': 'stress-runtime-terminal' if terminal else 'runtime',
                                    'sandboxes': sorted(sandboxes),
                                    'binary': route.get('options', {}).get('BinaryName', '')})))
        observed = set(native['shims'])
        require(not terminal or observed <= sandboxes, 'foreign terminal shim identity')
        control.check_runtime(native, self.nodes[worker.vm_id]['boot_id'],
                              observed if terminal else sandboxes, task_pids=pids)
        # Keep each verified generation for cleanup, including rejected replacements.
        with self.lock:
            observed_shims = self.shim_generations.setdefault(node, [])
            for shim in native['shims'].values():
                generation = {'pid': shim['pid'], 'start_ticks': shim['start_ticks']}
                if generation not in observed_shims:
                    observed_shims.append(generation)
        return native

    def _bind_running(self, rows):
        """Read distinct workers concurrently while their short warmup Pods are alive."""
        pending = {}
        for pod in rows:
            uid = pod['metadata']['uid']
            if uid not in self.cri and pod['status']['phase'] == 'Running':
                pending.setdefault(self.assigned[uid], []).append(pod)
        if not pending:
            return

        def observe(node, pods):
            if self.kata is not None:
                self._bind_kata(self.hosts[node], pods)
            else:
                for pod in pods:
                    self.bind(pod)
            uids = [uid for uid, name in self.assigned.items() if name == node]
            if len(uids) == self.per_worker and all(uid in self.cri for uid in uids):
                self._runtime_identity(node, 'before')

        if len(pending) == 1:
            node, pods = pending.popitem()
            observe(node, pods)
            return
        # Exit the pool before propagating a failure. No worker may race cleanup.
        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            reads = [pool.submit(observe, node, pods) for node, pods in pending.items()]
        for read in reads:
            read.result()

    def _collect_log(self, pod):
        """Read only the current initial container's bounded, unrotated CRI log."""
        uid, name = pod['metadata']['uid'], pod['metadata']['name']
        worker = self.hosts[self.assigned[uid]]
        path = '/var/log/pods/default_'+name+'_'+uid+'/empty/0.log'
        raw = self.command(worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
            payload=canonical_json({'action': 'log', 'path': path}))
        self.save('log-'+uid+'.json', raw)
        record = decode(raw)
        body = base64.b64decode(record['data'], validate=True)
        require(record['boot_id'] == self.nodes[worker.vm_id]['boot_id']
            and record['path'] == path and record['bytes'] == len(body)
            and record['sha256'] == hashlib.sha256(body).hexdigest()
            and record['inode'] > 0 and record['device'] > 0, 'current CRI log differs')
        self.save('application-'+uid+'.cri', body)
        workload.check_log(body, _timeout(self.warming))

    def execute(self):
        """Create once, sample baseline through owned completion and preserve partial progress."""
        require(self.get_job() is None and not self.pods(), 'workload already exists')
        self.ready()
        if not self.warming:
            self.sample('baseline')
        self.save('request.json', canonical_json(self.request))
        before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) if not self.warming else None
        self.attempted = True
        raw = self.kube('create', '-f', '-', '-o', 'json', payload=canonical_json(self.request))
        self.save('created.json', raw)
        created = decode(raw)
        self.check_job(created)
        self.uid = created['metadata']['uid']
        last_incomplete = before
        while time.monotonic() < self.deadline:
            poll_before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            final = self.get_job()
            done = job_complete(final, self.count)
            rows = self.pods()
            poll_after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            if done:
                require(len(rows) == self.count
                        and all(pod['status']['phase'] == 'Succeeded' for pod in rows),
                        'Job and Pod completion differ')
                break
            last_incomplete = poll_before
            self._bind_running(rows)
            if not self.warming:
                self.sample('running')
            time.sleep(1)
        else:
            raise TimeoutError('Owned stress completion expired')

        terminal_cpu = None if self.warming else self._worker_cpu()
        for pod in rows:
            self._collect_log(pod)
        timing = None
        if not self.warming:
            self.sample('terminal', terminal_cpu=terminal_cpu)
            timing = completion_timing(self.samples, tuple(self.hosts), submission_before_ns=before,
                last_incomplete_before_ns=last_incomplete, terminal_before_ns=poll_before,
                terminal_after_ns=poll_after)
        require(len(self.cri) == self.count and self.routes.keys() == self.hosts.keys()
                and (self.warming or set(self.pod_uids) <= self.cpu_seen),
                'incomplete current runtime or CPU Pod coverage')
        self.completed = self.count
        self.observed_elapsed_ns = timing['observed_elapsed_ns'] if timing else None
        self.ready()
        for node in self.hosts:
            self._runtime_identity(node, 'after')
        self.save('completed.json', canonical_json({'job': final, 'pods': rows,
            'timing': timing}))

    def save_proof(self):
        """Retain the per-Pod assignments beside the corresponding guest observations."""
        self.save('runtime-proof.json', canonical_json({'job_uid': self.uid, 'nodes': self.nodes,
            'assignments': self.assigned, 'pods': self.cri, 'processes': self.processes,
            self.runtime: self.routes}))

    def warmup(self):
        """Run and remove the separate historical cache Job before the measured baseline."""
        self.warming = True
        self.execute()
        self.save_proof()
        self.cleanup()
        require(time.monotonic()+10 < self.deadline, 'settling budget expired')
        time.sleep(10)
        self.save('settled.json', canonical_json({'deleted': True, 'settle_seconds': 10}))
        self.warming, self.uid, self.attempted = False, None, False
        self.pod_uids, self.cri, self.processes, self.routes = {}, {}, {}, {}
        self.assigned.clear()
        self.shim_generations.clear()
        self.sandboxes.clear()
        self.exit_phases.clear()
        self.completed = 0

    def cleanup(self):
        """Never adopt a lost create reply; delete only the confirmed Job UID."""
        limits = self.deadline, self.command_limit, self.byte_limit
        try:
            self.deadline = time.monotonic()+120
            self.command_limit = self.serial+512
            self.byte_limit = self.native_bytes+16*1024**2
            self._cleanup()
        finally:
            self.deadline, self.command_limit, self.byte_limit = limits

    def _cleanup(self):
        """Allow a separate bounded teardown without extending the overall run deadline."""
        if ('warmup-' if self.warming else '')+'cleanup.json' in self.artifacts:
            return
        if not self.attempted:
            return
        require(self.uid is not None, 'unconfirmed create cleanup')
        if self.get_job() is not None:
            self.kube('delete', '--raw', '/apis/batch/v1/namespaces/default/jobs/'+self.name,
                '-f', '-', payload=canonical_json(shared._delete_options(self.uid)))
        self.sandboxes.update(row['sandbox_id'] for row in self.cri.values())
        while time.monotonic() < self.deadline:
            if self.get_job() is None and not self.pods(deleting=True):
                # Include workers with no observed binding, even after a partial launch.
                if (_all_absent(self._cri_absent, self.workers)
                        and _all_absent(self._processes_absent, self.hosts)):
                    self.save('cleanup.json', canonical_json({'job_uid': self.uid,
                        'pod_uids': self.pod_uids, 'sandboxes': sorted(self.sandboxes),
                        'workers': list(self.hosts), 'absent': True}))
                    return
            time.sleep(.5)
        raise TimeoutError('Owned stress cleanup unverified')

    def _cri_absent(self, worker):
        """Track late sandboxes across polls and include exited containers."""
        rows = decode(self.command(worker,
            ('sudo', '-n', 'crictl', 'pods', '-o', 'json')))['items']
        require(isinstance(rows, list), 'invalid sandbox inventory')
        uids = set(self.pod_uids.values())
        token = self.labels['continuum.io/run']
        found = False
        for row in rows:
            metadata = row.get('metadata', {})
            if (row['id'] in self.sandboxes or metadata.get('uid') in uids
                    or row.get('labels', {}).get('continuum.io/run') == token
                    or (metadata.get('namespace') == 'default'
                        and re.fullmatch(re.escape(self.name)+r'-[a-z0-9]{1,16}',
                                         metadata.get('name', '')))):
                self.sandboxes.add(row['id'])
                found = True
        if found:
            return False
        containers = decode(self.command(worker,
            ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json')))['containers']
        cids = {row['container_id'] for row in self.cri.values()}
        cids.update(self.pending_cids.get(worker.vm_id, ()))
        return not control.dense_owned_containers(containers, self.name, uids, self.sandboxes, cids)

    def _processes_absent(self, node):
        """Check the observed application and shim generations on the original boot."""
        worker = self.hosts[node]
        if self.kata is not None:
            processes = []
            complete = worker.vm_id not in self.pending_cids
            boot = self.nodes[worker.vm_id]['boot_id']
            for uid in self.cri:
                if self.assigned[uid] != node:
                    continue
                for role in ('vmm', 'shim'):
                    try:
                        processes.append(kata_cpu.generation(self.processes[uid], boot, role))
                    except (KeyError, TypeError, ValueError):
                        complete = False
            absent = self._probe_absent(worker, processes)
            require(complete, 'Kata generation differs')
            return absent
        uids = [uid for uid in self.processes if self.assigned[uid] == node]
        processes = [{'pid': self.processes[uid]['host_pid'],
                      'start_ticks': self.processes[uid]['start_ticks']} for uid in uids]
        processes.extend(self.shim_generations.get(node, ()))
        return self._probe_absent(worker, processes)

    def _probe_absent(self, worker, processes):
        """Check all valid generations even if another binding lacked usable operands."""
        if not processes:
            return True
        gone = decode(self.command(worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', control.NATIVE),
            payload=canonical_json({'action': 'gone', 'processes': processes})))
        alive = gone['alive']
        require(gone['boot_id'] == self.nodes[worker.vm_id]['boot_id']
                and isinstance(alive, list) and gone['absent'] is (not alive),
                'cleanup process absence differs')
        return gone['absent']


def _all_absent(probe, workers):
    """Check every worker within the cleanup budget and retain the first probe error."""
    absent, errors = True, []
    for worker in workers:
        try:
            if not probe(worker):
                absent = False
        except Exception as error:  # pylint: disable=broad-exception-caught
            errors.append(error)
    if errors:
        raise errors[0]
    return absent


def _failure_detail(error):
    """Keep local paths and SSH arguments out of the portable error detail."""
    if isinstance(error, (execution.CaptureFailure, OSError)):
        return type(error).__name__
    return str(error) or type(error).__name__


# Established dispatcher interface.
# pylint: disable-next=too-many-positional-arguments
def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Keep primary failure and independent workload cleanup in the portable result."""
    del runner
    run, cause, detail = None, None, None
    options, images, placements = {}, [], []
    status, cleanup, cleanup_detail = 'invalid_input', 'not_started', None
    try:
        directory = Path(directory)
        require(re.fullmatch('[0-9a-f]{32}', directory.name), 'invocation token differs')
        owner, controller, workers, declarations = planned_scope(experiment, plan)
        options = {key: experiment.benchmark.config[key]
                   for key in ('runtime', 'pods', 'stress_app_timeout')}
        guests, bound = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                             owner, declarations)
        image = bound['worker'][1]
        (directory/'benchmark').mkdir(mode=0o700)
        run = _Run(directory, deployment, guests[controller], tuple(guests[w] for w in workers),
                   image.immutable_ref, image.identity.config_digest, options['pods'])
        if options['runtime'] != 'runc':
            run.kata = kata_cpu.KataRuntime.from_software(experiment, plan, staged, forwards)
        run.save('protocol.json', canonical_json(protocol(options, len(run.workers))))
        status = 'launch_failed'
        for worker in run.workers:
            run.command(worker, ('sudo', '-n', 'crictl', 'pull', run.reference), timeout=120)
            inspected = decode(run.command(worker,
                ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', run.reference)))
            check_cri_image(inspected, run.reference, run.config_digest)
            workload.check_image(inspected)
            images.append({'role': 'worker', 'vm_id': worker.vm_id, 'staged_ref': run.reference,
                'source_ref': declarations['worker'].source_ref,
                'manifest_digest': image.identity.manifest_digest,
                'config_digest': image.identity.config_digest,
                'observed_image_id': inspected['status']['id']})
            placements.append({'role': 'worker', 'vm_id': worker.vm_id, 'guest_name': worker.name,
                               'runtime_node': shared._hostname(worker)})
        status = 'execution_failed'
        run.warmup()
        run.execute()
        run.save_proof()
        status = 'succeeded'
    except BaseException as error:
        cause, detail = error, _failure_detail(error)
    finally:
        if run is not None:
            try:
                run.save('cpu-samples.json', canonical_json(cpu_series(run.samples)))
            except BaseException as error:
                if cause is None:
                    cause, detail = error, _failure_detail(error)
                    status = 'missing_required_data'
                else:
                    cause.add_note('CPU persistence: '+str(error))
            try:
                run.cleanup()
                cleanup = 'succeeded'
            except BaseException as error:
                cleanup, cleanup_detail = 'failed', _failure_detail(error)
    evidence = execution.BenchmarkExecution('stress', options, ROLES,
        dict(run.artifacts) if run else {}, tuple(images), tuple(placements),
        {'applications.requested': options.get('pods', 0),
         'applications.completed': run.completed if run and not run.warming else 0},
        ({'stress.submission_to_observed_completion_seconds': run.observed_elapsed_ns/1e9}
         if run and run.observed_elapsed_ns is not None else {}),
        status, detail, cleanup, cleanup_detail)
    if cause is not None or cleanup != 'succeeded':
        raise execution.BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Use the existing portable result publisher and strict bundle reader."""
    return execution.publish_completion(completion, procedure_id='stress',
        expected_artifact_roles=ROLES, missing_detail='stress evidence incomplete',
        label='stress benchmark')


RUNTIME = BenchmarkRuntime('stress', preflight, run_benchmark, finalize_result)
