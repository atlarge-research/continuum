"""Join Kata CRI tasks, VMM generations, parent shims and active snapshots."""

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.empty_kata import trace

TASKS = ('sudo', '-n', 'ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io', 'tasks', 'list')


def read_processes(command, worker, rows, *, tasks=None):
    """Read each CRI pair's common task PID, then observe all VMMs and their parents."""
    pids = [trace.cri_vmm_pid(record, sandbox) for record, sandbox, _ in rows]
    require(len(set(pids)) == len(rows), 'reused Kata VMM')
    if tasks is None:
        tasks = command(worker, TASKS)
    for (record, sandbox, _), pid in zip(rows, pids, strict=True):
        observed = trace.task_pid(tasks, record['status']['id'], sandbox['status']['id'])
        require(observed == pid, 'Kata CRI and ctr PID differ')

    native = decode(command(worker,
        ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
        payload=canonical_json({'pids': pids})))
    # Callers retain any usable generations for cleanup before checking the whole reply.
    require(isinstance(native, list), 'Kata process batch differs')
    return pids, native


def generation(native, boot, role):
    """Check a VMM or shim independently so a bad sibling cannot hide a valid process."""
    record = native[role]
    pair = {'pid': record['pid'], 'start_ticks': record['start_ticks']}
    require(native['boot_id'] == boot
            and all(isinstance(n, int) and not isinstance(n, bool) and n > 0
                    for n in pair.values()) and pair['pid'] > 1, 'Kata generation differs')
    return pair


def check_active(rows, pids, native, boot, hashes, *, runtime):
    """Bind the ordered process reply to each sandbox and both of its active snapshots."""
    for pid, observed, (_, sandbox, bindings) in zip(pids, native, rows, strict=True):
        sid = sandbox['status']['id']
        kata.process_identity(observed, pid, sid, boot, hashes, runtime=runtime)
        require(all(row['snapshot'].get('Name') == key
                    and row['snapshot'].get('Kind') == 'Active'
                    for key, row in bindings.items()),
                'Kata snapshot differs')


def record_devices(rows, known):
    """Reject any devmapper alias within a worker's current Job, including across reads."""
    for _, _, containers in rows:
        for binding in containers.values():
            for key in ('device', 'device_number', 'thin_id'):
                identity = (key, binding['devmapper'][key])
                require(identity not in known, 'Kata snapshot device reused')
                known.add(identity)
