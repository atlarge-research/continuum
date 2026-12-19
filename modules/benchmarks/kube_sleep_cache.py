"""Verify and retire a single cache Pod before a measured sleep Job on the same worker."""

import base64
from dataclasses import dataclass

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_headroom, kube_sleep
from modules.benchmarks.analysis import decode, integer, require, sha, timestamp
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.mem_usage import membership
from modules.infrastructure.qemu.deployment_state import GuestBinding

WARMUP_LIMIT = 150


@dataclass
class Worker:
    """Keep admission and cache observations on the guest that supplied them."""

    guest: GuestBinding
    boot: str | None = None
    configuration: str | None = None
    collector_id: str | None = None
    cache_pool: dict | None = None


def accounting(job, proof):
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
    run.cids.add(cid)
    record, sandbox = run.cache_pair(run.workers[pod['spec']['nodeName']], cid)
    proof = kata.cri_identity(record, sandbox, pod, cid, run.reference, run.config_digest)
    for native in (record, sandbox):
        kube_sleep.check_attempt(native, run.runtime)
    require(sandbox['info']['runtimeHandler'] == sandbox['status']['runtimeHandler'] == run.handler
            and sandbox['info']['image'] == run.pause
            and all(row['info']['runtimeType'] == 'io.containerd.'+run.runtime+'.v2'
                    and row['info']['snapshotter'] == run.snapshotter
                    and row['info']['snapshotKey'] == row['status']['id']
                    for row in (record, sandbox))
            and record['status']['image']['image'] == run.config_digest
            and record['status']['state'] == 'CONTAINER_RUNNING'
            and sandbox['status']['state'] == 'SANDBOX_READY', 'Warmup runtime differs')
    return {**proof, 'started_at': record['status']['startedAt'],
            'log': record['status']['logPath']}


def _log(run, worker, binding):
    """Read the complete, current attempt-zero log and check every expected stdout marker."""
    args = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE)
    raw = run.command(worker.guest, args,
                      payload=canonical_json({'action': 'log', 'path': binding['log']}))
    record = decode(raw)
    body = base64.b64decode(record['data'], validate=True)
    require(record['boot_id'] == worker.boot and record['path'] == binding['log']
            and record['bytes'] == len(body) and record['sha256'] == sha(body)
            and trace.cri_messages(body) == run.sleep_image.cache_output
            and all(line.split(b' ', 2)[1] == b'stdout' for line in body.splitlines()),
            'Warmup log differs')
    start, end, *extra = (timestamp(line.split()[0]) for line in body.decode().splitlines())
    # Containerd can log the first line just before recording the start. Pod status
    # rounds both times down to seconds. Permit one more second for log delivery.
    exit_state = binding['exit']['terminated']
    began, finished = timestamp(exit_state['startedAt']), timestamp(exit_state['finishedAt'])
    require(began-10**9 <= start < began+2*10**9 and finished-10**9 <= end < finished+2*10**9
            and end-start >= (run.sleep_image.cache_seconds-1)*10**9
            and all(end <= t < finished+2*10**9 for t in extra), 'Warmup log timing differs')


def _termination(state, proof, seconds):
    """Kubernetes Pod status reports worker wall times at whole-second precision."""
    start, end = timestamp(state['startedAt']), timestamp(state['finishedAt'])
    require(integer(state['exitCode']) == integer(state.get('signal', 0)) == 0
            and state['reason'] == 'Completed'
            and state['containerID'] == 'containerd://'+proof['container_id']
            and start//10**9 == timestamp(proof['started_at'])//10**9
            and end-start >= seconds*10**9, 'Warmup exit or duration differs')


@dataclass(kw_only=True)
class CachedRun(kube_sleep.SleepRun):
    """Require one completed cache Job and native absence before the measured Job."""

    size: kube_headroom.WorkerSize = kube_headroom.FULL
    sleep_image = kube_sleep.REDPLANET

    def job(self, *, warmup):
        """Construct one of the procedure's two trusted Job requests."""
        raise NotImplementedError

    def cache_pair(self, worker, cid):
        """Read the default cached application and its sandbox on the one worker."""
        def inspect(operation, identifier):
            return decode(self.command(worker.guest, ('sudo', '-n', 'crictl', operation,
                                                       '-o', 'json', identifier)))

        record = inspect('inspect', cid)
        sid = record['info']['sandboxID']
        require(kata.trace.CID.fullmatch(sid) and sid != cid, 'Invalid warmup sandbox')
        self.sids.add(sid)
        sandbox = inspect('inspectp', sid)
        kube_sleep.check_sleep(record, str(self.sleep_image.cache_seconds), image=self.sleep_image)
        return record, sandbox

    def __post_init__(self):
        super().__post_init__()
        self.cache = None
        self.confirmed_pairs = {}
        self.pause = None
        self.handler = '' if self.runtime == 'runc' else self.runtime
        self.workers = {self.worker_name: Worker(self.worker, self.boot)}
        self._select_job(self.job(warmup=True), cleanup_role='warmup-cleanup.json')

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

    @property
    def inventory_pairs(self):
        """Check each remaining row against the original, fully verified identities."""
        return self.confirmed_pairs

    def _track(self, sandboxes, containers):
        """Keep exact ownership through termination even when one list empties first."""
        current = super()._track(sandboxes, containers)
        pairs = self.inventory_pairs
        tasks = {key for pair in pairs.values() for key in pair}
        for sandbox, rows in ((True, sandboxes), (False, containers)):
            for row in rows:
                uid = row['labels']['io.kubernetes.pod.uid']
                if (uid not in pairs and row['id'] not in tasks
                        and row.get('podSandboxId') not in tasks):
                    continue
                require(self.attempted and uid in pairs, 'CRI workload outside its phase')
                membership.cri_owner(self, row, sandbox=sandbox)
                cid, sid = pairs[uid]
                if sandbox:
                    require(row['id'] == sid, 'CRI sandbox changed')
                else:
                    require(row['id'] == cid and row['podSandboxId'] == sid,
                            'CRI application or sandbox changed')
        return current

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
            require(not any(self.inventory()), 'Residual workload before measured sleep Job')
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
        expected, = self.request['spec']['template']['spec']['containers']
        qos = 'Burstable' if expected.get('resources') else 'BestEffort'
        require(len(self.pod_names) == 1 and not pod['metadata'].get('deletionTimestamp')
                and phase in ('Pending', 'Running', 'Succeeded')
                and status['qosClass'] == qos, 'Warmup Pod changed or failed')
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
        _termination(state['terminated'], proof, self.sleep_image.cache_seconds)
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
            progress, complete = accounting(job, proof)
            require(progress >= previous, 'Warmup Job success regressed')
            previous = progress
            if complete:
                require(ended, 'Missing successful warmup Pod')
                _log(self, self.workers[self.worker_name], proof)
                require(self._now() < self.phase_deadline, 'Late warmup completion')
                return {**proof, 'job_uid': self.job_uid}
            self._pause(min(2, max(0, self.phase_deadline-self._now())))
        raise TimeoutError('Warmup did not complete')

    def warmup(self):
        """On failure leave the current ownership intact for the caller's final cleanup."""
        require(self.cache is None, 'Repeated sleep warmup')
        self.phase_deadline = self._now()+WARMUP_LIMIT
        try:
            self.create()
            proof = self._wait_warmup()
        finally:
            self.phase_deadline = None
        self.confirmed_pairs[proof['pod_uid']] = (proof['container_id'], proof['sandbox_id'])
        self.save('warmup.json', canonical_json(proof))
        require(self.cleanup() == 'succeeded' and set(self.pod_names) == {proof['pod_uid']}
                and self.cids == {proof['container_id']} and self.sids == {proof['sandbox_id']},
                'Warmup identity or cleanup changed')
        self.cache = proof
        self._select_job(self.job(warmup=False))
