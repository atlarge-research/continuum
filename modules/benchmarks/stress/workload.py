"""Check the pinned stress-ng workload independently of the Kubernetes exit status."""

import re

from modules.benchmarks.analysis import require
from modules.benchmarks.empty.trace import cri_messages
from modules.benchmarks.stress.descriptor import FILESYSTEMS


JOB_DEADLINE_SECONDS = 300
_COMMAND = ['sh', '-c', 'stress-ng --cpu 1 --timeout $TIMEOUT']


def _timeouts(environment):
    return [entry for entry in environment if entry.startswith('TIMEOUT=')]


def check_image(image):
    """Confirm the pinned image still supplies the shell command and default timeout."""
    config = image['info']['imageSpec']['config']
    require(config['Cmd'] == _COMMAND and not config.get('Entrypoint')
            and _timeouts(config['Env']) == ['TIMEOUT=30s'], 'stress image command differs')


def _resources(record, sandbox):
    """Match the pinned Kubernetes BestEffort settings on the Pod and container."""
    for current in (record, sandbox):
        request = current['info']['config']['linux']['resources']
        require(request['cpu_period'] == 100000 and request['cpu_shares'] == 2
                and not request.get('unified')
                and not any(request.get(k) for k in ('cpu_quota', 'cpuset_cpus', 'cpuset_mems',
                            'memory_limit_in_bytes', 'memory_swap_limit_in_bytes')),
                'stress resource request differs')
    status = record['status']['resources']['linux']
    spec = record['info']['runtimeSpec']
    actual = spec['linux']['resources']
    require(status['oomScoreAdj'] == '1000' and spec['process']['oomScoreAdj']
            == record['info']['config']['linux']['resources']['oom_score_adj'] == 1000,
            'stress OOM priority differs')
    require(status['cpuQuota'] == status['memoryLimitInBytes'] == status['memorySwapLimitInBytes']
            == '0' and status['cpuShares'] == '2' and status['cpuPeriod'] == '100000'
            and status['cpusetCpus'] == status['cpusetMems'] == '' and not status.get('unified')
            and actual['cpu'] == {'period': 100000, 'shares': 2} and actual['memory'] == {}
            and not actual.get('unified'), 'stress resource limits differ')
    pause = sandbox['info']['runtimeSpec']
    resources = pause['linux']['resources']
    require(resources['cpu'] == {'shares': 2} and not resources.get('memory')
            and not resources.get('unified'), 'stress sandbox resources differ')
    annotations = pause['annotations']
    require(annotations['io.kubernetes.cri.sandbox-cpu-quota']
            == annotations['io.kubernetes.cri.sandbox-memory'] == '0'
            and annotations['io.kubernetes.cri.sandbox-cpu-period'] == '100000'
            and annotations['io.kubernetes.cri.sandbox-cpu-shares'] == '2',
            'stress Pod limits differ')


def check_binding(record, sandbox, containers, timeout, config_digest, *, runtime='runc'):
    """Compare CRI to containerd and check the command and limits in the stored OCI spec."""
    sid = sandbox['status']['id']
    uid = sandbox['status']['metadata']['uid']
    group = 'kubepods-besteffort-pod'+uid.replace('-', '_')+'.slice:cri-containerd:'
    require(record['status']['id'] != sid
            and sandbox['info']['image'] == containers[sid]['Image'], 'stress sandbox differs')
    require(isinstance(runtime, str) and runtime in FILESYSTEMS, 'stress runtime differs')
    for current in (record, sandbox):
        info, status = current['info'], current['status']
        container = containers[status['id']]
        annotations = info['runtimeSpec']['annotations']
        require({'attempt': 0, **info['config']['metadata']} == status['metadata']
                and annotations['io.kubernetes.cri.sandbox-id'] == sid
                and annotations['io.kubernetes.cri.sandbox-uid'] == uid
                and info['runtimeSpec']['linux']['cgroupsPath'] == group+status['id']
                and info['runtimeType'] == container['Runtime']['Name']
                == f'io.containerd.{runtime}.v2'
                and info['snapshotter'] == container['Snapshotter'] == FILESYSTEMS[runtime]
                and info['snapshotKey'] == container['SnapshotKey'] == status['id']
                and info['runtimeSpec'] == container['Spec'], 'stress containerd binding differs')
    handler = '' if runtime == 'runc' else runtime
    require(sandbox['info']['runtimeHandler'] == sandbox['status']['runtimeHandler'] == handler,
            'stress runtime handler differs')
    config = record['info']['config']
    spec = record['info']['runtimeSpec']
    require(record['status']['image']['image'] == config['image']['image'] == config_digest
            and spec['annotations']['io.kubernetes.cri.image-name']
            == containers[record['status']['id']]['Image'], 'stress image binding differs')
    require(not config.get('command') and not config.get('args')
            and [e['value'] for e in config['envs'] if e['key'] == 'TIMEOUT'] == [timeout]
            and spec['process']['args'] == _COMMAND
            and _timeouts(spec['process']['env']) == ['TIMEOUT=30s', 'TIMEOUT='+timeout],
            'stress command or timeout differs')
    _resources(record, sandbox)


def check_log(body, timeout):
    """Require the complete initial stress-ng transcript, including a successful CPU run."""
    lines = cri_messages(body).decode().split('\n')[:-1]
    prefix = 'stress-ng: info:  [1] '
    seconds = timeout.removesuffix('s')
    require(len(lines) == 3 and all(line.split(b' ', 2)[1] == b'stderr'
                                    for line in body.splitlines())
            and lines[0] == prefix+f'setting to a {seconds} second run per stressor'
            and lines[1] == prefix+'dispatching hogs: 1 cpu', 'stress workload log differs')
    match = re.fullmatch(re.escape(prefix)+r'successful run completed in ([0-9]{1,3}\.[0-9]{2})s'
                         r'(?: \(([0-9]{1,2}) mins?, ([0-9]{1,2}\.[0-9]{2}) secs?\))?', lines[2])
    require(match, 'stress completion log differs')
    elapsed = int(match[1].replace('.', ''))  # hundredths of a second
    require(100*int(seconds) <= elapsed <= 100*JOB_DEADLINE_SECONDS, 'stress duration differs')
    if elapsed >= 6000 or match[2]:
        require(elapsed >= 6000 and match[2] and divmod(elapsed, 6000)
                == (int(match[2]), int(match[3].replace('.', ''))),
                'stress completion duration differs')
