"""Verify and retire one cache Pod per worker before the measured sleep Job."""

import base64
from dataclasses import dataclass, field

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_headroom, kube_job, kube_sleep
from modules.benchmarks.analysis import decode, integer, require, sha, timestamp
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared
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


@dataclass(frozen=True)
class Warmup:
    """Keep retired identities for both late cleanup replies and the measured Job."""

    job_uid: str
    workers: dict

    def __post_init__(self):
        require(len(self.pairs) == len(self.workers) and len(self.tasks) == 2*len(self.workers),
                'Reused warmup Pod or task')

    @property
    def pairs(self):
        """Index all retired container and sandbox IDs by Pod UID."""
        return {p['pod_uid']: (p['container_id'], p['sandbox_id']) for p in self.workers.values()}

    @property
    def tasks(self):
        """Exclude both kinds of task even on a different worker."""
        return {key for pair in self.pairs.values() for key in pair}

    def document(self):
        """Preserve the original one-worker file."""
        if len(self.workers) == 1:
            proof, = self.workers.values()
            return {**proof, 'job_uid': self.job_uid}
        return {'job_uid': self.job_uid, 'workers': self.workers}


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
    additional_workers: tuple[GuestBinding, ...] = field(default=(), kw_only=True)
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
        # Use the same hostname normalization as deployment and Node admission.
        # pylint: disable=protected-access
        super().__post_init__()
        self.cache = None
        self.retiring = None
        self.deleted_at = None
        self.retirement_error = None
        self.confirmed_pairs = {}
        self.pause = None
        self.handler = '' if self.runtime == 'runc' else self.runtime
        guests = (self.worker, *self.additional_workers)
        self.workers = {shared._hostname(guest): Worker(guest) for guest in guests}
        require(len(self.workers) == len(guests), 'Duplicate worker name')
        self.workers[self.worker_name].boot = self.boot
        self.placements = {}
        self._select_job(self.job(warmup=True), cleanup_role='warmup-cleanup.json')
        self.warmup_name = self.name

    def _worker_guest(self, guest):
        return any(worker.guest is guest for worker in self.workers.values())

    def _terminal_job(self, record):
        """Keep status failures separate from the authority to delete this exact UID."""
        try:
            kube_sleep.admitted_job(record, self.request, self.job_uid)
            meta = dict(record['metadata'])
            require(meta.pop('deletionTimestamp', None) == self.deleted_at
                    and not record['spec'].get('suspend')
                    and kube_job.complete({**record, 'metadata': meta}, len(self.workers)),
                    'Warmup Job lost completion')
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            self.retirement_error = self.retirement_error or error

    def get_job(self, *, identity_only=False):
        record = super().get_job(identity_only=identity_only)
        if record and self.retiring:
            self._terminal_job(record)
        return record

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
        if self.retiring:
            self.deleted_at = stamp
            self._terminal_job(record)
        return raw

    @property
    def inventory_pairs(self):
        """Check each remaining row against the original, fully verified identities."""
        return self.confirmed_pairs

    def _check_inventory(self, name, rows, pairs, tasks, *, sandbox):
        """Match every remaining native identity to the worker that ran the Pod."""
        for row in rows:
            labels = row['labels']
            uid = labels['io.kubernetes.pod.uid']
            if self.cache:
                require(uid not in self.cache.pairs and not kube_sleep.job_labels(
                        labels, labels['io.kubernetes.pod.namespace'],
                        self.warmup_name, self.cache.job_uid), 'Warmup runtime reappeared')
            if uid in self.placements:
                require(self.placements[uid] == name, 'CRI worker placement changed')
            if uid not in pairs and row['id'] not in tasks and row.get('podSandboxId') not in tasks:
                continue
            require(self.attempted and uid in pairs and uid in self.placements,
                    'CRI workload outside its phase')
            membership.cri_owner(self, row, sandbox=sandbox)
            cid, sid = pairs[uid]
            if sandbox:
                require(row['id'] == sid, 'CRI sandbox changed')
            else:
                require(row['id'] == cid and row['podSandboxId'] == sid,
                        'CRI application or sandbox changed')

    def inventory(self):
        """Classify all rows together so later workers can expose earlier aliases."""
        replies, failure = {}, None
        for name, worker in self.workers.items():
            try:
                replies[name] = kube_sleep.cri_inventory(self, worker.guest)
            except Exception as error:
                failure = failure or error
        sandboxes = [row for rows, _ in replies.values() for row in rows]
        containers = [row for _, rows in replies.values() for row in rows]
        current = self._track(sandboxes, containers)
        if failure:
            raise failure
        rows = sandboxes+containers
        require(len({row['id'] for row in rows}) == len(rows)
                and self.cids.isdisjoint(row['podSandboxId'] for row in containers),
                'CRI identity reused')
        if self.cache:
            retired = self.cache.tasks
            require(all(row['id'] not in retired and row.get('podSandboxId') not in retired
                        for row in rows), 'Warmup runtime reappeared')
        pairs = self.inventory_pairs
        tasks = {key for pair in pairs.values() for key in pair}
        for name, (pods, apps) in replies.items():
            self._check_inventory(name, pods, pairs, tasks, sandbox=True)
            self._check_inventory(name, apps, pairs, tasks, sandbox=False)
        return current

    def create(self):
        """Recheck runtime absence immediately before starting the measured Job."""
        if self.cache:
            require(not any(self.inventory()), 'Residual workload before measured sleep Job')
        super().create()
        require(not self.cache or self.job_uid != self.cache.job_uid, 'Reused warmup Job')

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
        uid = pod['metadata']['uid']
        require(not self.cache or uid not in self.cache.pairs, 'Reused warmup Pod')
        node = pod['spec'].get('nodeName')
        address = pod['status'].get('hostIP')
        if node in (None, ''):
            require(uid not in self.placements and address in (None, ''),
                    'Sleep Pod placement lost')
            return
        require(isinstance(node, str) and node in self.workers
                and self.placements.setdefault(uid, node) == node
                and (self.workers[node].guest.ip == address
                     or (address in (None, '') and uid not in self.confirmed_pairs)),
                'Sleep Pod placement differs')
        if uid in self.confirmed_pairs:
            cid, _ = self.confirmed_pairs[uid]
            require(all(not row.get('containerID') or row['containerID'] == 'containerd://'+cid
                        for row in pod['status'].get('containerStatuses', [])),
                    'Sleep identity or cleanup changed')
        if self.retiring:
            proof = self.retiring.workers[node]
            require(proof['pod_uid'] == uid and pod['status']['phase'] == 'Succeeded',
                    'Warmup identity or cleanup changed')
            self._warmup_pod(pod, proof)

    def _warmup_pod(self, pod, proof):
        self._check_pod(pod)
        status = pod['status']
        phase = status['phase']
        expected, = self.request['spec']['template']['spec']['containers']
        qos = 'Burstable' if expected.get('resources') else 'BestEffort'
        require((self.retiring or not pod['metadata'].get('deletionTimestamp'))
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
                and status['hostIP'] == self.workers[pod['spec']['nodeName']].guest.ip,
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

    def _cache_poll(self, pods, proofs, ended):
        """Accept asynchronous progress only from the same cache Pod per worker."""
        failure = membership.remember(self, pods)
        if failure:
            raise failure
        require(len(self.pod_names) == len(pods) <= len(self.workers)
                and {p['metadata']['uid'] for p in pods} == self.pod_names.keys()
                and len(set(self.pod_names.values())) == len(pods)
                and len(set(self.placements.values())) == len(self.placements),
                'Warmup Pod count or placement differs')
        for pod in pods:
            uid = pod['metadata']['uid']
            proof, finished = self._warmup_pod(pod, proofs.get(uid))
            if proof:
                proofs[uid] = proof
            if finished:
                ended.add(uid)
            else:
                require(uid not in ended, 'Warmup success regressed')

    def _wait_warmup(self):
        proofs, ended, history = {}, set(), None
        while self._now() < self.phase_deadline:
            job = decode(self.kube('get', 'job', self.name, '-o', 'json'))
            kube_sleep.admitted_job(job, self.request, self.job_uid)
            require(not job['spec'].get('suspend'), 'Suspended warmup Job')
            complete = kube_job.complete(job, len(self.workers))
            pods, _ = self.pods()
            self._cache_poll(pods, proofs, ended)
            exits = {uid for uid, p in proofs.items() if 'exit' in p}
            history = kube_job.successes(job, exits, history)
            if complete:
                require(len(ended) == len(self.workers), 'Missing successful warmup Pod')
                by_worker = {self.placements[uid]: p for uid, p in proofs.items()}
                for name, worker in self.workers.items():
                    _log(self, worker, by_worker[name])
                require(self._now() < self.phase_deadline, 'Late warmup completion')
                return Warmup(self.job_uid, by_worker)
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
        self.confirmed_pairs.update(proof.pairs)
        self.save('warmup.json', canonical_json(proof.document()))
        self.retiring = proof
        require(self.cleanup() == 'succeeded' and self.pod_names.keys() == proof.pairs.keys()
                and self.cids == {cid for cid, _ in proof.pairs.values()}
                and self.sids == {sid for _, sid in proof.pairs.values()},
                'Warmup identity or cleanup changed')
        if self.retirement_error:
            raise self.retirement_error
        self.cache, self.retiring = proof, None
        self.placements.clear()
        self._select_job(self.job(warmup=False))
