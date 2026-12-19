"""Read the systemd sandbox and QEMU tasks through a fixed, stdlib-only guest command."""

import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

PROC = Path('/proc')
GROUPS = Path('/sys/fs/cgroup')
PROPERTIES = ('Id', 'ActiveState', 'SubState', 'ControlGroup', 'Slice',
              'Delegate', 'CPUAccounting', 'MemoryAccounting')


def command():
    """Keep the exact observer source in the command ledger."""
    source = Path(__file__).read_text(encoding='utf-8')
    return ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', source)


def scope(item):
    """Derive the Burstable scope from Pod and sandbox IDs, never a supplied path."""
    pid, uid, sid = item['pid'], item['pod_uid'], item['sandbox_id']
    if not (set(item) == {'pid', 'pod_uid', 'sandbox_id'}
            and isinstance(pid, int) and not isinstance(pid, bool) and 1 < pid < 2**31
            and isinstance(uid, str) and str(UUID(uid)) == uid
            and isinstance(sid, str) and re.fullmatch('[0-9a-f]{64}', sid)):
        raise ValueError('Invalid QEMU scope request')
    unit = 'cri-containerd-'+sid+'.scope'
    parent = 'kubepods-burstable-pod'+uid.replace('-', '_')+'.slice'
    return unit, parent, '/kubepods.slice/kubepods-burstable.slice/'+parent+'/'+unit


def _read(path):
    with path.open('rb') as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError('QEMU scope input too large')
    return raw.decode('ascii')


def _tasks(pid):
    root = PROC/str(pid)/'task'
    tids = sorted(int(path.name) for path in root.iterdir())
    if not 1 <= len(tids) <= 128:
        raise ValueError('QEMU task count outside capture bounds')
    tasks = []
    for tid in tids:
        directory = root/str(tid)
        stat = _read(directory/'stat')
        fields = stat.rsplit(')', 1)[1].split()
        if int(stat.split(' ', 1)[0]) != tid:
            raise ValueError('QEMU task ID changed')
        tasks.append({'tid': tid, 'state': fields[0], 'ppid': int(fields[1]),
                      'num_threads': int(fields[17]), 'start_ticks': int(fields[19]),
                      'cgroup': _read(directory/'cgroup')})
    return tasks


def _observe(pid, unit, group):
    before = _tasks(pid)
    command_line = ['/usr/bin/systemctl', 'show', unit]+['--property='+p for p in PROPERTIES]
    reply = subprocess.run(command_line, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=3, check=True)
    if reply.stderr or len(reply.stdout) > 8192:
        raise ValueError('Unexpected systemd sandbox reply')
    root = GROUPS/group.lstrip('/')
    return {'before': before, 'properties': reply.stdout.decode('ascii'),
            'type': _read(root/'cgroup.type'), 'procs': _read(root/'cgroup.procs'),
            'threads': _read(root/'cgroup.threads'), 'after': _tasks(pid)}


def observe(request):
    """Collect two complete task snapshots around each scope and kernel membership read."""
    if not isinstance(request, list) or not 1 <= len(request) <= 8:
        raise ValueError('Invalid QEMU scope batch')
    targets = [scope(item) for item in request]
    boot = PROC/'sys/kernel/random/boot_id'
    initial = _read(boot).strip()
    scopes = [_observe(item['pid'], unit, group)
              for item, (unit, _, group) in zip(request, targets, strict=True)]
    return {'boot_id': initial, 'scopes': scopes, 'boot_after': _read(boot).strip()}


if __name__ == '__main__':
    payload = sys.stdin.buffer.read(4097)
    if len(payload) > 4096:
        raise ValueError('QEMU scope request too large')
    json.dump(observe(json.loads(payload)), sys.stdout)
