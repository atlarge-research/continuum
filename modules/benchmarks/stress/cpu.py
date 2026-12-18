"""Discrete Metrics API samples and whole-worker counter windows for CPU stress."""

from copy import deepcopy
from datetime import datetime
import re

from modules.benchmarks.analysis import decode, metrics_interval, require, timestamp as timestamp_ns


def _timestamp(value):
    require(isinstance(value, str) and len(value) <= 64, 'metrics timestamp malformed')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(result.tzinfo is not None, 'metrics timestamp lacks timezone')
    return result.timestamp()


def _producer(row):
    # The API sets creationTimestamp per response, independently of the scrape.
    return {**row, 'metadata': {k: v for k, v in row['metadata'].items()
                               if k != 'creationTimestamp'}}


def _fresh_window(row, origin):
    """Match the pinned Metrics Server's first window to a millisecond in this API second."""
    stamp = timestamp_ns(row['timestamp'])
    width = stamp-metrics_interval(row)[0]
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
    require(nanocores <= 2*10**9, 'fresh Pod CPU rate exceeds two vCPUs')
    return width, nanocores


def _window_change(old, current, binding):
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
    first, first_rate = _fresh_window(previous, origin)
    last, last_rate = _fresh_window(current, origin)
    require(last > first, 'fresh Pod CPU window did not advance')
    # Metrics Server truncates the average rate to whole nanocores.
    require((last_rate+1)*last > first_rate*first, 'fresh Pod cumulative CPU decreased')
    # Kubelet sample times are truncated to milliseconds on this two-vCPU worker.
    require(last_rate*last-(first_rate+1)*first < 2*10**9*(last-first+10**6),
            'fresh Pod CPU increase exceeds two vCPUs')
    return last-first


def cpu_observation(nodes, pods, current, previous, *, labels, bindings=None):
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
        timestamp = _timestamp(row['timestamp'])
        window = row['window']
        require(isinstance(window, str) and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?s', window)
                and 0 < float(window[:-1]) <= 300, 'CPU scrape window malformed')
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
        duplicate = old is not None and timestamp == old['timestamp']
        record = {'raw': deepcopy(row), 'pod_uid': uid, 'window_seconds': float(window[:-1])}
        if old is not None:
            require(old['pod_uid'] == uid and (old['binding'] is None or old['binding'] == binding),
                    'CPU metric binding changed')
            require(timestamp >= old['timestamp'], 'CPU scrape moved backwards')
            if duplicate:
                if _producer(row) == _producer(old['raw']):
                    binding = old['binding']
                else:
                    record['same_second_window_delta_ns'] = _window_change(old, row, binding)
                    duplicate = False
            elif timestamp-float(window[:-1]) > old['timestamp']:
                gaps.append({'name': name, 'after': old['timestamp'],
                             'before': timestamp-float(window[:-1])})
        previous[name] = {'timestamp': timestamp, 'raw': deepcopy(row),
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


def worker_counters(raw, boot, previous):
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
    require(set(ticks) == {'cpu', 'cpu0', 'cpu1'}, 'worker CPU topology differs')
    if previous:
        # iowait can decrease. guest and guest_nice are already included in user and nice.
        for name, row in ticks.items():
            deltas = [row[i]-previous['ticks'][name][i] for i in (0, 1, 2, 3, 5, 6, 7)]
            require(min(deltas) >= 0 and max(deltas) > 0, 'worker CPU counters stalled or reset')
    return {'boot_id': boot, 'ticks_per_second': read['ticks_per_second'], 'ticks': ticks,
            'before_ns': read['before_ns'], 'after_ns': read['after_ns']}


def cpu_window(samples, submitted, completed):
    """Bound the extra whole-worker activity included around the observed Job interval."""
    require(len(samples) >= 3 and samples[0]['phase'] == 'baseline'
            and samples[-1]['phase'] == 'terminal'
            and all(row['phase'] == 'running' for row in samples[1:-1]),
            'incomplete worker CPU series')
    baseline = samples[0]['worker_cpu']
    require(baseline and all(row['worker_cpu'].keys() == baseline.keys() for row in samples),
            'worker CPU membership differs')
    bounds = {}
    for name, first in baseline.items():
        last = samples[-1]['worker_cpu'][name]
        require(first['owner_after_ns'] <= submitted < completed <= last['owner_before_ns'],
                'worker CPU reads do not bracket Job execution')
        bounds[name] = {'baseline_lead_ns_max': submitted-first['owner_before_ns'],
                        'terminal_lag_ns_max': last['owner_after_ns']-completed}
    return bounds
