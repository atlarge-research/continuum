"""Replay a moved CPU stress result with the original procedure and no guest access."""

# Share the live procedure's checks, replacing only transport, storage, waits and clock readings.
# pylint: disable=protected-access
from collections import defaultdict, deque
from pathlib import Path
import re
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, integer, require, timestamp
from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.inputs import Inputs
from modules.benchmarks.stress.kata import KataRuntime
from modules.software.kube_kata import artifact


def _ledger(raw):
    """Match reservation numbers to a feasible completion order before reading streams."""
    require(raw.endswith(b'\n') and 1 <= raw.count(b'\n') <= 1536,
            'stress command count or framing differs')
    rows, prior = [], {}
    issued = 0
    for line in raw[:-1].split(b'\n'):
        record = decode(line)
        match = re.fullmatch(r'(?:warmup-)?command-([0-9]{4})', record['receipt'])
        require(match, 'stress command name differs')
        number, vm_id = int(match[1]), integer(record['vm_id'])
        # One binding thread per worker. By this completion all earlier reservations
        # exist, so the same VM's next command must be numbered above that prefix.
        require(number > prior.get(vm_id, 0), 'overlapping commands on one VM')
        issued = max(issued, number)
        prior[vm_id] = issued
        rows.append((number, vm_id, line+b'\n'))
    return rows


class _StoredRun(runtime._Run):
    """Use sealed responses only and compare each regenerated record byte for byte."""

    def __init__(self, inputs):
        options = inputs.result['resolved_inputs']
        super().__init__(Path(inputs.token), None, inputs.controller, inputs.workers,
                         inputs.reference, inputs.config_digest, options['pods'],
                         vcpus=inputs.experiment.infrastructure.resources[0].spec.cores,
                         deadline=420)
        if options['runtime'] != 'runc':
            hashes = {runtime.kata.QEMU: artifact.QEMU_SHA256,
                      runtime.kata.SHIM: artifact.SHIM_SHA256}
            if options['runtime'] == 'kata-fc':
                hashes[runtime.kata.FC_EXECUTABLE] = runtime.kata.FIRECRACKER_SHA256
            owner, reference = inputs.collector()
            self.kata = KataRuntime(hashes, owner, reference, options['runtime'])
        self.inputs = inputs
        self.commands = _ledger(inputs.read('commands.jsonl'))
        self.expected_line = None
        self.batch = None
        self.waited = 0
        self.deleted = set()
        self.identities = set()
        self.warmup_ticks = {}

    def _now(self):
        return self.waited

    def _pause(self, seconds):
        # Only minimum mandatory waits are known. Transport and scheduler delays are not.
        self.waited += seconds

    def _stamp(self, field_name, node=None):
        timing = self.inputs.timing
        position = len(self.samples)
        if field_name in ('owner_before_ns', 'owner_after_ns'):
            row = self.inputs.samples[position]
            return (row if node is None else row['worker_cpu'][node])[field_name]
        if field_name == 'submission_before_ns':
            return timing[field_name]
        remaining = len(self.inputs.samples)-position
        if remaining == 1:
            return timing[field_name.replace('poll_', 'terminal_')]
        if remaining == 2 and field_name == 'poll_before_ns':
            return timing['last_incomplete_before_ns']
        # The procedure discards all warmup and earlier incomplete poll readings.
        return None

    def _write(self, name, raw, *, append=False):
        if append:
            require(name == 'commands.jsonl' and raw == self.expected_line,
                    f'stress command {self.serial} differs')
        else:
            require(self.inputs.read(name) == raw, 'stress artifact differs: '+name)
        self.artifacts[name] = 'benchmark/'+name

    def _command_name(self, guest):
        if self.batch is None:
            number, vm_id, line = self.commands[self.serial-1]
            require(number == self.serial, 'stress sequential command order differs')
        else:
            number, vm_id, line = self.batch.popleft()
        require(vm_id == guest.vm_id, 'stress command VM differs')
        self.expected_line = line
        return f'command-{number:04d}'

    def _capture(self, name, guest, arguments, *, payload, timeout):
        del guest, payload, timeout
        label = ('warmup-' if self.warming else '')+name
        output = self.inputs.read(label+'.stdout')
        error = self.inputs.read(label+'.stderr')
        if arguments[:4] == ('sudo', '-n', 'crictl', 'pull'):
            require(output == f'Image is up to date for {self.config_digest}\n'.encode(),
                    'stress pre-pull acknowledgment differs')
        # The shared command path regenerates the exact successful ledger row.
        return 0, output, error

    def _observe_workers(self, pending, observe):
        """Replay a concurrent binding block serially, never crossing a controller poll."""
        groups = defaultdict(deque)
        numbers = []
        for row in self.commands[self.serial:]:
            number, vm_id, _ = row
            if vm_id == self.controller.vm_id:
                break
            groups[vm_id].append(row)
            numbers.append(number)
        require(sorted(numbers) == list(range(self.serial+1, self.serial+len(numbers)+1)),
                'stress binding command range differs')
        for node, pods in pending.items():
            self.batch = groups.pop(self.hosts[node].vm_id)
            observe(node, pods)
            require(not self.batch, 'extra stress worker commands')
        self.batch = None
        require(not groups, 'unexpected stress binding worker')

    def check_job(self, record):
        super().check_job(record)
        spec, uid = record['spec'], record['metadata']['uid']
        require({'selector', 'completionMode', 'suspend'} <= spec.keys()
                and runtime.shared._matches_labels(spec['template']['metadata'],
                                                   self._job_labels(uid)),
                'missing stress Job defaults or labels')

    def _finished_job(self, record, *, deleting):
        self.check_job(record)
        metadata = dict(record['metadata'])
        stamp = metadata.pop('deletionTimestamp', None)
        if deleting:
            require(isinstance(stamp, str) and timestamp(stamp) > 0, 'missing Job deletion time')
        else:
            require(stamp is None, 'stress Job already deleting')
        require(runtime.job_complete({**record, 'metadata': metadata}, self.count),
                'stress terminal Job changed during cleanup')

    def _guest_ids(self, record):
        """Keep guest UUIDs and the reported software versions stable across both Jobs."""
        require(record['kind'] == 'List' and record['apiVersion'] == 'v1'
                and isinstance(record['items'], list), 'stress Node list differs')
        guests = {runtime.shared._hostname(g): g for g in (self.controller, *self.workers)}
        seen = set()
        for row in record['items']:
            guest = guests.pop(row['metadata']['name'])
            ready = [c['status'] for c in row['status']['conditions'] if c['type'] == 'Ready']
            require(row['kind'] == 'Node' and row['apiVersion'] == 'v1'
                    and row['metadata'].get('deletionTimestamp') is None and ready == ['True'],
                    'stress Node type or readiness differs')
            info = row['status']['nodeInfo']
            versions = {k: info[k] for k in (
                'architecture', 'operatingSystem', 'osImage', 'kernelVersion',
                'containerRuntimeVersion', 'kubeletVersion', 'kubeProxyVersion')}
            require(all(isinstance(v, str) and v and v == v.strip() and v.isprintable()
                        for v in versions.values())
                    and getattr(guest, 'versions', versions) == versions,
                    'stress guest versions missing or changed')
            guest.versions = versions
            value = info['systemUUID']
            require(runtime.shared._uid(value) and UUID(value).int and value not in seen
                    and getattr(guest, 'uuid', value) == value, 'stress guest UUID differs')
            guest.uuid = value
            seen.add(value)
        require(not guests, 'missing stress guest UUID')

    def kube(self, *arguments, **kwargs):
        raw = super().kube(*arguments, **kwargs)
        if arguments[:2] == ('get', 'nodes'):
            self._guest_ids(decode(raw))
        elif arguments[:2] == ('get', 'runtimeclass'):
            record = decode(raw)
            require(record['kind'] == 'RuntimeClass' and record['apiVersion'] == 'node.k8s.io/v1',
                    'stress RuntimeClass type differs')
        elif arguments[0] == 'delete':
            self._finished_job(decode(raw), deleting=True)
            self.deleted.add(self.uid)
        return raw

    def get_job(self):
        record = super().get_job()
        if self.completed:
            if record is None:
                require(self.uid in self.deleted, 'stress Job disappeared without owned deletion')
            else:
                self._finished_job(record, deleting=self.uid in self.deleted)
        return record

    def pods(self, *, deleting=False):
        rows = super().pods(deleting=deleting)
        require(all(runtime.shared._matches_labels(pod['metadata'], self._job_labels(self.uid))
                    for pod in rows), 'stress Pod controller labels differ')
        if deleting:
            require(len(self.pod_uids) == self.count, 'new stress Pod during deletion')
            for pod in rows:
                uid = pod['metadata']['uid']
                require(self.assigned[uid] == pod['spec']['nodeName'],
                        'stress cleanup Pod moved')
                self._check_spec(pod['spec'], pod=True)
                self._check_status(uid, pod['status'])
        return rows

    def _probe_absent(self, worker, processes):
        boot = self.nodes[worker.vm_id]['boot_id']
        observed = {(boot, p['pid']): p['start_ticks'] for p in processes}
        if not self.warming:
            require(all(tick > self.warmup_ticks.get(key, 0) for key, tick in observed.items()),
                    'stress process generation reused')
        absent = super()._probe_absent(worker, processes)
        if self.warming and absent:
            self.warmup_ticks.update(observed)
        return absent

    def _inventory(self, worker, *, containers=False):
        rows = super()._inventory(worker, containers=containers)
        if not self.warming:
            token = self.inputs.token
            require(not any(runtime._owned_cri(row, 'stress-warmup-'+token, token+'-warmup',
                                                self.identities) for row in rows),
                    'warmup identity returned in CRI inventory')
        return rows

    def cleanup(self):
        current = [self.uid, *self.cri]
        for binding in self.cri.values():
            current.extend((binding['container_id'], binding['sandbox_id']))
        require(len(current) == len(set(current)) and not self.identities.intersection(current),
                'stress Job or container identity reused')
        super().cleanup()
        self.identities.update(current)
        self.identities.update(self.sandboxes)
        self.identities.update(self.late_containers)

    def verify(self):
        """Reissue each phase against local bytes and reject unconsumed evidence."""
        options = self.inputs.result['resolved_inputs']
        self.save('protocol.json', canonical_json(runtime.protocol(options, len(self.workers))))
        for worker in self.workers:
            self._prepare_image(worker)
        self.warmup()
        self.execute()
        self.save_proof()
        if self.kata is not None:
            collectors = {row['collector'] for row in self.kata.workers.values()}
            require(len(collectors) == len(self.workers), 'stress collector identity reused')
        self.save('cpu-samples.json', canonical_json(runtime.cpu_series(self.samples)))
        self.cleanup()
        expected = self.inputs.result['artifacts'].keys() - {
            'experiment.lock', 'infrastructure.invocation', 'infrastructure.guest_known_hosts'}
        require(self.serial == len(self.commands) and self.artifacts.keys() == expected,
                'unconsumed stress commands or artifacts')


def _coverage(samples, names):
    distinct = dict.fromkeys(names, 0)
    repeats = gaps = 0
    for sample in samples:
        for name, row in sample['records'].items():
            if name in distinct:
                if row['duplicate']:
                    repeats += 1
                else:
                    distinct[name] += 1
        gaps += sum(gap['name'] in distinct for gap in sample['gaps'])
    return {'distinct': distinct, 'repeats': repeats, 'apparent_gaps': gaps}


def verified_inputs(directory):
    """Return checked native inputs and their summary from the same complete replay."""
    inputs = Inputs(directory)
    run = _StoredRun(inputs)
    run.verify()
    timing = inputs.timing
    report = {
        'status': 'discrete_samples_verified',
        'continuous_coverage': False, 'scientific_qualified': False,
        'run_id': inputs.result['run_id'], 'lock_sha256': inputs.result['lock_sha256'],
        'runtime': run.runtime, 'pods': run.completed, 'workers': len(run.workers),
        'native_commands': run.serial, 'cpu_samples': len(run.samples), 'timing': timing,
        'poll_width_ns': timing['terminal_after_ns']-timing['last_incomplete_before_ns'],
        'worker_scrapes': _coverage(run.samples, run.hosts),
        'pod_scrapes': _coverage(run.samples, run.pod_uids),
        'missing_pod_entries': sum(len(row['missing_pods']) for row in run.samples),
    }
    return inputs, report


def replay(directory):
    """Report observed completion and discrete CPU coverage only after full native replay."""
    try:
        return verified_inputs(directory)[1]
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            OverflowError) as error:
        return {'continuous_coverage': False, 'scientific_qualified': False, 'status': 'held',
                'reason': (str(error) or type(error).__name__)[:512]}
