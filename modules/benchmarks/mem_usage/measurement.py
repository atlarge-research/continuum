"""Settled whole-worker MemFree readings for an owned Kubernetes workload."""

import re
from uuid import UUID

from modules.benchmarks.analysis import decode, integer, require

PODS = 100
SETTLE_SECONDS = 10
SAMPLES = 11
MAX_DELAY_NS = 250_000_000

# Use one worker process per window. Keep SSH and controller polling out of the samples.
_PROBE = '''
import json,sys,time
from pathlib import Path
boot = Path('/proc/sys/kernel/random/boot_id')
identity = boot.read_text().strip()
memory = Path('/proc/meminfo')
start = time.monotonic_ns()
samples = []
for index in range(int(sys.argv[2])):
    target = start+(int(sys.argv[1])+index)*10**9
    time.sleep(max(0, target-time.monotonic_ns())/10**9)
    before = time.monotonic_ns()
    raw = memory.read_text()
    after = time.monotonic_ns()
    samples.append({'before_ns':before, 'after_ns':after, 'meminfo':raw})
print(json.dumps({'boot_id':identity, 'end_boot_id':boot.read_text().strip(),
                  'start_ns':start, 'samples':samples}))
'''
COMMAND = ('/usr/bin/python3', '-I', '-B', '-c', _PROBE, str(SETTLE_SECONDS), str(SAMPLES))


def memory_kib(meminfo, key):
    """Read exactly one Linux kB field, retaining the native KiB precision."""
    require(isinstance(meminfo, str), 'Invalid meminfo')
    lines = [line for line in meminfo.splitlines() if line.partition(':')[0].strip() == key]
    require(len(lines) == 1, 'Expected one '+key+' entry')
    value = re.fullmatch(key+r':[ \t]+([0-9]{1,16}) kB', lines[0])
    require(value, 'Invalid '+key+' reading')
    return int(value[1])


def window(raw, boot_id):
    """Validate a complete cadence against absolute targets on one worker clock."""
    require(isinstance(raw, bytes) and 0 < len(raw) <= 128*1024, 'Invalid memory window size')
    record = decode(raw)
    require(isinstance(record, dict) and isinstance(boot_id, str)
            and str(UUID(boot_id)) == boot_id == record.get('boot_id') == record.get('end_boot_id'),
            'Worker boot changed')
    start = integer(record.get('start_ns'))
    samples = record.get('samples')
    require(isinstance(samples, list) and len(samples) == SAMPLES, 'Incomplete memory window')
    readings = []
    total = None
    for index, row in enumerate(samples):
        target = start+(SETTLE_SECONDS+index)*10**9
        require(isinstance(row, dict), 'Invalid memory sample')
        before, after = integer(row.get('before_ns')), integer(row.get('after_ns'))
        require(target <= before < after <= target+MAX_DELAY_NS, 'Memory sample outside schedule')
        meminfo = row.get('meminfo')
        measured = memory_kib(meminfo, 'MemTotal')
        free = memory_kib(meminfo, 'MemFree')
        require(total in (None, measured) and measured > 0 and free <= measured,
                'Worker total or free memory differs')
        total = measured
        readings.append(free)
    return {'start_ns': start, 'end_ns': samples[-1]['after_ns'],
            'total_kib': total, 'free_kib': readings}


def footprint(baseline, loaded, *, boot_id, ready_pods):
    """Estimate the signed worker decrease per Pod after independent membership checks."""
    require(isinstance(ready_pods, int) and ready_pods == PODS, 'Expected 100 owned Ready Pods')
    before, after = window(baseline, boot_id), window(loaded, boot_id)
    require(before['end_ns'] < after['start_ns'] and before['total_kib'] == after['total_kib'],
            'Memory windows overlap or worker memory changed')
    difference = sum(before['free_kib'])-sum(after['free_kib'])
    return {'baseline': before, 'loaded': after, 'ready_pods': ready_pods,
            'mib_per_pod': difference/(SAMPLES*1024*ready_pods)}
