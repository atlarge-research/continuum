"""Warm one worker before measuring the same cached image with a parallel sleep Job."""

import base64

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_sleep
from modules.benchmarks.analysis import decode, integer, require, sha, timestamp
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.mem_usage import bindings
from modules.benchmarks.mem_usage.measurement import PODS

WARMUP_SECONDS = 30
WARMUP_LIMIT = 150


def request(run, *, warmup):
    """Use one invocation selector and distinct names and phase labels."""
    token = run.directory.name
    phase = 'warmup' if warmup else 'measured'
    labels = {'continuum.io/run': token, 'continuum.io/phase': phase}
    return kube_sleep.job('mem-'+phase+'-'+token, labels, run.worker_name, run.reference,
                          runtime=run.runtime, pods=1 if warmup else PODS,
                          seconds=WARMUP_SECONDS if warmup else 6000,
                          deadline=WARMUP_LIMIT if warmup else 900)


def _accounting(job, proof):
    """Allow delayed success accounting only for the one known warmup Pod."""
    status = job.get('status', {})
    active, ready, succeeded, failed = (integer(status.get(k, 0)) for k in
                                        ('active', 'ready', 'succeeded', 'failed'))
    uncounted = status.get('uncountedTerminatedPods', {})
    pending = uncounted.get('succeeded', [])
    conditions = [row['type'] for row in status.get('conditions', []) if row['status'] == 'True']
    require(not job['metadata'].get('deletionTimestamp') and not job['spec'].get('suspend')
            and not uncounted.get('failed') and not failed
            and (pending == [] or (proof and pending == [proof['pod_uid']]))
            and (not (pending or succeeded) or (proof and 'exit' in proof))
            and ready <= active and active+succeeded+len(pending) <= 1
            and conditions in ([], ['Complete'])
            and (not conditions or succeeded == 1), 'Invalid warmup Job state')
    # A counted success supersedes the pending UID, which in turn follows the active Job.
    return (succeeded, len(pending)), conditions == ['Complete']


def _running(run, pod, cid):
    """Bind the initial CRI application and sandbox to the exact runtime and snapshotter."""
    def inspect(operation, identifier):
        return decode(run.command(run.worker, ('sudo', '-n', 'crictl', operation,
                                               '-o', 'json', identifier)))

    run.cids.add(cid)
    record = inspect('inspect', cid)
    sid = record['info']['sandboxID']
    require(kata.trace.CID.fullmatch(sid) and sid != cid, 'Invalid warmup sandbox')
    run.sids.add(sid)
    sandbox = inspect('inspectp', sid)
    proof = kata.cri_identity(record, sandbox, pod, cid, run.reference, run.config_digest)
    for native in (record, sandbox):
        bindings.check_attempt(native, run.runtime)
    require(sandbox['info']['runtimeHandler'] == sandbox['status']['runtimeHandler'] == run.handler
            and sandbox['info']['image'] == run.pause
            and all(row['info']['runtimeType'] == 'io.containerd.'+run.runtime+'.v2'
                    and row['info']['snapshotter'] == run.snapshotter
                    and row['info']['snapshotKey'] == row['status']['id']
                    for row in (record, sandbox))
            and record['status']['image']['image'] == run.config_digest
            and record['status']['state'] == 'CONTAINER_RUNNING'
            and sandbox['status']['state'] == 'SANDBOX_READY', 'Warmup runtime differs')
    bindings.check_sleep(record, str(WARMUP_SECONDS))
    return {**proof, 'started_at': record['status']['startedAt'],
            'log': record['status']['logPath']}


def _log(run, binding):
    """Read the complete, current attempt-zero log and check both stdout markers."""
    args = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE)
    raw = run.command(run.worker, args,
                      payload=canonical_json({'action': 'log', 'path': binding['log']}))
    record = decode(raw)
    body = base64.b64decode(record['data'], validate=True)
    require(record['boot_id'] == run.boot and record['path'] == binding['log']
            and record['bytes'] == len(body) and record['sha256'] == sha(body)
            and trace.cri_messages(body) == b'Start the application\nEnd the application\n'
            and all(line.split(b' ', 2)[1] == b'stdout' for line in body.splitlines()),
            'Warmup log differs')
    start, end = (timestamp(line.split()[0]) for line in body.decode().splitlines())
    # Containerd can log the first line just before recording the start. Pod status
    # rounds both times down to seconds. Permit one more second for log delivery.
    exit_state = binding['exit']['terminated']
    began, finished = timestamp(exit_state['startedAt']), timestamp(exit_state['finishedAt'])
    require(began-10**9 <= start < began+2*10**9 and finished-10**9 <= end < finished+2*10**9
            and end-start >= (WARMUP_SECONDS-1)*10**9, 'Warmup log timing differs')


def _termination(state, proof):
    """Kubernetes Pod status reports worker wall times at whole-second precision."""
    start, end = timestamp(state['startedAt']), timestamp(state['finishedAt'])
    require(integer(state['exitCode']) == integer(state.get('signal', 0)) == 0
            and state['reason'] == 'Completed'
            and state['containerID'] == 'containerd://'+proof['container_id']
            and start//10**9 == timestamp(proof['started_at'])//10**9
            and end-start >= WARMUP_SECONDS*10**9, 'Warmup exit or duration differs')


class MemoryRun(kube_sleep.SleepRun):
    """Require one completed cache Job and native absence before the measured Job."""

    def __post_init__(self):
        super().__post_init__()
        self.cache = None
        self.handler = '' if self.runtime == 'runc' else self.runtime
        self.configuration = None
        self._select_job(request(self, warmup=True), cleanup_role='warmup-cleanup.json')

    def _delete_job(self):
        """Require the UID-preconditioned foreground deletion to be acknowledged."""
        raw = super()._delete_job()
        require(raw, 'Missing sleep Job deletion')
        record = decode(raw)
        kube_sleep.job_identity(record, self.request, self.job_uid)
        meta = record['metadata']
        stamp = meta.get('deletionTimestamp')
        require(isinstance(stamp, str) and timestamp(stamp)
                and isinstance(meta.get('finalizers'), list)
                and 'foregroundDeletion' in meta['finalizers'], 'Unconfirmed sleep Job deletion')
        return raw

    def inventory(self):
        """Exclude all prior identities even on a container-only response."""
        sandboxes, containers = kube_sleep.cri_inventory(self)
        if self.cache:
            retired = {self.cache['container_id'], self.cache['sandbox_id']}
            require(all(row['id'] not in retired and row.get('podSandboxId') not in retired
                        and row['labels']['io.kubernetes.pod.uid'] != self.cache['pod_uid']
                        for row in sandboxes+containers), 'Warmup runtime reappeared')
        return self._track(sandboxes, containers)

    def create(self):
        """Recheck runtime absence immediately before starting the measured Job."""
        if self.cache:
            require(not any(self.inventory()), 'Residual workload before memory Job')
        super().create()
        require(not self.cache or self.job_uid != self.cache['job_uid'], 'Reused warmup Job')

    def _remember_pod(self, pod):
        super()._remember_pod(pod)
        # Deletion can expose an application that never appeared in a live CRI list.
        for row in pod['status'].get('containerStatuses', []):
            value = row.get('containerID')
            if value:
                cid = value.removeprefix('containerd://')
                require(value == 'containerd://'+cid and kata.trace.CID.fullmatch(cid),
                        'Invalid sleep container ID')
                self.cids.add(cid)
        require(not self.cache or self.cache['pod_uid'] not in self.pod_names, 'Reused warmup Pod')

    def _warmup_pod(self, pod, proof):
        self._remember_pod(pod)
        self._check_pod(pod)
        status = pod['status']
        phase = status['phase']
        require(len(self.pod_names) == 1 and not pod['metadata'].get('deletionTimestamp')
                and phase in ('Pending', 'Running', 'Succeeded')
                and status['qosClass'] == 'BestEffort', 'Warmup Pod changed or failed')
        if phase == 'Pending':
            require(not proof and not kube_sleep.route_failures([pod]), 'Warmup startup failed')
            return None, False
        container, = status['containerStatuses']
        state, identity = container['state'], container['containerID']
        cid = identity.removeprefix('containerd://')
        require(identity == 'containerd://'+cid and kata.trace.CID.fullmatch(cid)
                and integer(container['restartCount']) == 0 and not container.get('lastState')
                and container['imageID'] == self.reference
                and container['image'] == self.config_digest
                and pod['spec']['nodeName'] == self.worker_name
                and status['hostIP'] == self.worker.ip,
                'Warmup container differs')
        if phase == 'Running' and set(state) == {'running'}:
            require(not proof or 'exit' not in proof, 'Warmup exit disappeared')
            ready = [c['status'] for c in status['conditions'] if c['type'] == 'Ready']
            if ready != ['True'] or container.get('ready') is not True:
                require(not proof, 'Warmup Pod lost readiness')
                return None, False
            proof = proof or _running(self, pod, cid)
            require(timestamp(state['running']['startedAt'])//10**9
                    == timestamp(proof['started_at'])//10**9, 'Warmup start changed')
            return proof, False
        require(proof and set(state) == {'terminated'}, 'Unobserved warmup container exit')
        _termination(state['terminated'], proof)
        require(proof.get('exit', state) == state, 'Warmup exit changed')
        return {**proof, 'exit': state}, phase == 'Succeeded'

    def _wait_warmup(self):
        proof, previous = None, (0, 0)
        while self._now() < self.phase_deadline:
            job = decode(self.kube('get', 'job', self.name, '-o', 'json'))
            kube_sleep.admitted_job(job, self.request, self.job_uid)
            pods, _ = self.pods()
            require(len(pods) <= 1 and (pods or not self.pod_names), 'Warmup Pod count differs')
            ended = False
            if pods:
                proof, ended = self._warmup_pod(pods[0], proof)
            progress, complete = _accounting(job, proof)
            require(progress >= previous, 'Warmup Job success regressed')
            previous = progress
            if complete:
                require(ended, 'Missing successful warmup Pod')
                _log(self, proof)
                require(self._now() < self.phase_deadline, 'Late warmup completion')
                return {**proof, 'job_uid': self.job_uid}
            self._pause(min(2, max(0, self.phase_deadline-self._now())))
        raise TimeoutError('Warmup did not complete')

    def warmup(self):
        """On failure leave the current ownership intact for the caller's final cleanup."""
        require(self.cache is None, 'Repeated memory warmup')
        self.phase_deadline = self._now()+WARMUP_LIMIT
        try:
            self.create()
            proof = self._wait_warmup()
        finally:
            self.phase_deadline = None
        self.save('warmup.json', canonical_json(proof))
        require(self.cleanup() == 'succeeded' and set(self.pod_names) == {proof['pod_uid']}
                and self.cids == {proof['container_id']} and self.sids == {proof['sandbox_id']},
                'Warmup identity or cleanup changed')
        self.cache = proof
        self._select_job(request(self, warmup=False))
