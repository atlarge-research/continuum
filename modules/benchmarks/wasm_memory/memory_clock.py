"""Capture and replay provisional clock enclosure for the R12 memory control."""

from pathlib import Path
import re
import time

from modules.benchmarks import result_bundle
from modules.benchmarks.empty import clock
from modules.benchmarks.wasm_memory.descriptor import WARMUP_MEMORY_ARMS, memory_densities
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.benchmarks import analysis

RAW_CLOCK = 'CLOCK_MONOTONIC_RAW'
PHASES = ('baseline', 'loaded')
KUBE = ['/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s']
METRICS_NODE = '/apis/metrics.k8s.io/v1beta1/nodes'
METRICS_PODS = '/apis/metrics.k8s.io/v1beta1/namespaces/default/pods'
FREE = ('/usr/bin/env', 'LC_ALL=C', '/usr/bin/free', '--bytes')
MEMINFO = ('/usr/bin/cat', '/proc/meminfo')
ROLE_CAP = 2*1024*1024
# The requested duration and attempt cap in the phase receipt identify one wait policy.
BASELINE = (80, 16)
STANDARD_LOADED = (110, 16)
TEN_LOADED = (150, 12)
DENSE_LOADED = (160, 19)
SAMPLE_PAUSE_SECONDS = {BASELINE: 5, STANDARD_LOADED: 7, TEN_LOADED: 11, DENSE_LOADED: 7}
LOADED_RESERVE_STOP = 'loaded_command_reserve'


class PhaseClock:
    """One optional, finite foreground window on the phase's exact worker."""

    def __init__(self, run, phase):
        self.run, self.phase = run, phase
        self.name = 'node-'+str(run.worker.vm_id)
        self.window = None
        self.errors = []
        self.commands = {}

    def start(self, nodes, worker):
        """Start before the phase deadline so observers cannot shorten collection."""
        try:
            node, = [row for row in nodes if row['metadata']['name'] == worker]
            self.window = clock.Window(self.run.deployment, [(self.run.worker, node)],
                self.run.directory.name,
                lambda name, raw: self.run.save(self.phase+'-'+name, raw), sample_interval=.25)
            self.window.start()
        except Exception as error:
            self.errors.append('clock.start: '+str(error)[:240])
            self.retire()

    def stamp(self):
        """Leave the existing functional sampler available on owner clock failure."""
        try:
            return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        except OSError as error:
            if not self.errors:
                self.errors.append('owner.clock: '+str(error)[:240])
            return None

    def measure(self, key, command, *args, **kwargs):
        """Bracket one original native receipt and return its bytes unchanged."""
        before, serial = self.stamp(), self.run.serial
        raw = command(*args, **kwargs)
        after = self.stamp()
        if self.run.serial == serial+1 and before is not None and after is not None:
            self.commands[key] = {'receipt': f'command-{self.run.serial:04d}',
                                  'before_ns': before, 'after_ns': after}
        else:
            self.commands.pop(key, None)
        return raw

    def retire(self):
        """Preserve independent observer failures and let the phase keep its evidence."""
        if self.window is not None and not self.window.closed:
            try:
                self.window.finish()
            except Exception as error:
                self.errors.append('clock.finish: '+str(error)[:240])

    def receipt(self, before, after):
        """Return a phase-local pin to the closed foreground observer."""
        pin = self.window.files.get(self.name) if self.window is not None else None
        return {'reference': RAW_CLOCK, 'before_ns': before, 'after_ns': after,
                'errors': self.errors,
                'clock': {**pin, 'path': 'benchmark/'+self.phase+'-'+pin['path']} if pin else None}


def _artifact_reader(directory, result):
    """Read selected roles within one bounded replay budget and recheck their digests."""
    remaining = 8*1024*1024

    def read(role):
        nonlocal remaining
        record = result['artifacts'][role]
        path = 'experiment_lock.json' if role == 'experiment.lock' else 'benchmark/'+role
        analysis.require(record['path'] == path, 'R12 memory artifact path differs')
        raw = analysis.read_input(directory, {'path': record['path'], 'bytes': record['size'],
            'sha256': record['sha256'][7:]}, remaining, ROLE_CAP)
        remaining -= len(raw)
        return raw

    return read


def _native_observation(read, log, observation, routes, previous):
    """Verify selected raw requests, exact guest routing, ordered brackets and streams."""
    receipts, output = observation['raw_commands'], {}
    previous_end, previous_label = previous
    analysis.require(set(receipts) == set(routes), 'R12 memory command set incomplete')
    for key, (vm, argv) in routes.items():
        row = receipts[key]
        label = row['receipt']
        before, after = (analysis.integer(row[name]) for name in ('before_ns', 'after_ns'))
        record = log[label]
        analysis.require(re.fullmatch(r'command-[0-9]{4}', label) is not None
            and analysis.integer(record['vm_id']) == vm and record['argv'] == argv
            and analysis.integer(record['returncode']) == 0
            and previous_end <= before < after and previous_label < label,
            'R12 memory command scope/bracket differs')
        error = read(label+'.stderr')
        analysis.require(not error or (argv[0] == KUBE[0] and accept_kubectl_trace_stderr(error)),
                         'R12 memory command stderr differs')
        output[key] = read(label+'.stdout')
        previous_end, previous_label = after, label
    return output, (previous_end, previous_label)


def _exact_metrics(raw, rows, *, namespace):
    """Rebind each projected Metrics row to the unique matching native source."""
    records = analysis.decode(raw)['items']
    for name, row in rows.items():
        selected, = [item for item in records if item['metadata']['name'] == name]
        analysis.require(selected == row and (not namespace
                         or row['metadata']['namespace'] == namespace),
                         'R12 copied Metrics row differs from native')


def _enclosed_metric(row, observer, phase_start, read_end):
    """Require the full encoded uncertainty interval before the native response fence."""
    lower, upper = analysis.metrics_interval(row)
    try:
        start = analysis.causal_event(lower, observer)
        end = analysis.causal_event(upper, observer)
    except ValueError:
        return False
    return phase_start <= start['lower_ns'] <= end['upper_ns'] <= read_end


def live_application(pod, expected_id):
    """Match one original Running application across clock and membership evidence."""
    status = pod['status']
    states = status.get('containerStatuses', [])
    if not isinstance(states, list) or len(states) != 1:
        return False
    state, = states
    return (not pod['metadata'].get('deletionTimestamp') and status['phase'] == 'Running'
            and state['name'] == 'empty' and isinstance(state['restartCount'], int)
            and not isinstance(state['restartCount'], bool) and state['restartCount'] == 0
            and set(state['state']) == {'running'} and isinstance(state['state']['running'], dict)
            and state['containerID'] == expected_id)


def _running_population(read, proof, job, worker, pods):
    """Join the claimed loaded sources to the Running snapshot and native proof."""
    running = analysis.decode(read('running.json'))
    observed = {}
    for pod in running:
        metadata = pod['metadata']
        owners = [ref for ref in metadata['ownerReferences'] if ref.get('controller') is True]
        analysis.require(len(owners) == 1 and owners[0]['kind'] == 'Job'
            and owners[0]['name'] == job['name'] and owners[0]['uid'] == job['uid']
            and metadata['namespace'] == job['namespace'] == 'default'
            and pod['status']['phase'] == 'Running' and pod['spec']['nodeName'] == worker,
            'R12 loaded Running Pod ownership differs')
        uid = metadata['uid']
        analysis.require(uid in proof['pods'] and live_application(
            pod, 'containerd://'+proof['pods'][uid]['container_id']),
            'R12 loaded Running population differs')
        observed[metadata['name']] = uid
    analysis.require(len(running) == len(observed) == len(pods) and observed == pods
                     and set(observed.values()) == set(proof['pods']),
                     'R12 loaded Running population differs')


def _phase_contract(data, phase, report, *, warmup, count):
    """Return the validated duration and attempt limit, preserving any reserve stop."""
    contract = (analysis.integer(data.get('requested_duration_seconds', 40)),
                analysis.integer(data.get('max_attempts', 9)))
    extended = phase == 'loaded' and (contract == STANDARD_LOADED
                                      or count == 10 and contract == TEN_LOADED
                                      or count in (100, 400) and contract == DENSE_LOADED)
    current = extended if phase == 'loaded' else contract == BASELINE
    analysis.require(current or not warmup and contract in ((40, 9), BASELINE),
                     'R12 memory phase duration or attempt limit differs')
    if 'sample_stop_reason' in data:
        analysis.require(extended and data['sample_stop_reason'] == LOADED_RESERVE_STOP,
                         'R12 memory sample stop reason differs')
        report['holds'].append('R12 loaded sampling stopped to reserve native commands')
    return contract


def metric_identity(record):
    """Ignore only the API response wrapper's creation timestamp."""
    return {**record, 'metadata': {
        key: value for key, value in record['metadata'].items() if key != 'creationTimestamp'}}


def conflicting_metric_attempts(observations, pods):
    """Quarantine every paired attempt sharing a conflicting source timestamp."""
    conflicts = []
    for name in [None, *sorted(pods)]:
        by_stamp = {}
        previous = -1
        for row in observations:
            record = row['node_metrics'] if name is None else row['pod_metrics'][name]
            stamp = analysis.timestamp(record['timestamp'])
            analysis.require(stamp >= previous, 'R12 Metrics source timestamp regressed')
            previous = stamp
            by_stamp.setdefault(stamp, []).append((
                analysis.integer(row['attempt']), metric_identity(record)))
        for stamp, versions in by_stamp.items():
            first = versions[0][1]
            if any(identity != first for _, identity in versions):
                conflicts.append({'source': 'node' if name is None else 'pod/'+name,
                                  'timestamp_ns': stamp,
                                  'attempts': [attempt for attempt, _ in versions]})
    return conflicts


def _phase_observer(read, data, run_id, worker, identity):
    """Match the worker's pinned clock to this run and the owner's entire phase."""
    capture = data['clock_capture']
    clock_id = 'node-'+str(worker)
    role = data['phase']+'-clock-'+clock_id+'.json'
    raw = read(role)
    pin = {'path': 'benchmark/'+role, 'bytes': len(raw), 'sha256': analysis.sha(raw)}
    analysis.require(analysis.encode(capture['clock']) == analysis.encode(pin),
                     'R12 phase clock pin differs')
    observer = analysis.validate_causal_clock(analysis.decode(raw),
        run_id.replace('-', ''), clock_id)
    start, end = (analysis.integer(capture[key]) for key in ('before_ns', 'after_ns'))
    analysis.require(identity == {key: observer[key] for key in ('node_uid', 'boot_id')}
        and observer['reference']['boot_id'] == data['capture_bounds']['owner_boot_id']
        and observer['samples'][0]['after_ns'] <= start < end
        <= observer['samples'][-1]['before_ns'],
        'R12 phase outside authenticated owner clock fences')
    return observer, start, end


def _replay_phase(read, result, phase, report, *, command_limit=512):
    """Verify one clock and bound each measured source to its native command sequence."""
    data = analysis.decode(read(phase+'.json'))
    analysis.require('clock_capture' in data, 'R12 memory phase has no clock capture receipt')
    capture = data['clock_capture']
    analysis.require(data['phase'] == phase and capture['reference'] == RAW_CLOCK
                     and capture['errors'] == [], 'R12 phase clock unavailable')
    warmup = result['resolved_inputs']['arm'] in WARMUP_MEMORY_ARMS
    count = analysis.integer(result['resolved_inputs']['pods'])
    contract = _phase_contract(data, phase, report, warmup=warmup, count=count)
    placement, = [row for row in result['placements'] if row['role'] == 'worker']
    worker, name = placement['vm_id'], placement['runtime_node']
    proof = analysis.decode(read('runtime-proof.json'))
    controller, = [int(vm) for vm in proof['nodes'] if vm != str(worker)]
    identity = proof['nodes'][str(worker)]
    analysis.require(data['node'] == identity, 'R12 memory worker Node/boot differs')
    pods = data['pod_uids']
    if phase == 'loaded':
        window = analysis.decode(read('memory-window.json'))
        analysis.require(pods == window['pod_uids'] and proof['job_uid'] == window['job_uid']
                         and len(pods) == len(set(pods.values())) == count,
                         'R12 loaded population differs')
    else:
        analysis.require(not pods, 'R12 idle phase contains workload Pods')
    observer, start, end = _phase_observer(read, data, result['run_id'], worker, identity)
    # Scheduling uses MONOTONIC, while portable bounds use MONOTONIC_RAW.
    # Allow one second for clock rate differences and the phase-start read.
    if ((warmup or contract in (STANDARD_LOADED, TEN_LOADED, DENSE_LOADED))
            and end-start < (contract[0]-1)*10**9):
        report['holds'].append('R12 '+phase+' memory phase ended before the requested duration')
    log = {}
    for line in read('commands.jsonl').splitlines():
        command = analysis.decode(line)
        label = command['receipt']
        analysis.require(label not in log and len(log) < command_limit,
                         'R12 command index differs')
        log[label] = command
    job, = [key for key, command in log.items()
            if analysis.integer(command['vm_id']) == controller
            and command['argv'] == KUBE+['create', '-f', '-', '-o', 'json']
            and analysis.integer(command['returncode']) == 0]
    submitted = analysis.decode(read(job+'.stdout'))['metadata']
    analysis.require(submitted['uid'] == proof['job_uid'],
                     'R12 phase Job submission differs')
    if pods:
        _running_population(read, proof, submitted, name, pods)
    routes = {'node': (controller, KUBE+['get', '--raw', METRICS_NODE]),
              'pods': (controller, KUBE+['get', '--raw', METRICS_PODS]),
              'free': (worker, list(FREE)), 'meminfo': (worker, list(MEMINFO))}
    conflicts = ()
    if phase == 'loaded' and warmup:
        conflicts = conflicting_metric_attempts(data['observations'], pods)
        analysis.require(analysis.encode(data.get('metrics_quarantine', []))
                         == analysis.encode(conflicts), 'R12 Metrics quarantine differs')
    _replay_observations(read, log, data['observations'], routes,
                         (start, end, name, identity['node_uid'], pods, observer),
                         report=report, submission=job, max_attempts=contract[1],
                         quarantine=conflicts)


def _sample_enclosures(row, context):
    """Return normalized timestamps for the sources enclosed in one sample."""
    start, _, worker, node_uid, pods, observer = context
    sources = [('node/'+worker, node_uid, 'node', row['node_metrics'])]
    sources.extend(('pod/'+name, uid, 'pods', row['pod_metrics'][name])
                   for name, uid in pods.items())
    enclosed = {}
    for name, uid, role, observation in sources:
        analysis.require(observation['metadata'].get('uid', uid) == uid,
                         'R12 Metrics source UID differs')
        read_end = row['raw_commands'][role]['after_ns']
        if _enclosed_metric(observation, observer, start, read_end):
            enclosed[name] = analysis.timestamp(observation['timestamp'])
    return enclosed


def _replay_observations(read, log, observations, routes, context, *, report, submission,
                         max_attempts, quarantine=()):
    start, end, worker, _, pods, _ = context
    previous = start, submission if pods else ''
    counts = {'node/'+worker: set(), **{'pod/'+name: set() for name in pods}}
    joint = {name: set() for name in counts}
    analysis.require(0 < len(observations) <= max_attempts, 'R12 memory observation cap differs')
    report['distinct_joint_metrics'] = dict.fromkeys(joint, 0)
    excluded_attempts = {n for group in quarantine for n in group['attempts']}
    if excluded_attempts:
        report['metrics_quarantine'] = quarantine
        report['distinct_enclosed_metrics'] = dict.fromkeys(counts, 0)
    last_attempt = 0
    for row in observations:
        attempt = analysis.integer(row['attempt'])
        analysis.require(last_attempt < attempt <= max_attempts,
                         'R12 memory observation order differs')
        last_attempt = attempt
        raw, previous = _native_observation(read, log, row, routes, previous)
        analysis.require(previous[0] <= end and (pods or previous[1] < submission)
                         and set(row['pod_metrics']) == set(pods)
                         and raw['free'].decode('ascii') == row['free_raw']
                         and raw['meminfo'].decode('ascii') == row['meminfo_raw'],
                         'R12 paired Linux read or memory phase fence differs')
        fields, = (line.split()[1:] for line in row['free_raw'].splitlines()
                   if line.startswith('Mem:'))
        analysis.require(len(fields) == 6 and all(value.isdecimal() for value in fields)
                         and analysis.integer(row['free_memory_bytes']) == int(fields[2]),
                         'R12 native Linux free memory differs')
        for key in ('MemTotal', 'MemFree', 'MemAvailable'):
            analysis.require(len(re.findall(r'^'+key+r':\s+[0-9]+ kB$', row['meminfo_raw'],
                                            re.MULTILINE)) == 1, 'R12 native meminfo differs')
        node = row['node_metrics']
        _exact_metrics(raw['node'], {worker: node}, namespace=None)
        _exact_metrics(raw['pods'], row['pod_metrics'], namespace='default')
        enclosed = _sample_enclosures(row, context)
        outside = [name for name in counts if name not in enclosed]
        sample = {'attempt': attempt, 'linux_enclosed': True,
                  'metrics_outside_provisional_range': outside}
        report['samples'].append(sample)
        if attempt in excluded_attempts:
            sample['qualification_excluded'] = 'conflicting Metrics source identity'
            continue
        for name, stamp in enclosed.items():
            counts[name].add(stamp)
        if not outside:
            report['joint_attempts'].append(attempt)
            for name, stamp in enclosed.items():
                joint[name].add(stamp)
            report['distinct_joint_metrics'] = {name: len(stamps) for name, stamps in joint.items()}
        report['distinct_enclosed_metrics'] = {name: len(stamps) for name, stamps in counts.items()}
    if min(report['distinct_enclosed_metrics'].values()) < 2:
        report['holds'].append('R12 fewer than two enclosed observations for a required source')
    if min(report['distinct_joint_metrics'].values()) < 2:
        report['holds'].append(
            'R12 fewer than two jointly enclosed intervals for a required source')
    elif not report['holds']:
        report['status'] = 'provisional_enclosures_observed'


def phase_report(phase):
    """Keep the original standalone and combined memory verdicts consistent."""
    return {'phase': phase, 'status': 'held', 'holds': [], 'samples': [],
            'distinct_enclosed_metrics': {}, 'joint_attempts': [], 'distinct_joint_metrics': {},
            'continuous_coverage': False, 'scientific_qualified': False,
            'producer_clock_qualified': False}


def replay(directory, phase):
    """Authenticate a portable result and report only provisional, discrete enclosures."""
    report = phase_report(phase)
    try:
        directory = Path(directory).absolute()
        result = result_bundle.load_result_bundle(directory)
        arm = result['resolved_inputs']['arm']
        analysis.require(phase in PHASES and result['procedure_id'] == 'wasm_memory'
                         and 10 in memory_densities(arm)
                         and result['resolved_inputs'] == {'arm': arm, 'pods': 10,
                             'pass': 'memory', 'sleep_time': 6000}, 'R12 memory control differs')
        _replay_phase(_artifact_reader(directory, result), result, phase, report)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    return report
