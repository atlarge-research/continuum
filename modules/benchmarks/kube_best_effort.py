"""Check effective Kubernetes BestEffort settings against CRI and containerd."""

from modules.benchmarks.analysis import require


def _resources(record, sandbox):
    """Match the pinned Kubernetes BestEffort settings on the Pod and container."""
    for current in (record, sandbox):
        request = current['info']['config']['linux']['resources']
        require(request['cpu_period'] == 100000 and request['cpu_shares'] == 2
                and not request.get('unified')
                and not any(request.get(k) for k in ('cpu_quota', 'cpuset_cpus', 'cpuset_mems',
                            'memory_limit_in_bytes', 'memory_swap_limit_in_bytes')),
                'BestEffort resource request differs')
    status = record['status']['resources']['linux']
    spec = record['info']['runtimeSpec']
    actual = spec['linux']['resources']
    require(status['oomScoreAdj'] == '1000' and spec['process']['oomScoreAdj']
            == record['info']['config']['linux']['resources']['oom_score_adj'] == 1000,
            'BestEffort OOM priority differs')
    require(status['cpuQuota'] == status['memoryLimitInBytes'] == status['memorySwapLimitInBytes']
            == '0' and status['cpuShares'] == '2' and status['cpuPeriod'] == '100000'
            and status['cpusetCpus'] == status['cpusetMems'] == '' and not status.get('unified')
            and actual['cpu'] == {'period': 100000, 'shares': 2} and actual['memory'] == {}
            and not actual.get('unified'), 'BestEffort resource limits differ')
    pause = sandbox['info']['runtimeSpec']
    resources = pause['linux']['resources']
    require(resources['cpu'] == {'shares': 2} and not resources.get('memory')
            and not resources.get('unified'), 'BestEffort sandbox resources differ')
    annotations = pause['annotations']
    require(annotations['io.kubernetes.cri.sandbox-cpu-quota']
            == annotations['io.kubernetes.cri.sandbox-memory'] == '0'
            and annotations['io.kubernetes.cri.sandbox-cpu-period'] == '100000'
            and annotations['io.kubernetes.cri.sandbox-cpu-shares'] == '2',
            'BestEffort Pod limits differ')


def check_binding(record, sandbox, containers, config_digest, *, runtime, snapshotter):
    """Match both immutable container specs, the selected handler and their limits."""
    sid = sandbox['status']['id']
    uid = sandbox['status']['metadata']['uid']
    group = 'kubepods-besteffort-pod'+uid.replace('-', '_')+'.slice:cri-containerd:'
    require(record['status']['id'] != sid
            and sandbox['info']['image'] == containers[sid]['Image'], 'BestEffort sandbox differs')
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
                and info['snapshotter'] == container['Snapshotter'] == snapshotter
                and info['snapshotKey'] == container['SnapshotKey'] == status['id']
                and info['runtimeSpec'] == container['Spec'],
                'BestEffort containerd binding differs')
    handler = '' if runtime == 'runc' else runtime
    require(sandbox['info']['runtimeHandler'] == sandbox['status']['runtimeHandler'] == handler,
            'BestEffort runtime handler differs')
    config = record['info']['config']
    spec = record['info']['runtimeSpec']
    require(record['status']['image']['image'] == config['image']['image'] == config_digest
            and spec['annotations']['io.kubernetes.cri.image-name']
            == containers[record['status']['id']]['Image'], 'BestEffort image binding differs')
    require(not config.get('command') and not config.get('args'), 'Overridden image command')
    _resources(record, sandbox)
