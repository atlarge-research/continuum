"""One-worker CPU stress with owned completion, discrete CPU samples and scoped cleanup."""

# Concrete siblings share existing capture, image, UID and native identity primitives.
# pylint: disable=protected-access
import base64
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import shlex
import time

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.kubernetes_metrics import read_worker_metrics
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.wasm_memory import runtime as control
from modules.benchmarks.stress.descriptor import OPTIONS, resolve_options
from modules.runtime_dispatch import BenchmarkRuntime
from modules.infrastructure.qemu.runtime import Deployment
from modules.infrastructure.qemu.deployment_state import GuestBinding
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
    """Admit only the selected one-worker maintained runc development recipe."""
    selection = experiment.benchmark
    require(selection is not None and selection.descriptor.name == 'stress', 'wrong benchmark')
    resolve_options(selection.config, 'stress', 'config')
    provider = experiment.provider.config
    require(experiment.provider.descriptor.name == 'qemu' and provider.get('cpu_pin') is True
            and provider.get('delete_on_exit') is True and provider.get('guest_release') == '22.04'
            and not provider.get('netperf', False)
            and not experiment.infrastructure.network.emulation
            and experiment.run.required_prior_phase is None
            and not experiment.run.prepare_for_resume,
            'requires fresh pinned Jammy QEMU without emulation/netperf')
    resources = experiment.infrastructure.resources
    require(len(resources) == 2 and all(vm.tier == 'cloud' and vm.spec.cores == 2
            and vm.spec.memory_gb == 16 and vm.spec.cpu_quota == 1 for vm in resources),
            'requires two two-core/16-GiB guests')
    controller, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'controller')
    worker, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'worker')
    software, = experiment.software
    require(software.descriptor.name == 'kube_kata' and software.config['runtime'] == 'runc'
            and software.config['runtime_filesystem'] == 'overlayfs'
            and software.config['kube_version'] == 'v1.27.0'
            and software.config['kube_deployment'] == 'pod'
            and software.config['cache_worker'] is True
            and 'resource_metrics' in software.config
            and set(software.assigned_vm_ids) == set(selection.assigned_vm_ids)
            == {controller, worker},
            'requires maintained runc/overlayfs with explicit metrics')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    entry, = phase.actions
    require(plan.targets == experiment.run.targets and entry.owner.kind == ModuleKind.BENCHMARK
            and entry.owner.id == selection.id and entry.owner_type == 'stress'
            and isinstance(entry.action, ModuleInvocation)
            and entry.action.participant_capability is None
            and set(entry.action.vm_ids) == {controller, worker}, 'invocation differs')
    declaration, = phase.images
    owner = 'benchmark.stage:'+selection.id
    pin = selection.config['image_pins']['worker']
    require(declaration.owner == owner and declaration.role == 'worker'
            and declaration.target_vm_ids == (worker,) and declaration.platform == 'linux/amd64'
            and declaration.source_ref == pin['source_ref']
            and declaration.expected_config_digest == pin['config_digest'],
            'image ownership differs')
    return owner, controller, worker, {'worker': declaration}


def preflight(prepared):
    """Use the existing trusted benchmark dispatcher."""
    planned_scope(prepared.experiment, prepared.plan)


def job(name, labels, worker, reference, *, warmup=False):
    """Keep baked CMD and intentionally absent requests/limits; correct explicit completions."""
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
        'metadata': {'name': name, 'namespace': 'default', 'labels': labels},
        'spec': {'parallelism': 1 if warmup else 8, 'completions': 1 if warmup else 8,
            'backoffLimit': 0,
            'activeDeadlineSeconds': 300, 'template': {'metadata': {'labels': labels}, 'spec': {
                'restartPolicy': 'Never', 'affinity': {'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': [{
                        'matchFields': [{'key': 'metadata.name', 'operator': 'In',
                                         'values': [worker]}]}]}}},
                'containers': [{'name': 'empty', 'image': reference, 'imagePullPolicy': 'Never',
                    'env': [{'name': 'TIMEOUT', 'value': '10' if warmup else '60s'}]}]}}}}


def _timestamp(value):
    require(isinstance(value, str) and len(value) <= 64, 'metrics timestamp malformed')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(result.tzinfo is not None, 'metrics timestamp lacks timezone')
    return result.timestamp()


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


def cpu_observation(node, pods, worker, current, previous, *, labels):
    """Retain scrape windows, missing sets, duplicate scrapes and observed gaps explicitly."""
    require(node['metadata']['name'] == worker, 'CPU node differs')
    selected, rows, gaps = {}, {}, []
    for row in pods['items']:
        metadata = row['metadata']
        name = metadata['name']
        if name not in current:
            continue
        require(name not in selected and metadata['namespace'] == 'default'
                and metadata.get('uid', current[name]) == current[name]
                and shared._matches_labels(metadata, labels), 'duplicate/foreign CPU Pod record')
        selected[name] = row
    for name, row in {'node': node, **selected}.items():
        timestamp = _timestamp(row['timestamp'])
        window = row['window']
        require(isinstance(window, str) and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?s', window)
                and 0 < float(window[:-1]) <= 300, 'CPU scrape window malformed')
        usage = row['usage'] if name == 'node' else row['containers'][0]['usage']
        if name != 'node':
            require(len(row['containers']) == 1 and row['containers'][0]['name'] == 'empty',
                    'CPU container differs')
        require(re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:n|u|m)?', usage['cpu']) is not None,
                'CPU quantity malformed')
        old = previous.get(name)
        duplicate = old is not None and timestamp == old['timestamp']
        if old is not None:
            require(timestamp >= old['timestamp'], 'CPU scrape moved backwards')
            if duplicate:
                # Metrics response creation time may advance for the same scrape.
                comparable = [{**sample, 'metadata': {
                    key: value for key, value in sample['metadata'].items()
                    if key != 'creationTimestamp'}} for sample in (row, old['raw'])]
                require(comparable[0] == comparable[1],
                        'changed CPU scrape with duplicate timestamp')
            elif timestamp-float(window[:-1]) > old['timestamp']:
                gaps.append({'name': name, 'after': old['timestamp'],
                             'before': timestamp-float(window[:-1])})
        rows[name] = {'timestamp': timestamp, 'raw': row}
        previous[name] = rows[name]
        rows[name] = {'raw': row, 'duplicate': duplicate,
                      'pod_uid': current.get(name), 'window_seconds': float(window[:-1])}
    return {'records': rows, 'missing_pods': sorted(set(current)-set(selected)), 'gaps': gaps,
            'continuous_coverage': False, 'clock_qualified': False}


# Whole-worker cumulative counters span periods without a fresh Metrics API response.
WORKER_CPU = """import json, os, time
from pathlib import Path
boot = Path('/proc/sys/kernel/random/boot_id')
identity = boot.read_text().strip()
start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
rows = [line for line in Path('/proc/stat').read_text().splitlines() if line.startswith('cpu')]
end = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
print(json.dumps(dict(boot_id=identity, boot_id_after=boot.read_text().strip(), rows=rows,
                      before_ns=start, after_ns=end, ticks_per_second=os.sysconf('SC_CLK_TCK'))))
"""


def worker_counters(raw, boot, previous):
    """Validate consecutive guest reads without comparing guest and owner clock values."""
    read = json.loads(raw)
    require(read['boot_id'] == read['boot_id_after'] == boot
            and (not previous or previous['boot_id'] == boot), 'worker CPU boot changed')
    require(all(isinstance(read[key], int) and not isinstance(read[key], bool)
                and read[key] > 0
                for key in ('ticks_per_second', 'before_ns', 'after_ns'))
            and read['before_ns'] < read['after_ns'], 'worker CPU clock or tick unit invalid')
    if previous:
        require(previous['after_ns'] < read['before_ns']
                and previous['ticks_per_second'] == read['ticks_per_second'],
                'worker CPU clock or tick unit changed')
    require(isinstance(read['rows'], list) and all(isinstance(s, str) for s in read['rows']),
            'worker CPU rows invalid')
    ticks = {}
    for line in read['rows']:
        fields = line.split()
        require(len(fields) == 11 and fields[0] not in ticks
                and all(re.fullmatch(r'[0-9]{1,20}', item) for item in fields[1:]),
                'worker CPU counters malformed')
        ticks[fields[0]] = [int(item) for item in fields[1:]]
    require(set(ticks) == {'cpu', 'cpu0', 'cpu1'}, 'worker CPU topology differs')
    if previous:
        # iowait can decrease. guest and guest_nice are already included in user and nice.
        for name, row in ticks.items():
            deltas = [row[i]-previous['ticks'][name][i] for i in (0, 1, 2, 3, 5, 6, 7)]
            require(min(deltas) >= 0 and max(deltas) > 0, 'worker CPU counters stalled or reset')
    return {'boot_id': boot, 'ticks_per_second': read['ticks_per_second'], 'ticks': ticks,
            'before_ns': read['before_ns'], 'after_ns': read['after_ns']}


def cpu_window(samples, submitted, completed):
    """Bound the extra whole-worker activity included around the observed Job interval."""
    require(len(samples) >= 3 and samples[0]['phase'] == 'baseline'
            and samples[-1]['phase'] == 'terminal'
            and all(row['phase'] == 'running' for row in samples[1:-1]),
            'incomplete worker CPU series')
    first = samples[0]['worker_cpu']
    last = samples[-1]['worker_cpu']
    require(first['owner_after_ns'] <= submitted < completed <= last['owner_before_ns'],
            'worker CPU reads do not bracket Job execution')
    return {'baseline_lead_ns_max': submitted-first['owner_before_ns'],
            'terminal_lag_ns_max': last['owner_after_ns']-completed}


@dataclass
class _Run:  # pylint: disable=too-many-instance-attributes
    """One exact Job and its finite API/CRI/CPU observation window."""
    directory: Path
    deployment: Deployment
    controller: GuestBinding
    worker: GuestBinding
    reference: str
    config_digest: str
    artifacts: dict = field(default_factory=dict)
    uid: str | None = None
    attempted: bool = False
    pod_uids: dict = field(default_factory=dict)
    exit_phases: dict = field(default_factory=dict)
    cri: dict = field(default_factory=dict)
    processes: dict = field(default_factory=dict)
    runc: dict = field(default_factory=dict)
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
        """The historical cache phase has one Pod; measurement has eight."""
        return 1 if self.warming else 8

    @property
    def request(self):
        """Return the single immutable admitted request."""
        return job(self.name, self.labels, shared._hostname(self.worker), self.reference,
                   warmup=self.warming)

    def save(self, name, raw):
        """Bound and retain original bytes before interpreting them."""
        if self.warming and name != 'cpu-samples.json':
            name = 'warmup-'+name
        require(name not in self.artifacts and len(raw) <= 2*1024**2
                and self.native_bytes+len(raw) <= 32*1024**2, 'receipt byte cap')
        self.native_bytes += len(raw)
        path = self.directory/'benchmark'/name
        path.write_bytes(raw)
        path.chmod(0o600)
        self.artifacts[name] = 'benchmark/'+name
        return raw

    def command(self, guest, arguments, *, payload=None, timeout=30):
        """Use existing scoped SSH/capture and persist streams/RC before strict validation."""
        self.serial += 1
        require(self.serial <= 1024 and time.monotonic() < self.deadline, 'command budget')
        name = f'command-{self.serial:04d}'
        if payload is not None:
            self.save(name+'.stdin', payload)
        argv = ['/usr/bin/ssh', *scoped_ssh_options(self.deployment.known_hosts), '-T', '-i',
            str(self.deployment.ssh_key), '--', guest_login_name(guest.name)+'@'+guest.ip,
            shlex.join(arguments)]
        try:
            code, output, error = execution.capture(argv, payload,
                min(timeout, self.deadline-time.monotonic()))
        except execution.CaptureFailure as failure:
            for suffix, raw in (('.stdout', failure.stdout), ('.stderr', failure.stderr)):
                try:
                    self.save(name+suffix, raw)
                except BaseException as secondary:
                    failure.add_note('capture persistence: '+str(secondary))
            raise
        self.save(name+'.stdout', output)
        self.save(name+'.stderr', error)
        with (self.directory/'benchmark/commands.jsonl').open('ab') as stream:
            stream.write(canonical_json({'receipt': ('warmup-' if self.warming else '')+name,
                                         'vm_id': guest.vm_id,
                                         'argv': list(arguments), 'returncode': code})+b'\n')
        self.artifacts['commands.jsonl'] = 'benchmark/commands.jsonl'
        require(code == 0, 'native command failed')
        if error:
            accepted = (accept_kubectl_trace_stderr(error) if guest == self.controller
                and arguments[0] == '/usr/bin/kubectl' else guest == self.worker
                and kata._ctr_registry_warnings(arguments, error))
            require(accepted, 'unexpected native stderr')
        return output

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
        self.check_spec(record['spec']['template']['spec'], pod=False)

    def check_spec(self, spec, *, pod):
        """Reject command/resource/runtime/placement injections, allowing only standard SA data."""
        wanted = self.request['spec']['template']['spec']
        require(spec.get('restartPolicy') == 'Never'
            and spec.get('affinity') == wanted['affinity']
            and not any(spec.get(key) for key in ('runtimeClassName', 'initContainers',
                'hostNetwork', 'hostPID', 'hostIPC', 'securityContext'))
            and (spec.get('nodeName') == shared._hostname(self.worker) if pod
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
        record = json.loads(raw)
        self.check_job(record)
        require(self.uid is not None, 'unbound Job readback')
        return record

    def check_status(self, uid, pod):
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
        raw = json.loads(self.kube('get', 'pods', '-l',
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
                self.check_spec(row['spec'], pod=bool(row['spec'].get('nodeName')))
                require(not metadata.get('deletionTimestamp'), 'Pod terminating')
                self.check_status(uid, row['status'])
        require(deleting or names == set(self.pod_uids), 'previously observed Pod disappeared')
        return rows

    def ready(self):
        """Bind both Ready node UIDs, IPs and boot identities before and after the run."""
        rows = json.loads(self.kube('get', 'nodes', '-o', 'json'))['items']
        require(len(rows) == 2, 'node count differs')
        for guest in (self.controller, self.worker):
            row, = (row for row in rows if row['metadata']['name'] == shared._hostname(guest))
            identity = {'node_uid': row['metadata']['uid'],
                        'boot_id': row['status']['nodeInfo']['bootID']}
            require(all(shared._uid(value) for value in identity.values())
                and self.nodes.get(guest.vm_id) in (None, identity)
                and [item['address'] for item in row['status']['addresses']
                     if item['type'] == 'InternalIP'] == [guest.ip]
                and any(item['type'] == 'Ready' and item['status'] == 'True'
                        for item in row['status']['conditions']), 'node identity/readiness differs')
            self.nodes[guest.vm_id] = identity
            if guest == self.worker:
                require(int(row['status']['allocatable']['pods']) >= 8,
                        'worker Pod slots too small')

    def _worker_cpu(self):
        """Keep the receipt and owner bracket of this exact worker command."""
        start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        raw = self.command(self.worker, ('/usr/bin/python3', '-I', '-B', '-c', WORKER_CPU))
        end = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        previous = self.samples[-1]['worker_cpu'] if self.samples else {}
        require(start < end and (not previous or previous['owner_after_ns'] <= start),
                'worker CPU owner clock changed')
        counters = worker_counters(raw, self.nodes[self.worker.vm_id]['boot_id'], previous)
        return dict(counters, receipt=f'command-{self.serial:04d}',
                    owner_before_ns=start, owner_after_ns=end)

    def sample(self, phase, *, terminal_cpu=None):
        """Read baseline counters after the API and terminal counters before logs and API."""
        before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        require((terminal_cpu is not None) == (phase == 'terminal'),
                'terminal worker CPU sample differs')
        rows = self.pods() if self.uid else []
        names = {row['metadata']['name']: row['metadata']['uid'] for row in rows}
        worker = shared._hostname(self.worker)
        nodes = read_worker_metrics(self.kube, (worker,), min(self.deadline, time.monotonic()+20),
                                    baseline=phase == 'baseline')
        pods = json.loads(self.kube('get', '--raw',
                                  '/apis/metrics.k8s.io/v1beta1/namespaces/default/pods'))
        if self.uid:
            self.pods()  # Reconfirm every pre-query UID before accepting the scrape.
        labels = {**self.labels, 'controller-uid': self.uid, 'job-name': self.name,
                  'batch.kubernetes.io/controller-uid': self.uid,
                  'batch.kubernetes.io/job-name': self.name}
        observation = cpu_observation(nodes[worker], pods, worker, names, self.cpu_previous,
                                      labels=labels)
        self.cpu_seen.update(names.keys()-set(observation['missing_pods']))
        after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        if terminal_cpu is None:
            counters = self._worker_cpu()
            require(before <= after <= counters['owner_before_ns'], 'worker CPU precedes metrics')
        else:
            counters = terminal_cpu
            require(counters['owner_after_ns'] <= before <= after, 'terminal CPU follows metrics')
        observation.update(phase=phase, owner_before_ns=before, owner_after_ns=after,
                           pod_uids=names, worker_cpu=counters)
        self.samples.append(observation)
        self.save('cpu-'+str(len(self.samples))+'.json', canonical_json(observation))

    def bind(self, pod):
        """Join a current Running Pod to exact initial CRI and containerd runc records."""
        uid = pod['metadata']['uid']
        state, = pod['status']['containerStatuses']
        cid = state['containerID'].removeprefix('containerd://')
        require(re.fullmatch('[0-9a-f]{64}', cid), 'invalid CID')
        record = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid)))
        sid = record['info']['sandboxID']
        require(re.fullmatch('[0-9a-f]{64}', sid), 'invalid SID')
        sandbox = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'inspectp', '-o', 'json', sid)))
        identity = kata.cri_identity(record, sandbox, pod, cid, self.reference, self.config_digest)
        require(record['status']['state'] == 'CONTAINER_RUNNING'
            and sandbox['status']['state'] == 'SANDBOX_READY'
            and cid not in {value['container_id'] for value in self.cri.values()}
            and sid not in {value['sandbox_id'] for value in self.cri.values()}, 'CRI reuse/state')
        self.cri[uid] = identity
        containers = {}
        for identifier in (sid, cid):
            info = json.loads(self.command(self.worker, ('sudo', '-n', 'ctr', '--address', SOCKET,
                '-n', 'k8s.io', 'containers', 'info', identifier)))
            require(info['ID'] == identifier and info['Runtime']['Name'] == 'io.containerd.runc.v2'
                and info['Snapshotter'] == 'overlayfs' and info['SnapshotKey']
                and (identifier == sid or info['Image'] == self.reference),
                'containerd runtime/image/snapshot differs')
            containers[identifier] = info
        pid = record['info']['pid']
        require(isinstance(pid, int) and not isinstance(pid, bool) and pid > 0,
                'invalid native application PID')
        raw = json.loads(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
            payload=canonical_json({'action': 'process', 'pid': pid})))
        process = trace.process_identity(raw, boot=self.nodes[self.worker.vm_id]['boot_id'],
                                         container_id=cid)
        require(process['host_pid'] == pid and process['namespace_pid'] == 1, 'process differs')
        # Cleanup must check this container's observed PID even if the workload differs.
        self.processes[uid] = process
        container, = self.request['spec']['template']['spec']['containers']
        timeout, = container['env']
        cmdline = b'\0'.join((b'stress-ng', b'--cpu', b'1', b'--timeout',
                              timeout['value'].encode('ascii'), b''))
        require(process['executable'] == '/usr/bin/stress-ng'
                and process['executable_sha256'] == STRESS_SHA256
                and process['cmdline_sha256'] == hashlib.sha256(cmdline).hexdigest(),
                'stress-ng process or arguments differ')
        self.save('binding-'+uid+'.json', canonical_json({'pod': pod, 'cri': record,
            'sandbox': sandbox, 'containerd': containers, 'process': process}))

    def runc_identity(self, phase):
        """Keep the live proof; after exact completion verify any surviving known shims."""
        terminal = phase == 'after'
        require(not terminal or (self.completed == self.count and self.runc),
                'terminal runc observation requires successful completion and live proof')
        sandboxes = {row['sandbox_id'] for row in self.cri.values()}
        require(len(self.cri) == len(self.processes) == len(sandboxes) == self.count,
                'runc observation requires all current bindings')
        config = json.loads(self.command(self.worker, ('sudo', '-n', 'crictl', 'info')))
        loaded = config['config']['containerd']
        route = loaded['runtimes']['runc']
        require(loaded['defaultRuntimeName'] == 'runc' and loaded['snapshotter'] == 'overlayfs'
                and route['runtimeType'] == 'io.containerd.runc.v2', 'loaded runc route differs')
        native = json.loads(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', control.NATIVE),
            payload=canonical_json({'action': 'stress-runtime-terminal' if terminal else 'runtime',
                                    'sandboxes': sorted(sandboxes),
                                    'binary': route.get('options', {}).get('BinaryName', '')})))
        observed = set(native['shims'])
        require(not terminal or observed <= sandboxes, 'foreign terminal shim identity')
        control.check_runtime(native, self.nodes[self.worker.vm_id]['boot_id'],
                              observed if terminal else sandboxes)
        if terminal:
            expected = {**self.runc, 'shims': {
                sid: self.runc['shims'][sid] for sid in observed}}
            require(native == expected, 'runc/daemon/shim identities changed')
        else:
            require(not self.runc or native == self.runc, 'runc/daemon/shim identities changed')
        require(len(sandboxes) == self.count, 'runc membership changed')
        if not terminal:
            self.runc = native
        self.save('runc-'+phase+'.json', canonical_json({'native': native, 'loaded': config}))

    def collect_log(self, pod):
        """Read only the current initial container's bounded, unrotated CRI log."""
        uid, name = pod['metadata']['uid'], pod['metadata']['name']
        path = '/var/log/pods/default_'+name+'_'+uid+'/empty/0.log'
        raw = self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
            payload=canonical_json({'action': 'log', 'path': path}))
        self.save('log-'+uid+'.json', raw)
        record = json.loads(raw)
        body = base64.b64decode(record['data'], validate=True)
        require(record['boot_id'] == self.nodes[self.worker.vm_id]['boot_id']
            and record['path'] == path and record['bytes'] == len(body)
            and record['sha256'] == hashlib.sha256(body).hexdigest()
            and record['inode'] > 0 and record['device'] > 0, 'current CRI log differs')
        self.save('application-'+uid+'.cri', body)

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
        created = json.loads(raw)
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
            for pod in rows:
                uid = pod['metadata']['uid']
                if uid not in self.cri and pod['status']['phase'] == 'Running':
                    self.bind(pod)
            if len(self.cri) == self.count and not self.runc:
                self.runc_identity('before')
            if not self.warming:
                self.sample('running')
            time.sleep(1)
        else:
            raise TimeoutError('Owned stress completion expired')

        terminal_cpu = None if self.warming else self._worker_cpu()
        for pod in rows:
            self.collect_log(pod)
        bounds = {}
        if not self.warming:
            self.sample('terminal', terminal_cpu=terminal_cpu)
            bounds = cpu_window(self.samples, before, poll_after)
        require(len(self.cri) == self.count
                and (self.warming or set(self.pod_uids) <= self.cpu_seen),
                'incomplete current runtime or CPU Pod coverage')
        self.completed = self.count
        self.observed_elapsed_ns = poll_after-before if not self.warming else None
        self.ready()
        self.runc_identity('after')
        self.save('completed.json', canonical_json({'job': final, 'pods': rows,
            'timing': None if self.warming else {
                **bounds, 'clock': 'Continuum owner CLOCK_MONOTONIC_RAW',
                'scope': 'submission until observed current Job+Pod completion',
                'submission_before_ns': before, 'terminal_before_ns': poll_before,
                'terminal_after_ns': poll_after,
                'last_incomplete_before_ns': last_incomplete,
                'observed_elapsed_ns': poll_after-before,
                'cpu_clock_equivalence': False}}))

    def warmup(self):
        """Run and remove the separate historical cache Job before the measured baseline."""
        self.warming = True
        self.execute()
        self.save('runtime-proof.json', canonical_json({'job_uid': self.uid,
            'nodes': self.nodes, 'pods': self.cri, 'processes': self.processes, 'runc': self.runc}))
        self.cleanup()
        require(time.monotonic()+10 < self.deadline, 'settling budget expired')
        time.sleep(10)
        self.save('settled.json', canonical_json({'deleted': True, 'settle_seconds': 10}))
        self.warming, self.uid, self.attempted = False, None, False
        self.pod_uids, self.cri, self.processes, self.runc = {}, {}, {}, {}
        self.exit_phases.clear()
        self.completed = 0

    def cleanup(self):
        """Never adopt a lost create reply; delete only the confirmed Job UID."""
        remaining = self.deadline
        try:
            self._cleanup()
        finally:
            self.deadline = remaining

    def _cleanup(self):
        """Allow a separate bounded teardown without extending the overall run deadline."""
        if ('warmup-' if self.warming else '')+'cleanup.json' in self.artifacts:
            return
        if not self.attempted:
            return
        require(self.uid is not None, 'unconfirmed create cleanup')
        self.deadline = time.monotonic()+120
        if self.get_job() is not None:
            self.kube('delete', '--raw', '/apis/batch/v1/namespaces/default/jobs/'+self.name,
                '-f', '-', payload=canonical_json(shared._delete_options(self.uid)))
        sandboxes = {row['sandbox_id'] for row in self.cri.values()}
        while time.monotonic() < self.deadline:
            if (self.get_job() is None and not self.pods(deleting=True)
                    and self._cri_absent(sandboxes) and self._processes_absent()):
                self.save('cleanup.json', canonical_json({'job_uid': self.uid,
                    'pod_uids': self.pod_uids, 'sandboxes': sorted(sandboxes), 'absent': True}))
                return
            time.sleep(.5)
        raise TimeoutError('Owned stress cleanup unverified')

    def _cri_absent(self, sandboxes):
        """Track late sandboxes across polls and include exited containers."""
        rows = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'pods', '-o', 'json')))['items']
        require(isinstance(rows, list), 'invalid sandbox inventory')
        uids = set(self.pod_uids.values())
        token = self.labels['continuum.io/run']
        scoped = set()
        for row in rows:
            metadata = row.get('metadata', {})
            if (row['id'] in sandboxes or metadata.get('uid') in uids
                    or row.get('labels', {}).get('continuum.io/run') == token
                    or (metadata.get('namespace') == 'default'
                        and re.fullmatch(re.escape(self.name)+r'-[a-z0-9]{1,16}',
                                         metadata.get('name', '')))):
                scoped.add(row['id'])
        if scoped:
            sandboxes.update(scoped)
            return False
        containers = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json')))['containers']
        return not control.dense_owned_containers(containers, self.name, uids, sandboxes,
            {row['container_id'] for row in self.cri.values()})

    def _processes_absent(self):
        """Check the observed application and shim generations on the original boot."""
        processes = [{'pid': row['host_pid'], 'start_ticks': row['start_ticks']}
                     for row in self.processes.values()]
        processes.extend({'pid': row['pid'], 'start_ticks': row['start_ticks']}
                         for row in self.runc.get('shims', {}).values())
        if not processes:
            return True
        gone = json.loads(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', control.NATIVE),
            payload=canonical_json({'action': 'gone', 'processes': processes})))
        alive = gone['alive']
        require(gone['boot_id'] == self.nodes[self.worker.vm_id]['boot_id']
                and isinstance(alive, list) and gone['absent'] is (not alive),
                'cleanup process absence differs')
        return gone['absent']


# Established dispatcher interface.
# pylint: disable-next=too-many-positional-arguments
def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Keep primary failure and independent workload cleanup in the portable result."""
    del runner
    run, cause, detail = None, None, None
    images, placements = (), ()
    status, cleanup, cleanup_detail = 'invalid_input', 'not_started', None
    try:
        directory = Path(directory)
        require(re.fullmatch('[0-9a-f]{32}', directory.name), 'invocation token differs')
        owner, controller, worker, declarations = planned_scope(experiment, plan)
        guests, bound = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                             owner, declarations)
        image = bound['worker'][1]
        (directory/'benchmark').mkdir(mode=0o700)
        run = _Run(directory, deployment, guests[controller], guests[worker],
                   image.immutable_ref, image.identity.config_digest)
        run.save('protocol.json', canonical_json({'options': OPTIONS,
            'resources': 'absent requests/limits; baked CMD unchanged; TIMEOUT=60s',
            'preparation': 'verified pre-pull; one TIMEOUT=10 cache Pod; delete; settle 10s',
            'producer_change': 'explicit completions=parallelism=8/backoffLimit=0',
            'scope': 'maintained one-worker development control; no full R07/scientific claim'}))
        status = 'launch_failed'
        run.command(run.worker, ('sudo', '-n', 'crictl', 'pull', run.reference), timeout=120)
        inspected = json.loads(run.command(run.worker,
            ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', run.reference)))
        check_cri_image(inspected, run.reference, run.config_digest)
        images = ({'role': 'worker', 'vm_id': worker, 'staged_ref': run.reference,
            'source_ref': declarations['worker'].source_ref,
            'manifest_digest': image.identity.manifest_digest,
            'config_digest': image.identity.config_digest,
            'observed_image_id': inspected['status']['id']},)
        placements = ({'role': 'worker', 'vm_id': worker, 'guest_name': run.worker.name,
                       'runtime_node': shared._hostname(run.worker)},)
        status = 'execution_failed'
        run.warmup()
        run.execute()
        run.save('runtime-proof.json', canonical_json({'job_uid': run.uid,
            'nodes': run.nodes, 'pods': run.cri, 'processes': run.processes, 'runc': run.runc}))
        status = 'succeeded'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
    finally:
        if run is not None:
            try:
                run.save('cpu-samples.json', canonical_json({'samples': run.samples,
                    'scope': 'discrete Metrics API scrapes; no CPU/owner clock equivalence',
                    'worker_cpu': 'whole guest /proc/stat ticks including background and sampling; '
                                  'worker and owner CLOCK_MONOTONIC_RAW brackets'}))
            except BaseException as error:
                if cause is None:
                    cause, detail = error, str(error)
                    status = 'missing_required_data'
                else:
                    cause.add_note('CPU persistence: '+str(error))
            try:
                run.cleanup()
                cleanup = 'succeeded'
            except BaseException as error:
                cleanup, cleanup_detail = 'failed', str(error)
    evidence = execution.BenchmarkExecution('stress', dict(OPTIONS), ROLES,
        dict(run.artifacts) if run else {}, images, placements,
        {'applications.requested': 8,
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
