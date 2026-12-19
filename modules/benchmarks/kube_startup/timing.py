"""Bound the first observation of all requested sleep Pods Running on the owner clock."""

# Keep the sleep Job's cumulative custody of names, UIDs and native tasks.
# pylint: disable=protected-access
from contextlib import contextmanager

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_sleep
from modules.benchmarks.analysis import integer, require, sha, timestamp
from modules.benchmarks.mem_usage import membership


DEADLINE_SECONDS = 180
MAX_POLLS = 180
POLL_SECONDS = 0.5
SETTLE_SECONDS = 10


@contextmanager
def observe(run):
    """Bracket one create or full list, including any continuation pages."""
    interval = {'first_command': run.serial+1, 'before_ns': run.stamp()}
    run.intervals.append(interval)
    try:
        yield
    finally:
        interval['last_command'] = run.serial
    interval['after_ns'] = run.stamp()


def _check_interval(run):
    """Check the clock only after recovering any UID returned by atomic creation."""
    interval = run.intervals[-1]
    first = interval['first_command']
    before, after = integer(interval['before_ns']), integer(interval['after_ns'])
    require(0 < before < after, 'Invalid startup interval')
    if len(run.intervals) == 1:
        require(interval['last_command'] == first, 'Expected one startup create')
    else:
        previous = run.intervals[-2]
        delay = 0 if len(run.intervals) == 2 else int(POLL_SECONDS*10**9)
        require(first == previous['last_command']+1 and first <= interval['last_command']
                and before-previous['after_ns'] >= delay, 'Startup poll order or spacing differs')
    if (after-run.intervals[0]['before_ns'] >= DEADLINE_SECONDS*10**9
            or run._now() >= run.phase_deadline):
        raise TimeoutError('Late startup observation')


def _running(run, pod, assigned):
    """Require one initial application. Readiness is an independent, later check."""
    run._check_pod(pod)
    uid = pod['metadata']['uid']
    node = pod['spec'].get('nodeName')
    status = pod['status']
    require(status['qosClass'] == 'Burstable' and status['phase'] in ('Pending', 'Running')
            and (node or uid not in assigned), 'Startup phase, QoS or assignment regressed')
    if node:
        assigned.add(uid)
    containers = status.get('containerStatuses', [])
    for app in containers:
        require(integer(app['restartCount']) == 0 and app.get('lastState', {}) == {},
                'Startup application restarted')
    if status['phase'] == 'Pending':
        require(not containers or (set(containers[0]['state']) == {'waiting'}
                and not containers[0].get('containerID')), 'Unexpected pending application')
        return None
    require(len(containers) == 1, 'Missing running startup application')
    app, = containers
    require(node == run.worker_name and status.get('hostIP') == run.worker.ip
            and set(app['state']) == {'running'} and app.get('containerID')
            and app['image'] == run.config_digest and app['imageID'] == run.reference,
            'Startup placement, state or image differs')
    cid = app['containerID'].removeprefix('containerd://')
    started = app['state']['running']['startedAt']
    require(cid not in (run.cache['container_id'], run.cache['sandbox_id'])
            and timestamp(started) > 0, 'Reused cache identity or invalid startup time')
    return {'worker': node, 'container_id': cid, 'started_at': started}


def _read_pods(run):
    pods = ()
    try:
        with observe(run):
            pods, version = run.pods()
    finally:
        # Even the final clock read can fail after a complete response.
        failure = membership.remember(run, pods)
    if failure:
        raise failure
    return pods, version


def _versions(seen, pods, version):
    """A repeated opaque version must describe the same Pod or unordered snapshot."""
    members = {}
    for pod in pods:
        meta = pod['metadata']
        uid, current = meta['uid'], meta['resourceVersion']
        digest = sha(canonical_json(pod))
        require(isinstance(current, str) and current
                and seen.setdefault((uid, current), digest) == digest,
                'Conflicting startup Pod resourceVersion')
        members[uid] = current
    require(seen.setdefault(version, members) == members,
            'Conflicting startup list resourceVersion')


def _check_start(point, old):
    require(point and old == {**point, 'first_running_poll': old['first_running_poll']},
            'Running startup application changed or disappeared')


def confirm(run, running, pods, version):
    """Match even transient readiness polls to the original Running applications."""
    _versions(run.versions, pods, version)
    require({pod['metadata']['uid'] for pod in pods} == running.keys(),
            'Startup membership changed after timing')
    assigned = set(running)
    for pod in pods:
        _check_start(_running(run, pod, assigned), running[pod['metadata']['uid']])


def _snapshot(run, pods, assigned, running, index):
    require(len(pods) <= run.request['spec']['parallelism'] and not kube_sleep.route_failures(pods)
            and {p['metadata']['uid'] for p in pods} == run.pod_names.keys()
            and len(set(run.pod_names.values())) == len(pods), 'Startup Pod set changed or failed')
    for pod in pods:
        uid = pod['metadata']['uid']
        point = _running(run, pod, assigned)
        old = running.get(uid)
        if old is not None:
            _check_start(point, old)
        elif point:
            running[uid] = {**point, 'first_running_poll': index}
    require(len(run.cids) == len(running), 'Reused startup container ID')


def _poll(run):
    origin = run.intervals[0]['before_ns']
    last_incomplete = origin
    assigned, running, polls = set(), {}, []
    run.versions = {}
    for index in range(1, MAX_POLLS+1):
        if run._now() >= run.phase_deadline:
            break
        pods, version = _read_pods(run)
        _check_interval(run)
        _snapshot(run, pods, assigned, running, index)
        _versions(run.versions, pods, version)
        polls.append({'version': version, 'observed': len(pods), 'running': len(running)})
        current = run.intervals[-1]
        if len(running) == run.request['spec']['parallelism']:
            return {'job_uid': run.job_uid, 'polls': polls, 'pods': running,
                    'observed_ns': current['after_ns']-origin,
                    'poll_width_ns': current['after_ns']-last_incomplete}
        last_incomplete = current['before_ns']
        remaining = run.phase_deadline-run._now()
        if index == MAX_POLLS or remaining <= POLL_SECONDS:
            break
        run._pause(POLL_SECONDS)
    raise TimeoutError('Startup Pod observation limit reached')


def measure(run):
    """Exclude settling and all prechecks, including the final absence check, from startup."""
    require(run.cache and not run.attempted and not run.job_uid, 'Startup cache not retired')
    run._pause(SETTLE_SECONDS)
    run.intervals = []
    primary = None
    try:
        run.create()
        _check_interval(run)
        return _poll(run)
    except BaseException as error:
        primary = error
        raise
    finally:
        run.phase_deadline = None
        try:
            run.save('owner-clock.json', canonical_json({'clock': 'CLOCK_MONOTONIC',
                                                        'intervals': run.intervals}))
        except BaseException as error:
            if primary is None:
                raise
            primary.add_note('Startup clock persistence failed: '+type(error).__name__)
