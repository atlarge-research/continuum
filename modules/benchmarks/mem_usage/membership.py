"""Require the same Ready sleep Pods and native CRI pairs across worker observations."""

# Keep cumulative Pod custody from the shared sleep Job.
# pylint: disable=protected-access
from ipaddress import IPv4Address, IPv4Network

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_sleep
from modules.benchmarks.analysis import integer, require, timestamp
from modules.benchmarks.mem_usage import bindings

STARTUP_SECONDS = 300
POLL_SECONDS = 5


def _ready(run, pod):
    run._check_pod(pod)
    status, meta = pod['status'], pod['metadata']
    version = meta['resourceVersion']
    app, = run.request['spec']['template']['spec']['containers']
    expected_qos = 'Burstable' if app.get('resources') else 'BestEffort'
    require(isinstance(version, str) and version and status['phase'] in ('Pending', 'Running')
            and status['qosClass'] == expected_qos, 'Unexpected sleep Pod phase or identity')
    for row in status.get('containerStatuses', []):
        require(integer(row['restartCount']) == 0 and not row.get('lastState'),
                'Sleep application restarted')
    flags = [c['status'] for c in status.get('conditions', []) if c['type'] == 'Ready']
    if status['phase'] != 'Running' or flags != ['True']:
        return False
    app, = status['containerStatuses']
    require(app['ready'] is True and app['started'] is True
            and set(app['state']) == {'running'} and timestamp(app['state']['running']['startedAt'])
            and app['imageID'] == run.reference and app['image'] == run.config_digest
            and app['containerID'] and pod['spec']['nodeName'] in run.workers
            and status['hostIP'] == run.workers[pod['spec']['nodeName']].guest.ip,
            'Ready sleep container differs')
    return True


def remember(run, pods):
    """Keep all known siblings for cleanup, including on an invalid observation."""
    failure = None
    for pod in pods:
        try:
            run._remember_pod(pod)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            failure = failure or error
    return failure


def _owned(run, confirm):
    """Allow early controller lag but no losses, replacement, retries or terminal attempts."""
    job = run.get_job()
    require(job, 'Missing measured Job')
    # get_job verifies every count and rejects terminal progress.
    count = run.request['spec']['parallelism']
    ready = job.get('status', {}).get('ready', 0)
    pods, version = run.pods()
    failure = remember(run, pods)
    if failure:
        raise failure
    require(len(pods) <= count and not kube_sleep.route_failures(pods),
            'Measured sleep workload failed or exceeded its count')
    if confirm:
        confirm(pods, version)
    running = sum(_ready(run, pod) for pod in pods)
    current = {row['metadata']['uid']: row for row in pods}
    require(current.keys() == run.pod_names.keys()
            and len(set(run.pod_names.values())) == len(pods), 'Measured Pod set changed')
    if running == ready == count:
        return current
    return None


def wait_ready(run, *, timeout=STARTUP_SECONDS, confirm=None):
    """Bound polling and reject even a successful reply that finishes too late."""
    run.phase_deadline = run._now()+timeout
    try:
        for _ in range(timeout//POLL_SECONDS):
            if run._now() >= run.phase_deadline:
                break
            pods = _owned(run, confirm)
            left = run.phase_deadline-run._now()
            if left <= 0:
                break
            if pods:
                return pods
            run._pause(min(POLL_SECONDS, left))
        raise TimeoutError('Expected all owned sleep Pods to be Ready')
    finally:
        run.phase_deadline = None


def background_tasks(pod):
    """Include init and ephemeral containers when ruling out reused workload IDs."""
    return {entry['containerID'].removeprefix('containerd://')
            for key in ('containerStatuses', 'initContainerStatuses', 'ephemeralContainerStatuses')
            for entry in pod['status'].get(key, []) if entry.get('containerID')}


def _worker_background(run, name, owned):
    assigned, _ = run.assigned(name)
    matched, other, tasks = {}, {}, set()
    guest = run.workers[name].guest
    pool = IPv4Network(run.node_identities[guest.vm_id]['pod_cidr'])
    addresses, background_ips = set(), set()
    for pod in assigned:
        meta, spec, status = pod['metadata'], pod['spec'], pod['status']
        uid = meta['uid']
        require(spec['nodeName'] == name and uid not in run.cache.pairs
                and uid not in matched and uid not in other,
                'Worker scope changed or warmup Pod reappeared')
        if uid in owned:
            matched[uid] = pod
            ip = IPv4Address(status['podIP'])
            require(status['podIPs'] == [{'ip': str(ip)}]
                    and pool.network_address+1 < ip < pool.broadcast_address
                    and ip not in addresses, 'Sleep Pod IP differs or overlaps')
            addresses.add(ip)
            continue
        require(uid not in run.pod_names
                and not kube_sleep.candidate_labels(run, meta.get('labels', {}), meta['namespace'])
                and not kube_sleep.job_labels(meta.get('labels', {}), meta['namespace'],
                                              run.warmup_name, run.cache.job_uid)
                and not any(ref['uid'] in (run.job_uid, run.cache.job_uid)
                            for ref in meta.get('ownerReferences', [])),
                'Additional sleep Pod on worker')
        tasks.update(background_tasks(pod))
        if (not spec.get('hostNetwork')
                and status['phase'] not in ('Failed', 'Succeeded')):
            if status.get('podIP'):
                background_ips.add(IPv4Address(status['podIP']))
            background_ips.update(IPv4Address(a['ip']) for a in status.get('podIPs', []))
        other[uid] = {'namespace': meta['namespace'], 'name': meta['name'],
                      'version': meta['resourceVersion'], 'phase': status['phase'],
                      'restarts': {c['name']: integer(c['restartCount'])
                                   for c in status.get('containerStatuses', [])}}
        if len(run.workers) > 1:
            other[uid]['worker'] = name
    require(all(ip in pool for ip in background_ips), 'Background Pod IP outside worker pool')
    require(addresses.isdisjoint(background_ips), 'Sleep and background Pod IPs overlap')
    require(canonical_json(matched) == canonical_json(owned), 'Worker and owned Pods differ')
    return other, tasks


def _background(run, owned):
    """Cross-check a separate all-namespace list per worker and the actual distribution."""
    other, tasks = {}, set()
    for name in run.workers:
        expected = {uid: pod for uid, pod in owned.items() if run.placements[uid] == name}
        require(not owned or len(expected) == run.size.pods, 'Uneven sleep Pod placement')
        background, native = _worker_background(run, name, expected)
        require(set(other).isdisjoint(background), 'Background Pod on multiple workers')
        other.update(background)
        tasks.update(native)
    require(tasks.isdisjoint(run.cache.tasks), 'Warmup task in background Pod')
    return other, tasks


def check_idle(run):
    """Check both Job names, all matching Pods and the worker without adopting leftovers."""
    require(not run.kube('get', 'job', run.warmup_name, '--ignore-not-found', '-o', 'json').strip()
            and run.get_job() is None and not run.pods()[0] and not any(run.inventory()),
            'Residual workload in sleep baseline')
    return _background(run, {})[0]


def baseline(run):
    """Bracket the baseline with complete confirmed absence of both Jobs and tasks."""
    background = check_idle(run)
    for worker in run.workers.values():
        bindings.check_task_absence(run, worker.guest)
    return background


def cri_owner(run, row, *, sandbox):
    """Check immutable identity even while an observed task is being removed."""
    labels = row['labels']
    uid = labels['io.kubernetes.pod.uid']
    require(uid in run.pod_names and labels['io.kubernetes.pod.name'] == run.pod_names[uid]
            and labels['io.kubernetes.pod.namespace'] == 'default'
            and integer(row['metadata']['attempt']) == 0, 'Sleep CRI owner or attempt differs')
    if sandbox:
        require(row['runtimeHandler'] == run.handler
                and all(labels.get(k) == v for k, v in run.labels.items()),
                'Sleep sandbox differs')
        kube_sleep.check_controller(row, run.name, run.job_uid)
    else:
        require(row['metadata']['name'] == labels['io.kubernetes.container.name'] == 'empty'
                and row['imageRef'] == row['image']['image'] == run.config_digest
                and run.app_ids[uid] == 'containerd://'+row['id'], 'Sleep application differs')
    return uid


def _pairs(run, pods):
    """Check all current and cumulative native identities before trusting membership."""
    count = run.request['spec']['parallelism']
    sandboxes, apps = run.inventory()
    require(len(sandboxes) == len(apps) == count, 'Incomplete sleep CRI inventory')
    by_uid, pairs = {}, {}
    for row in sandboxes:
        uid = cri_owner(run, row, sandbox=True)
        require(uid not in by_uid and row['state'] == 'SANDBOX_READY', 'Sleep sandbox differs')
        by_uid[uid] = row['id']
    for row in apps:
        uid = cri_owner(run, row, sandbox=False)
        cid, sid = row['id'], row['podSandboxId']
        require(uid not in pairs and by_uid.get(uid) == sid
                and row['state'] == 'CONTAINER_RUNNING', 'Sleep application differs')
        pairs[uid] = (cid, sid)
    require(pairs.keys() == pods.keys() and len(run.sids | run.cids) == 2*count
            and len(run.sids) == len(run.cids) == count, 'Unexpected sleep identities')
    run.confirmed_pairs.update(pairs)
    return pairs


def loaded(run, pods, *, confirm=None):
    """Require the same Pod objects, including per-object versions, around the worker read."""
    current = _owned(run, confirm)
    require(current and canonical_json(current) == canonical_json(pods),
            'Sleep Pod state or resourceVersion changed')
    background, tasks = _background(run, current)
    pairs = _pairs(run, current)
    require(tasks.isdisjoint(run.cids | run.sids), 'Workload task in background Pod')
    return pairs, background
