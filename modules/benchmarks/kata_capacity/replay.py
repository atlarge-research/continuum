"""Replay a moved stock Kata capacity attempt with no guest or host access."""

from pathlib import Path

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_sleep
from modules.benchmarks.analysis import decode, require, timestamp
from modules.benchmarks.kata_capacity import runtime
from modules.benchmarks.kube_kata_inputs import KubeKataInputs


class _StoredRun(runtime.CapacityRun):
    """Run the same procedure with a sealed command stream and a logical clock."""

    def __init__(self, inputs):
        worker, = inputs.workers
        super().__init__(Path(inputs.token), None, inputs.controller, worker, inputs.reference,
                         inputs.config_digest, {}, '', '')
        self.inputs = inputs
        ledger = inputs.read('commands.jsonl')
        require(ledger.endswith(b'\n') and 1 <= ledger.count(b'\n') <= 4096,
                'Capacity command count or framing differs')
        self.commands = ledger[:-1].split(b'\n')
        self.samples = inputs.document('observations.json')
        require(isinstance(self.samples, list) and len(self.samples) == len(runtime.WAIT_POINTS),
                'Expected a complete capacity observation schedule')
        self.elapsed = 0.0
        self.deleted = None
        self.worker_slots = None
        self.sandbox_pods = {}
        self.container_sandboxes = {}

    def _now(self):
        return self.elapsed

    def _pause(self, seconds):
        # Account for required waits only. Native command durations are unknown.
        self.elapsed += seconds

    def sample(self, slots, started):
        """Check the recorded elapsed time without inferring one from file timestamps."""
        index = len(self.observations)
        elapsed = self.samples[index]['elapsed_seconds']
        require(isinstance(elapsed, float) and self.elapsed <= elapsed < runtime.OBSERVATION_LIMIT
                and (not index or self.observations[-1]['elapsed_seconds'] < elapsed),
                'Capacity observation time differs')
        self.elapsed = elapsed
        super().sample(slots, started)

    def save(self, name, raw, *, artifact_role=None):
        """Compare generated documents after the procedure to preserve the first failure."""
        require(artifact_role is None and name not in self.artifacts, 'Repeated capacity document')
        self.artifacts[name] = raw
        return raw

    def _nodes(self, resource, body):
        rows = [body]
        if resource == 'node':
            require(body['metadata']['name'] == self.worker_name, 'Capacity worker differs')
        else:
            require(body['kind'] == 'List' and body['apiVersion'] == 'v1',
                    'Capacity Node list differs')
            rows = body['items']
            require(len({n['metadata']['uid'] for n in rows}) == 2
                    and len({n['status']['nodeInfo']['bootID'] for n in rows}) == 2,
                    'Capacity nodes share an identity')
        for node in rows:
            status, meta = node['status'], node['metadata']
            ready = [c['status'] for c in status['conditions'] if c['type'] == 'Ready']
            require(node['kind'] == 'Node' and node['apiVersion'] == 'v1'
                    and status['capacity']['cpu'] == '8' and ready == ['True']
                    and not meta.get('deletionTimestamp'), 'Capacity Node readiness differs')
            if meta['name'] == self.worker_name:
                ips = [a['address'] for a in status['addresses'] if a['type'] == 'InternalIP']
                slots = status['capacity']['pods']
                require(ips == [self.worker.ip] and slots == status['allocatable']['pods']
                        and self.worker_slots in (None, slots), 'Capacity worker or slots differ')
                self.worker_slots = slots

    def _controller_reply(self, args, output):
        if not output:
            require(args[:2] == ('get', 'job'), 'Empty capacity API reply')
            return
        body = decode(output)
        if args[:2] == ('get', 'runtimeclass'):
            metadata = body['metadata']
            require(body['kind'] == 'RuntimeClass' and body['apiVersion'] == 'node.k8s.io/v1'
                    and metadata['name'] == self.runtime
                    and self.class_uid in (None, metadata['uid']),
                    'Capacity RuntimeClass identity differs')
            self.class_uid = metadata['uid']
        elif args[:2] in (('get', 'node'), ('get', 'nodes')):
            self._nodes(args[1], body)
        elif args[:2] == ('get', 'job'):
            if self.deleted is None:
                # The live cleanup path may delete a known Job despite a policy change.
                kube_sleep.check_job(body, self.request, self.job_uid)
            else:
                require(body['metadata']['deletionTimestamp'] == self.deleted,
                        'Capacity Job deletion timestamp changed')
        elif args[:2] == ('delete', '--raw'):
            kube_sleep.job_identity(body, self.request, self.job_uid)
            metadata = body['metadata']
            require(metadata.get('deletionTimestamp') and isinstance(metadata['finalizers'], list)
                    and 'foregroundDeletion' in metadata['finalizers'], 'Unconfirmed Job deletion')
            self.deleted = metadata['deletionTimestamp']
            timestamp(self.deleted)

    def command(self, guest, arguments, *, payload=None, timeout=30, stream_limit=None):
        """Require the exact next successful command, payload, output and stderr policy."""
        del timeout
        self.serial += 1
        name = f'command-{self.serial:04d}'
        expected = {'receipt': name, 'vm_id': guest.vm_id, 'argv': list(arguments), 'returncode': 0}
        require(self.serial <= len(self.commands)
                and self.commands[self.serial-1] == canonical_json(expected),
                'Capacity command differs: '+name)
        read = self.inputs.read
        if payload is not None:
            require(read(name+'.stdin') == payload, 'Capacity command payload differs')
        out = read(name+'.stdout', stream_limit)
        error = read(name+'.stderr', stream_limit)
        controller = guest is self.controller
        require(not error or (controller and runtime.kata.accept_kubectl_trace_stderr(error)),
                'Unexpected capacity command stderr')
        if controller:
            self._controller_reply(arguments[3:], out)
        elif arguments[:3] == ('sudo', '-n', '/usr/bin/test'):
            require(not out, 'Unexpected KVM probe output')
        elif arguments[3:4] == ('pull',):
            require(out == f'Image is up to date for {self.config_digest}\n'.encode(),
                    'Capacity pull acknowledgment differs')
        elif arguments[0] != '/usr/bin/cat':
            decode(out)  # Reject duplicate fields before using the live CRI checks.
        return out

    def _sandbox(self, sid, labels):
        uid = labels['io.kubernetes.pod.uid']
        require(uid in self.pod_names and labels['io.kubernetes.pod.name'] == self.pod_names[uid]
                and labels['io.kubernetes.pod.namespace'] == 'default'
                and labels.get('continuum.io/run', self.directory.name) == self.directory.name
                and self.sandbox_pods.setdefault(sid, uid) == uid,
                'Capacity CRI Pod identity differs')
        return uid

    def inventory(self):
        """Bind every observed generation to the same Pod through the final empty lists."""
        sandboxes, containers = super().inventory()
        for row in sandboxes:
            labels = row['labels']
            uid = self._sandbox(row['id'], labels)
            meta = row['metadata']
            require(meta['uid'] == uid and meta['name'] == self.pod_names[uid]
                    and meta['namespace'] == 'default' and row['runtimeHandler'] == self.runtime
                    and labels['continuum.io/run'] == self.directory.name
                    and all(labels.get(k, self.name) == self.name
                            for k in ('job-name', 'batch.kubernetes.io/job-name'))
                    and all(labels.get(k, self.job_uid) == self.job_uid
                            for k in ('controller-uid', 'batch.kubernetes.io/controller-uid')),
                    'Capacity sandbox identity differs')
        for row in containers:
            sid = row['podSandboxId']
            self._sandbox(sid, row['labels'])
            require(self.container_sandboxes.setdefault(row['id'], sid) == sid
                    and row['metadata']['name'] == row['labels']['io.kubernetes.container.name']
                    == 'empty' and row['imageRef'] in (self.reference, self.config_digest)
                    and row['image']['image'] in (self.reference, self.config_digest),
                    'Capacity container identity differs')
        return sandboxes, containers

    def verify(self):
        """Require complete consumption, UID-bound deletion and recalculated observations."""
        self.record_protocol()
        slots, image_id = self.prepare_worker()
        result = self.inputs.result
        require(image_id == result['observed_images'][0]['observed_image_id'],
                'Observed capacity image differs')
        self.create()
        self.observe(slots)
        require(self.cleanup() == 'succeeded' and self.deleted
                and self.sandbox_pods.keys() == self.sids, 'Capacity cleanup is incomplete')
        for role, raw in self.artifacts.items():
            require(self.inputs.read(role) == raw, 'Capacity document differs: '+role)
        require(self.serial == len(self.commands)
                and self.inputs.cache.keys() == result['artifacts'].keys(),
                'Unconsumed capacity commands or evidence')
        counts, metrics = runtime.summarize(self.observations)
        require(canonical_json(result['counts']) == canonical_json(counts)
                and canonical_json(result['metrics']) == canonical_json(metrics),
                'Capacity summary differs')
        passed = runtime.qualifies(self.observations)
        outcome = ({'status': 'succeeded', 'detail': None} if passed else
                   {'status': 'missing_required_data', 'detail': runtime.UNCONFIRMED})
        require(result['outcome'] == outcome and result['acceptance']['passed'] == passed,
                'Capacity outcome differs')
        report = {'run_id': result['run_id'], 'lock_sha256': result['lock_sha256'],
                  'native_commands': self.serial, 'scientific_qualified': False}
        if not passed:
            return {**report, 'status': 'held', 'reason': runtime.UNCONFIRMED}
        return {**report, 'status': 'stock_slots_verified', 'pod_slots': slots,
                'observations': self.observations}


def replay(directory):
    """Return observed slot evidence only for a complete, clean and attributed attempt."""
    try:
        # Capacity records six full inventories and up to two cleanup intervals.
        # Each of 4096 commands has two streams. Only create and delete take stdin.
        inputs = KubeKataInputs(directory, procedure='kata_capacity', roles=runtime.ROLES,
            planned_scope=runtime.planned_scope, max_bytes=128*1024**2, max_artifacts=8202)
        require(canonical_json(inputs.result['resolved_inputs']) == canonical_json(runtime.OPTIONS),
                'Capacity options differ')
        return _StoredRun(inputs).verify()
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            OverflowError) as error:
        return {'status': 'held', 'reason': (str(error) or type(error).__name__)[:512],
                'scientific_qualified': False}
