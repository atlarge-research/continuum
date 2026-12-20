"""Match kube_kata CRI and containerd records, VMMs, parent shims and snapshots."""

from concurrent.futures import ThreadPoolExecutor, wait

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.empty_kata import cgroups, runtime as kata, trace

TASKS = ('sudo', '-n', 'ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io', 'tasks', 'list')


def observe_workers(pending, observe):
    """Run one ordered set of reads per worker and join every reader before cleanup."""
    if len(pending) == 1:
        observe(*next(iter(pending.items())))
        return
    with ThreadPoolExecutor(max_workers=len(pending)) as pool:
        reads = [pool.submit(observe, node, pods) for node, pods in pending.items()]
        # A first interrupt here still unwinds through the pool's blocking shutdown.
        wait(reads)
    for read in reads:
        read.result()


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
    require(native['boot_id'] == boot and kata.valid_generation(pair), 'Kata generation differs')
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


def _members(raw):
    lines = raw.splitlines()
    require(lines and len(set(lines)) == len(lines)
            and all(line.isascii() and line.isdecimal() and not line.startswith('0')
                    and len(line) <= 10 and 1 < int(line) < 2**31 for line in lines),
            'Invalid sandbox membership')
    return {int(line) for line in lines}


def _generations(tasks, native, group):
    """Match the thread count, parent and leader generation to the earlier KVM observation."""
    vmm = native['vmm']
    require(isinstance(tasks, list) and 2 <= len(tasks) <= 128, 'QEMU thread count differs')
    generations = {}
    for task in tasks:
        tid, ticks = integer(task['tid']), integer(task['start_ticks'])
        require(1 < tid < 2**31 and tid not in generations and task['state'] in ('R', 'S', 'D')
                and integer(task['num_threads']) == len(tasks)
                and integer(task['ppid']) == native['shim']['pid']
                and task['cgroup'] == '0::'+group+'\n' and ticks >= vmm['start_ticks'],
                'QEMU thread identity or cgroup differs')
        generations[tid] = ticks
    require(generations.get(vmm['pid']) == vmm['start_ticks'],
            'QEMU thread leader changed')
    return generations


def scope_threads(item, native, observed):
    """Require each QEMU task in the delegated sandbox while allowing other scope members."""
    unit, parent, group = cgroups.scope(item)
    properties = [f'Id={unit}', f'Slice={parent}', f'ControlGroup={group}', 'Delegate=yes',
                  'ActiveState=active', 'SubState=running', 'CPUAccounting=yes',
                  'MemoryAccounting=yes']
    require(item['pid'] == native['vmm']['pid'] and observed['type'] == 'domain\n'
            and sorted(observed['properties'].splitlines()) == sorted(properties),
            'Delegated QEMU scope differs')
    before = _generations(observed['before'], native, group)
    after = _generations(observed['after'], native, group)
    procs, threads = _members(observed['procs']), _members(observed['threads'])
    require(before == after and before.keys() <= threads
            and procs & before.keys() == {item['pid']},
            'QEMU thread set changed or incomplete')
    return set(before), (procs | threads) - before.keys()


def check_scopes(command, guest, boot, rows, native, *, seen, other_members):
    """Read each sandbox only after recording the VMM and shim generations for cleanup."""
    request = [{'pid': process['vmm']['pid'], 'pod_uid': sandbox['status']['metadata']['uid'],
                'sandbox_id': sandbox['status']['id']}
               for (_, sandbox, _), process in zip(rows, native, strict=True)]
    reply = decode(command(guest, cgroups.command(), payload=canonical_json(request)))
    require(set(reply) == {'boot_id', 'scopes', 'boot_after'}
            and reply['boot_id'] == reply['boot_after'] == boot
            and isinstance(reply['scopes'], list), 'QEMU scope batch or boot differs')
    for item, process, observed in zip(request, native, reply['scopes'], strict=True):
        tids, extra = scope_threads(item, process, observed)
        shim = process['shim']['pid']
        require(shim not in tids and seen.isdisjoint(tids | {shim}), 'Reused QEMU thread')
        seen.update(tids, (shim,))
        other_members.update(extra - {shim})
    # An extra member in an earlier scope can become a known VMM, shim or thread later.
    require(seen.isdisjoint(other_members), 'Measured Kata task in a foreign QEMU scope')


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
