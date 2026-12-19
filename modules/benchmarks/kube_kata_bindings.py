"""Match kube_kata CRI and containerd records, VMMs, parent shims and snapshots."""

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, integer, require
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


def check_specs(record, sandbox, containers, config_digest, *, runtime, snapshotter, qos):
    """Match both immutable container specs, the selected handler and QoS group."""
    sid = sandbox['status']['id']
    uid = sandbox['status']['metadata']['uid']
    group = f"kubepods-{qos}-pod{uid.replace('-', '_')}.slice:cri-containerd:"
    require(record['status']['id'] != sid
            and sandbox['info']['image'] == containers[sid]['Image'], 'Sandbox differs')
    for current in (record, sandbox):
        info, status = current['info'], current['status']
        container = containers[status['id']]
        annotations = info['runtimeSpec']['annotations']
        metadata = {'attempt': 0, **info['config']['metadata']}
        require(integer(metadata['attempt']) == 0
                and canonical_json(metadata) == canonical_json(status['metadata'])
                and annotations['io.kubernetes.cri.sandbox-id'] == sid
                and annotations['io.kubernetes.cri.sandbox-uid'] == uid
                and info['runtimeSpec']['linux']['cgroupsPath'] == group+status['id']
                and info['runtimeType'] == container['Runtime']['Name']
                == f'io.containerd.{runtime}.v2'
                and info['snapshotter'] == container['Snapshotter'] == snapshotter
                and info['snapshotKey'] == container['SnapshotKey'] == status['id']
                and canonical_json(info['runtimeSpec']) == canonical_json(container['Spec']),
                'Containerd binding differs')
    handler = '' if runtime == 'runc' else runtime
    require(sandbox['info']['runtimeHandler'] == sandbox['status']['runtimeHandler'] == handler,
            'Runtime handler differs')
    config = record['info']['config']
    spec = record['info']['runtimeSpec']
    require(record['status']['image']['image'] == config['image']['image'] == config_digest
            and spec['annotations']['io.kubernetes.cri.image-name']
            == containers[record['status']['id']]['Image'], 'Image binding differs')
    require(not config.get('command') and not config.get('args'), 'Overridden image command')


def check_resources(record, sandbox, *, shares, oom):
    """Match both CRI requests, the pause task and the uncapped application settings."""
    for current in (record, sandbox):
        request = current['info']['config']['linux']['resources']
        require(request['cpu_period'] == 100000 and request['cpu_shares'] == shares
                and not request.get('unified')
                and not any(request.get(k) for k in ('cpu_quota', 'cpuset_cpus', 'cpuset_mems',
                            'memory_limit_in_bytes', 'memory_swap_limit_in_bytes')),
                'Resource request differs')
    status = record['status']['resources']['linux']
    spec = record['info']['runtimeSpec']
    actual = spec['linux']['resources']
    require(status['oomScoreAdj'] == str(oom) and spec['process']['oomScoreAdj']
            == record['info']['config']['linux']['resources']['oom_score_adj'] == oom,
            'OOM priority differs')
    require(status['cpuQuota'] == status['memoryLimitInBytes'] == status['memorySwapLimitInBytes']
            == '0' and status['cpuShares'] == str(shares) and status['cpuPeriod'] == '100000'
            and status['cpusetCpus'] == status['cpusetMems'] == '' and not status.get('unified')
            and actual['cpu'] == {'period': 100000, 'shares': shares} and actual['memory'] == {}
            and not actual.get('unified'), 'Resource limits differ')
    # CRI records the Pod's requested shares in the annotations. The pause task keeps two.
    pause = sandbox['info']['runtimeSpec']
    resources = pause['linux']['resources']
    require(resources['cpu'] == {'shares': 2} and resources.get('memory', {}) == {}
            and not resources.get('unified'), 'Sandbox resources differ')
    annotations = pause['annotations']
    require(annotations['io.kubernetes.cri.sandbox-cpu-quota']
            == annotations['io.kubernetes.cri.sandbox-memory'] == '0'
            and annotations['io.kubernetes.cri.sandbox-cpu-period'] == '100000'
            and annotations['io.kubernetes.cri.sandbox-cpu-shares'] == str(shares),
            'Pod limits differ')
