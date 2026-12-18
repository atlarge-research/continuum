"""Discrete Metrics API samples and whole-worker counter windows for CPU stress."""

from datetime import datetime
import re

from modules.benchmarks.analysis import decode, require


def _timestamp(value):
    require(isinstance(value, str) and len(value) <= 64, 'metrics timestamp malformed')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(result.tzinfo is not None, 'metrics timestamp lacks timezone')
    return result.timestamp()


def cpu_observation(nodes, pods, current, previous, *, labels):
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
        old = previous.get(name)
        duplicate = old is not None and timestamp == old['timestamp']
        if old is not None:
            require(timestamp >= old['timestamp'], 'CPU scrape moved backwards')
            if duplicate:
                # Metrics response creation time may advance for the same scrape.
                comparable = [{**sample, 'metadata': {
                    key: value for key, value in sample['metadata'].items()
                    if key != 'creationTimestamp'}} for sample in (row, old['raw'])]
                require(comparable[0] == comparable[1],
                        'changed CPU scrape with duplicate timestamp')
            elif timestamp-float(window[:-1]) > old['timestamp']:
                gaps.append({'name': name, 'after': old['timestamp'],
                             'before': timestamp-float(window[:-1])})
        rows[name] = {'timestamp': timestamp, 'raw': row}
        previous[name] = rows[name]
        rows[name] = {'raw': row, 'duplicate': duplicate,
                      'pod_uid': current.get(name), 'window_seconds': float(window[:-1])}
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
