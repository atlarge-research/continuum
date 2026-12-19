"""Replay the exact two-Job procedure from a moved one-worker result."""

# Reuse the precise worker-side stderr policy of the live transport.
# pylint: disable=protected-access
from pathlib import Path

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_sleep, kube_sleep_cache, kube_sleep_runtime
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.kube_kata_inputs import KubeKataInputs, StoredCommands
from modules.benchmarks.mem_usage import admission, membership


class StoredWorkerMixin:
    """Replace guest transport, waits and storage on a concrete cached workload."""

    procedure: kube_sleep_runtime.WorkerProcedure
    measurement_role: str
    verified_status: str
    max_artifacts: int

    def __init__(self, inputs):
        worker, = inputs.workers
        software, = inputs.experiment.software
        hashes, owner, collector = inputs.kata_inputs()
        super().__init__(Path(inputs.token), None, inputs.controller, worker, inputs.reference,
                         inputs.config_digest, hashes, collector, owner,
                         runtime=software.config['runtime'],
                         snapshotter=software.config['runtime_filesystem'])
        self.inputs = inputs
        self.commands = StoredCommands(inputs)
        self.elapsed = 0.0
        pin = admission.software_image(inputs.experiment, inputs.plan, 'pause')
        authority, mapped = inputs.registry(pin)
        repository = (mapped or pin.local_name).partition(':')[0]
        self.pause = f'{authority}/{repository}@{pin.source_manifest_digest}'
        self.deletions = {}
        # Look ahead only to exclude conflicting identities in earlier records.
        # Both documents must be regenerated independently from the native replies.
        self.warm = inputs.document('warmup.json')
        measured = inputs.document(self.measurement_role)
        pairs = measured['pairs']
        pod_count = self.job(warmup=False)['spec']['parallelism']
        require(isinstance(pairs, dict) and len(pairs) == pod_count
                and all(isinstance(p, list) and len(p) == 2 for p in pairs.values()),
                'Recorded sleep pairs differ')
        self.jobs = {self.warm['job_uid'], measured['job_uid']}
        self.pairs = {self.warm['pod_uid']: (self.warm['container_id'], self.warm['sandbox_id']),
                      **pairs}
        self.tasks = {key for pair in self.pairs.values() for key in pair}

    def _now(self):
        return self.elapsed

    def _pause(self, seconds):
        # Account for required waits only. The ledger contains no SSH durations.
        self.elapsed += seconds

    def save(self, name, raw, *, artifact_role=None):
        """Check regenerated documents byte for byte without modifying the result."""
        label = self.measurement_role.removesuffix('.json').capitalize()
        require(artifact_role is None and name not in self.artifacts
                and self.inputs.read(name) == raw, f'{label} document differs: {name}')
        self.artifacts[name] = raw
        return raw

    def command(self, guest, arguments, *, payload=None, timeout=30, stream_limit=None):
        """Read only the next invocation and accept only its documented warnings."""
        del timeout
        out, error = self.commands.read(guest, arguments, payload, stream_limit)
        self.serial = self.commands.count
        if error:
            accepted = (guest is self.controller and arguments[0] == '/usr/bin/kubectl'
                        and kata.accept_kubectl_trace_stderr(error)
                        or guest is self.worker and kata._ctr_registry_warnings(
                            arguments, error, snapshotter=self.snapshotter))
            require(accepted, 'Unexpected sleep command stderr')
        if guest is self.controller:
            if arguments[3:5] == ('get', 'nodes') and not self.node_identities:
                # A moved result retains the reported UUIDs. Physical placement is a separate check.
                nodes = decode(out)['items']
                for machine in (self.controller, self.worker):
                    name = machine.name.replace('_', '')
                    node, = (n for n in nodes if n['metadata']['name'] == name)
                    machine.uuid = node['status']['nodeInfo']['systemUUID']
            if arguments[3:5] in (('get', 'job'), ('delete', '--raw')) and out:
                self._job_reply(arguments[3], decode(out))
        elif arguments[7:] == ('tasks', 'list'):
            ids = {row.split()[0] for row in out.decode().splitlines()[1:] if row.strip()}
            expected = self.cids | self.sids if self.attempted else set()
            require(ids & self.tasks == expected, 'Workload task outside its phase')
        return out

    def _job_reply(self, operation, job):
        """Check policy and progress even on the live path's identity-only cleanup reads."""
        proof = self.measurement_role if self.cache else 'warmup.json'
        if not self.job_uid or proof not in self.artifacts:
            return
        kube_sleep.admitted_job(job, self.request, self.job_uid)
        if operation == 'delete':
            self.deletions[self.job_uid] = job['metadata']['deletionTimestamp']
        elif self.job_uid in self.deletions:
            require(job['metadata']['deletionTimestamp'] == self.deletions[self.job_uid],
                    'Job deletion timestamp changed')
        elif self.cache:
            kube_sleep.check_job(job, self.request, self.job_uid)
            require(all(integer(job['status'][key]) == self.request['spec']['parallelism']
                        for key in ('active', 'ready')), 'Measured Job lost readiness')
        else:
            _, complete = kube_sleep_cache.accounting(job, self.warm)
            require(complete, 'Warmup Job lost completion')

    def assigned(self):
        """Exclude future or retired workload identities from every background snapshot."""
        pods, version = super().assigned()
        for pod in pods:
            meta = pod['metadata']
            if self.attempted and meta['uid'] in self.pod_names:
                continue
            require(meta['uid'] not in self.pairs
                    and not kube_sleep.candidate_labels(self, meta.get('labels', {}),
                                                        meta['namespace'])
                    and all(r['uid'] not in self.jobs for r in meta.get('ownerReferences', [])),
                    'Workload Pod among background Pods')
            for key in ('containerStatuses', 'initContainerStatuses', 'ephemeralContainerStatuses'):
                for status in pod['status'].get(key, []):
                    cid = status.get('containerID', '').removeprefix('containerd://')
                    require(cid not in self.tasks, 'Workload task in background Pod')
        return pods, version

    def _remember_pod(self, pod):
        super()._remember_pod(pod)
        if self.job_uid in self.deletions:
            self._check_pod(pod)

    def _track(self, sandboxes, containers):
        """Keep exact ownership through termination even when one list empties first."""
        for sandbox, rows in ((True, sandboxes), (False, containers)):
            for row in rows:
                uid = row['labels']['io.kubernetes.pod.uid']
                if (uid not in self.pairs and row['id'] not in self.tasks
                        and row.get('podSandboxId') not in self.tasks):
                    continue
                require(self.attempted, 'CRI workload outside its phase')
                membership.cri_owner(self, row, sandbox=sandbox)
                cid, sid = self.pairs[uid]
                if sandbox:
                    require(row['id'] == sid, 'CRI sandbox changed')
                else:
                    require(row['id'] == cid and row['podSandboxId'] == sid,
                            'CRI application or sandbox changed')
        return super()._track(sandboxes, containers)

    def verify(self):
        """Derive both image references from the lock and check every command and artifact."""
        result = self.inputs.result
        proof, observed = self.procedure.prepare(self, self.pause)
        require(observed == result['observed_images'][0]['observed_image_id'],
                'Observed sleep image differs')
        measured = self.procedure.measure(self, proof)
        removed, detail = kube_sleep_runtime.cleanup(self, proof)
        require(removed == 'succeeded', detail or 'Sleep cleanup is incomplete')
        require(self.deletions.keys() == self.jobs, 'Expected both Job deletions')
        require(set(self.artifacts) == set(self.procedure.roles)-{'commands.jsonl'},
                'Incomplete regeneration of sleep procedure documents')
        count = self.commands.finish()
        counts, metrics = self.procedure.summarize(measured)
        require(canonical_json(result['counts']) == canonical_json(counts)
                and canonical_json(result['metrics']) == canonical_json(metrics),
                'Sleep summary differs')
        return {'status': self.verified_status, 'scientific_qualified': False,
                'run_id': result['run_id'], 'lock_sha256': result['lock_sha256'],
                'native_commands': count, 'measurement': measured}

    @classmethod
    def verified_inputs(cls, directory):
        """Check the lock and native evidence before exposing any derived measurement."""
        procedure = cls.procedure
        inputs = KubeKataInputs(directory, procedure=procedure.descriptor.name,
            roles=procedure.roles, planned_scope=procedure.planned_scope,
            max_bytes=192*1024**2, max_artifacts=cls.max_artifacts)
        result = inputs.result
        options = procedure.protocol(inputs.experiment.benchmark.config['runtime'])
        require(result['acceptance']['passed'] is True
                and result['outcome'] == {'status': 'succeeded', 'detail': None}
                and canonical_json(result['resolved_inputs']) == canonical_json(options),
                'Sleep outcome or options differ')
        run = cls(inputs)
        report = run.verify()
        return inputs, run.node_identities, report

    @classmethod
    def replay(cls, directory):
        """Withhold measurements on any missing or inconsistent native input."""
        try:
            return cls.verified_inputs(directory)[2]
        except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError,
                RecursionError, ArithmeticError) as error:
            return {'status': 'held', 'reason': (str(error) or type(error).__name__)[:512],
                    'scientific_qualified': False}
