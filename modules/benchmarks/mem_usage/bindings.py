"""Bind a measured sleep workload to live runc tasks after its memory window."""

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_best_effort
from modules.benchmarks.analysis import decode, integer, require, sha, timestamp
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.mem_usage.measurement import PODS
from modules.benchmarks.wasm_memory import runtime as control
from modules.software.kube_kata.storage import verify_snapshotters

_TASKS = ('sudo', '-n', 'ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io', 'tasks', 'list')
_PYTHON = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c')
# The recovered amd64 image's BusyBox and exact Cmd, including its spaces.
BUSYBOX_SHA256 = '97ddcfce2d8f7504315984402d805d0194cecd45a4d3cd6d2ff8397dbeb66a8e'
COMMAND = ['sh', '-c', "    echo 'Start the application';     sleep ${SLEEP_TIME};     "
                       "echo 'End the application';     "]


def route(run, pause):
    """Check the selected default, sandbox image and loaded runtime configuration."""
    config = decode(run.command(run.worker, ('sudo', '-n', 'crictl', 'info')))['config']
    loaded = config['containerd']
    routes = loaded['runtimes']
    verify_snapshotters(routes, 'runc', 'overlayfs', live=True)
    handler = routes['runc']
    require(config['sandboxImage'] == pause and loaded['defaultRuntimeName'] == 'runc'
            and loaded['snapshotter'] == 'overlayfs'
            and handler['runtimeType'] == 'io.containerd.runc.v2'
            and handler['options']['SystemdCgroup'] is True
            and handler['options']['BinaryName'] == ''
            and all(handler[k] == '' for k in ('runtimePath', 'runtimeEngine', 'runtimeRoot',
                                                'baseRuntimeSpec')), 'Default runc route differs')
    return handler


def _check_sleep(record, seconds):
    config = record['info']['config']
    process = record['info']['runtimeSpec']['process']
    values = [e for e in process['env'] if e.startswith('SLEEP_TIME=')]
    require(process['args'] == COMMAND and values == ['SLEEP_TIME='+seconds]
            and [e['value'] for e in config['envs'] if e['key'] == 'SLEEP_TIME'] == [seconds],
            'Effective sleep command differs')


def _check_pair(run, pod, row, pair, pause):
    """Join the two native specs to exactly the pair observed at the measurement."""
    record, sandbox, bindings = row
    cid, sid = pair
    identity = kata.cri_identity(record, sandbox, pod, cid, run.reference, run.config_digest)
    app, = pod['status']['containerStatuses']
    life = control.cri_lifetime(record, sandbox, '')
    started = timestamp(app['state']['running']['startedAt'])
    require(identity['sandbox_id'] == sid and app['containerID'] == 'containerd://'+cid
            and life['started_ns']//10**9 == started//10**9
            and record['status']['imageRef'] == run.reference
            and record['status']['state'] == 'CONTAINER_RUNNING'
            and sandbox['status']['state'] == 'SANDBOX_READY'
            and sandbox['info']['image'] == pause
            and sandbox['info']['runtimeSpec']['process']['args'] == ['/pause'],
            'Measured CRI identity differs')
    containers = {}
    for native, kind in ((record, 'container'), (sandbox, 'sandbox')):
        key = native['status']['id']
        current = bindings[key]
        container, snapshot = current['container'], current['snapshot']
        info = native['info']
        require(integer(native['status']['metadata']['attempt']) == 0
                and info['runtimeSpec']['annotations']['io.kubernetes.cri.container-type'] == kind
                and set(info['runtimeOptions']) == {'systemd_cgroup'}
                and info['runtimeOptions']['systemd_cgroup'] is True
                and container['Runtime']['Options'] == {
                    'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='}
                and snapshot['Name'] == key and snapshot['Kind'] == 'Active',
                'Measured snapshot or runtime options differ')
        containers[key] = container
    kube_best_effort.check_binding(record, sandbox, containers, run.config_digest,
                                   runtime='runc', snapshotter='overlayfs')
    _check_sleep(record, '6000')


def check_task_absence(run):
    """Include the cache even after its API and CRI identities have been retired."""
    known = run.cids | run.sids
    if run.cache:
        known.update((run.cache['container_id'], run.cache['sandbox_id']))
    tasks = run.command(run.worker, _TASKS).decode().splitlines()
    rows = [line.split() for line in tasks[1:]]
    require(tasks and tasks[0].split() == ['TASK', 'PID', 'STATUS']
            and all(len(row) == 3 and row[0] not in known for row in rows),
            'Missing task list or workload task still present')


class RuncBindings:
    """Track verified process generations, including those observed before a failure."""

    def __init__(self, run, pause):
        self.run = run
        self.pause = pause
        self.generations = {}
        self.runtime = None

    def _record(self, pid, ticks):
        require(integer(pid) > 1 and integer(ticks) > 0 and pid not in self.generations,
                'Reused or invalid native process')
        self.generations[pid] = ticks

    def _task(self, native):
        """Read the actual host process while the Pod remains active."""
        run = self.run
        cid, pid = native['status']['id'], integer(native['info']['pid'])
        require(pid > 1, 'Invalid CRI task PID')
        raw = run.command(run.worker, _PYTHON+(trace.NATIVE,),
                          payload=canonical_json({'action': 'process', 'pid': pid}))
        proc = trace.process_identity(decode(raw), boot=run.boot, container_id=cid)
        require(proc['host_pid'] == pid, 'Task PID differs')
        self._record(pid, proc['start_ticks'])
        argv = native['info']['runtimeSpec']['process']['args']
        if argv == COMMAND:
            require(proc['executable'] == '/bin/busybox'
                    and proc['executable_sha256'] == BUSYBOX_SHA256, 'Sleep executable differs')
        else:
            require(argv == ['/pause'] and proc['executable'] == '/pause',
                    'Sandbox executable differs')
        require(proc['namespace_pid'] == 1
                and proc['cmdline_sha256'] == sha(('\0'.join(argv)+'\0').encode()),
                'Task command differs')
        return proc

    def _shims(self, sids):
        """Observe the selected shim set and the daemon's configured runc resolution."""
        run = self.run
        request = {'action': 'runtime', 'sandboxes': sorted(sids), 'binary': ''}
        raw = run.command(run.worker, _PYTHON+(control.NATIVE,), payload=canonical_json(request))
        doc = decode(raw)
        control.check_runtime(doc, run.boot, set(sids), task_pids=set(self.generations))
        for row in doc['shims'].values():
            self._record(row['pid'], row['start_ticks'])
        common = {'containerd': doc['containerd'], 'runc': doc['runc']}
        require(common['runc']['configured_binary'] == '' and self.runtime in (None, common),
                'Worker daemon or runc binary changed')
        self.runtime = common

    def verify(self, pods, pairs):
        """Bind exactly 100 distinct observed Pods and their 200 tasks on one boot."""
        run = self.run
        by_uid = {p['metadata']['uid']: p for p in pods}
        identifiers = {key for cid, sid in pairs.values() for key in (cid, sid)}
        require(len(pods) == len(by_uid) == PODS and by_uid.keys() == pairs.keys()
                and run.runtime == 'runc' and run.snapshotter == 'overlayfs'
                and len(identifiers) == 2*PODS
                and run.cids == {cid for cid, _ in pairs.values()}
                and run.sids == {sid for _, sid in pairs.values()}
                and run.cache['container_id'] not in identifiers
                and run.cache['sandbox_id'] not in identifiers
                and run.cache['pod_uid'] not in pairs, 'Incomplete measured identity set')
        route(run, self.pause)
        applications, sandboxes = {}, {}
        uids = sorted(pairs)
        for start in range(0, PODS, 10):
            group = uids[start:start+10]
            cids = [pairs[uid][0] for uid in group]
            _, rows, _ = kata.live_bindings(run.command, run.worker, cids, run.boot, run.reference,
                                             runtime='runc')
            for uid, row in zip(group, rows, strict=True):
                cid, sid = pairs[uid]
                _check_pair(run, by_uid[uid], row, pairs[uid], self.pause)
                applications[cid] = self._task(row[0])
                sandboxes[sid] = self._task(row[1])
            self._shims([pairs[uid][1] for uid in group])
        tasks = run.command(run.worker, _TASKS).decode().splitlines()
        control.check_live_tasks(tasks, applications, sandboxes)
        require(self.runtime['containerd']['pid'] not in self.generations,
                'Daemon and workload PID overlap')

    def verify_absence(self):
        """Check task IDs and every recorded generation after API and CRI cleanup."""
        run = self.run
        check_task_absence(run)
        processes = [{'pid': pid, 'start_ticks': ticks} for pid, ticks in self.generations.items()]
        for start in range(0, len(processes), 30):
            payload = canonical_json({'action': 'gone', 'processes': processes[start:start+30]})
            doc = decode(run.command(run.worker, _PYTHON+(control.NATIVE,), payload=payload))
            require(doc['boot_id'] == run.boot and doc['absent'] is True and doc['alive'] == [],
                    'Worker process absence unconfirmed')
