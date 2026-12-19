"""Discrete Metrics API samples and whole-worker counter windows for CPU stress."""

from copy import deepcopy
import re

from modules.benchmarks.analysis import (
    decode, integer, metrics_duration_ns, require, timestamp as timestamp_ns,
)


def _producer(row):
    # The API sets creationTimestamp per response, independently of the scrape.
    return {**row, 'metadata': {k: v for k, v in row['metadata'].items()
                               if k != 'creationTimestamp'}}


def _fresh_window(row, origin, vcpus):
    """Match the pinned Metrics Server's first window to a millisecond in this API second."""
    stamp = timestamp_ns(row['timestamp'])
    width = metrics_duration_ns(row['window'])
    end = origin+width
    require(len(row['timestamp']) == 20 and row['timestamp'].endswith('Z')
            and 10*10**9 <= width < 15*10**9 and end % 10**6 == 0
            and stamp <= end < stamp+10**9, 'unresolved fresh Pod CPU window')
    usage = row['containers'][0]['usage']
    rate = re.fullmatch(r'([0-9]{1,20})([num]?)', usage['cpu'])
    require(rate and set(usage) == {'cpu', 'memory'}
            and re.fullmatch(r'[0-9]+(?:Ki|Mi|Gi|Ti)?', usage['memory']),
            'unexpected fresh Pod usage')
    nanocores = int(rate[1])*{'n': 1, 'u': 1000, 'm': 10**6, '': 10**9}[rate[2]]
    require(nanocores <= vcpus*10**9, 'fresh Pod CPU rate exceeds worker capacity')
    return width, nanocores


def _window_change(old, current, binding, vcpus):
    """Allow only an advancing fresh-container window for the same bound Pod."""
    require(binding and binding[2] and old['binding'] == binding,
            'changed CPU scrape with duplicate timestamp')
    previous = _producer(old['raw'])
    current = _producer(current)
    container = {**previous['containers'][0], 'usage': current['containers'][0]['usage']}
    require(current == {**previous, 'window': current['window'], 'containers': [container]},
            'fresh Pod metric identity changed')
    # Kubelet exports float64 Unix seconds. Metrics Server converts them back to ns.
    _, _, created_at = binding
    created = timestamp_ns(created_at)
    origin = int(float(created)/1e9*1e9)
    first, first_rate = _fresh_window(previous, origin, vcpus)
    last, last_rate = _fresh_window(current, origin, vcpus)
    require(last > first, 'fresh Pod CPU window did not advance')
    # Metrics Server truncates the average rate to whole nanocores.
    require((last_rate+1)*last > first_rate*first, 'fresh Pod cumulative CPU decreased')
    # Kubelet sample times are truncated to milliseconds.
    require(last_rate*last-(first_rate+1)*first < vcpus*10**9*(last-first+10**6),
            'fresh Pod CPU increase exceeds worker capacity')
    return last-first


def cpu_observation(nodes, pods, current, previous, *, labels, bindings=None, vcpus=2):
    """Retain scrape windows, missing sets, duplicate scrapes and observed gaps explicitly."""
    require(nodes and not nodes.keys() & current.keys()
            and all(row['metadata']['name'] == name for name, row in nodes.items()),
            'CPU node differs')
    require(isinstance(pods['items'], list), 'invalid CPU Pod metrics list')
    selected, rows, gaps = {}, {}, []
    for row in pods['items']:
        metadata = row['metadata']
        name = metadata['name']
        if name not in current:
            continue
        require(name not in selected and metadata['namespace'] == 'default'
                and metadata.get('uid', current[name]) == current[name]
                and labels.items() <= metadata.get('labels', {}).items(),
                'duplicate/foreign CPU Pod record')
        selected[name] = row
    for name, row in {**nodes, **selected}.items():
        require(isinstance(row['timestamp'], str), 'metrics timestamp malformed')
        stamp = timestamp_ns(row['timestamp'])
        window = metrics_duration_ns(row['window'])
        require(window <= 300*10**9, 'CPU scrape window exceeds 300 seconds')
        usage = row['usage'] if name in nodes else row['containers'][0]['usage']
        if name not in nodes:
            require(len(row['containers']) == 1 and row['containers'][0]['name'] == 'empty',
                    'CPU container differs')
        require(re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:n|u|m)?', usage['cpu']) is not None,
                'CPU quantity malformed')
        uid = current.get(name)
        identity = (bindings or {}).get(uid)
        binding = (uid, identity['container_id'], identity.get('created_at')) if identity else None
        old = previous.get(name)
        duplicate = old is not None and stamp == old['timestamp_ns']
        record = {'raw': deepcopy(row), 'pod_uid': uid, 'window_seconds': window / 10**9}
        if old is not None:
            require(old['pod_uid'] == uid and (old['binding'] is None or old['binding'] == binding),
                    'CPU metric binding changed')
            require(stamp >= old['timestamp_ns'], 'CPU scrape moved backwards')
            if duplicate:
                if _producer(row) == _producer(old['raw']):
                    binding = old['binding']
                else:
                    delta = _window_change(old, row, binding, vcpus)
                    record['same_second_window_delta_ns'] = delta
                    duplicate = False
            elif stamp-window > old['timestamp_ns']:
                gaps.append({'name': name, 'after': old['timestamp_ns'] / 10**9,
                             'before': (stamp-window) / 10**9,
                             'reported_gap_ns': stamp-window-old['timestamp_ns']})
        previous[name] = {'timestamp_ns': stamp, 'raw': deepcopy(row),
                          'binding': binding, 'pod_uid': uid}
        rows[name] = {**record, 'duplicate': duplicate}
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


def worker_counters(raw, boot, previous, *, vcpus=2):
    """Validate consecutive guest reads without comparing guest and owner clock values."""
    read = decode(raw)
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
    expected = {'cpu'} | {f'cpu{i}' for i in range(vcpus)}
    require(ticks.keys() == expected, 'worker CPU topology differs')
    if previous:
        # iowait can decrease. guest and guest_nice are already included in user and nice.
        for name, row in ticks.items():
            deltas = [row[i]-previous['ticks'][name][i] for i in (0, 1, 2, 3, 5, 6, 7)]
            require(min(deltas) >= 0 and max(deltas) > 0, 'worker CPU counters stalled or reset')
    return {'boot_id': boot, 'ticks_per_second': read['ticks_per_second'], 'ticks': ticks,
            'before_ns': read['before_ns'], 'after_ns': read['after_ns']}


def _sample_end(sample, workers, earliest):
    """Check serial owner reads in placement order, independent of JSON key order."""
    counters = sample['worker_cpu']
    require(counters.keys() == set(workers), 'worker CPU membership differs')
    reads = [counters[name] for name in workers]
    if sample['phase'] == 'terminal':
        reads.append(sample)
    else:
        reads.insert(0, sample)
    for read in reads:
        start = integer(read['owner_before_ns'])
        end = integer(read['owner_after_ns'])
        require(earliest <= start < end, 'CPU sample reads overlap or move backwards')
        earliest = end
    return earliest


def completion_timing(samples, workers, *, submission_before_ns, last_incomplete_before_ns,
                      terminal_before_ns, terminal_after_ns):
    """Derive elapsed time and whole-worker bounds on the owner's raw clock alone."""
    require(workers and len(set(workers)) == len(workers), 'worker CPU membership differs')
    require(len(samples) >= 3 and samples[0]['phase'] == 'baseline'
            and samples[-1]['phase'] == 'terminal'
            and all(row['phase'] == 'running' for row in samples[1:-1]),
            'incomplete worker CPU series')
    require(integer(submission_before_ns) < integer(last_incomplete_before_ns)
            < integer(terminal_before_ns) < integer(terminal_after_ns),
            'Job poll order differs')
    require(_sample_end(samples[0], workers, 0) <= submission_before_ns
            < integer(samples[1]['owner_before_ns']), 'submission outside CPU samples')
    # Each incomplete Job and Pod check precedes its running sample. Only the
    # last such poll has a recorded timestamp, even with one running sample.
    end = submission_before_ns
    for sample in samples[1:-2]:
        end = _sample_end(sample, workers, end)
    require(end <= last_incomplete_before_ns < integer(samples[-2]['owner_before_ns']),
            'last incomplete poll outside CPU samples')
    require(_sample_end(samples[-2], workers, last_incomplete_before_ns) <= terminal_before_ns,
            'worker CPU read crosses terminal poll')
    _sample_end(samples[-1], workers, terminal_after_ns)

    first, last = samples[0]['worker_cpu'], samples[-1]['worker_cpu']
    bounds = {name: {
        'baseline_lead_ns_max': submission_before_ns-first[name]['owner_before_ns'],
        'terminal_lag_ns_max': last[name]['owner_after_ns']-terminal_after_ns,
    } for name in workers}
    return {'worker_bounds': bounds, 'clock': 'Continuum owner CLOCK_MONOTONIC_RAW',
            'scope': 'submission until observed current Job+Pod completion',
            'submission_before_ns': submission_before_ns, 'terminal_before_ns': terminal_before_ns,
            'terminal_after_ns': terminal_after_ns,
            'last_incomplete_before_ns': last_incomplete_before_ns,
            'observed_elapsed_ns': terminal_after_ns-submission_before_ns,
            'cpu_clock_equivalence': False}
