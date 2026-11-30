"""Bound the stock 400-Pod worker's available disk, inodes and Linux tasks."""

# JSON booleans are invalid task and capacity counters.
# pylint: disable=unidiomatic-typecheck
FILESYSTEMS = ('/var/lib/containerd', '/var/lib/kubelet', '/var/log/pods')

PROBE = r'''
import json,os,subprocess
from pathlib import Path
root=Path('/sys/fs/cgroup')
assert (root/'cgroup.controllers').is_file()
groups={}
paths=['/kubepods.slice']
for unit in ('kubelet.service','containerd.service'):
    value=subprocess.check_output(['/usr/bin/systemctl','show','--property=ControlGroup',
        '--value',unit],timeout=5,text=True).strip()
    assert value.startswith('/') and value!='/' and '..' not in Path(value).parts
    paths.append(value)
for path in paths:
    while path!='/':
        location=root/path[1:]
        groups[path]={'current':int((location/'pids.current').read_text()),
                      'max':(location/'pids.max').read_text().strip()}
        path=str(Path(path).parent)
filesystems={}
for path in ('/var/lib/containerd','/var/lib/kubelet','/var/log/pods'):
    record=os.statvfs(path)
    filesystems[path]={'bytes':record.f_bavail*record.f_frsize,'inodes':record.f_favail,
                      'device':os.stat(path).st_dev}
tasks=int(Path('/proc/loadavg').read_text().split()[3].split('/')[1])
limit=min(int(Path('/proc/sys/kernel/'+name).read_text()) for name in ('pid_max','threads-max'))
print(json.dumps({'filesystems':filesystems,'task_current':tasks,'task_limit':limit,
                  'paths':paths,'groups':groups},sort_keys=True))
'''
COMMAND = ('/usr/bin/python3', '-I', '-B', '-c', PROBE)


def validate(document, count, *, tasks_per_pod=4):
    """Check conservative admission allowances before the still unmeasured workload."""
    # The configured floor is an admission allowance. Native app/pause/shim evidence
    # is checked separately and does not count all Linux threads.
    tasks = tasks_per_pod * count
    filesystems = document['filesystems']
    if (set(filesystems) != set(FILESYSTEMS) or any(
            set(info) != {'bytes', 'inodes', 'device'}
            or any(type(value) is not int or value < 0 for value in info.values())
            or info['bytes'] < count * 1024 * 1024 or info['inodes'] < 16 * count
            for info in filesystems.values())):
        raise ValueError('insufficient current worker filesystem blocks/inodes')
    paths = document['paths']
    if (len(paths) != 3 or len(set(paths)) != 3 or paths[0] != '/kubepods.slice'
        or not paths[1].endswith('/kubelet.service')
        or not paths[2].endswith('/containerd.service')):
        raise ValueError('current worker kubelet and containerd cgroup paths differ')
    groups = document['groups']
    expected = set()
    for path in paths:
        parts = path.strip('/').split('/')
        if not path.startswith('/') or any(piece in ('', '.', '..') for piece in parts):
            raise ValueError('invalid worker PID cgroup path')
        expected.update('/' + '/'.join(parts[:index]) for index in range(1, len(parts) + 1))
    if groups.keys() != expected:
        raise ValueError('worker PID cgroup ancestor set differs')
    current, limit = document['task_current'], document['task_limit']
    if (type(current) is not int or type(limit) is not int
        or current < 1 or limit - current < tasks):
        raise ValueError('insufficient current worker Linux task slots')
    for group in groups.values():
        value, maximum = group['current'], group['max']
        if type(value) is not int or value < 0 or not isinstance(maximum, str):
            raise ValueError('invalid current worker cgroup PID counters')
        if maximum == 'max':
            continue
        if (not (maximum.isascii() and maximum.isdecimal() and len(maximum) <= 18)
            or int(maximum) - value < tasks):
            raise ValueError('insufficient current worker cgroup PID headroom')
