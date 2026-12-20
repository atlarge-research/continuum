"""Match a measured sleep workload to live tasks on their assigned workers."""

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_kata_bindings
from modules.benchmarks.analysis import decode, integer, require, sha, timestamp
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.kube_sleep import REDPLANET, check_attempt
from modules.benchmarks.wasm_memory import runtime as control
from modules.software.kube_kata.storage import verify_snapshotters

_PYTHON = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c')
TASKS_PER_READ = trace.PROCESS_LIMIT
# BusyBox in the recovered amd64 shell image.
COMMAND = list(REDPLANET.command)
BUSYBOX_SHA256 = '97ddcfce2d8f7504315984402d805d0194cecd45a4d3cd6d2ff8397dbeb66a8e'


def route(run, guest, pause):
    """Check the selected default, sandbox image and loaded runtime configuration."""
    config = decode(run.command(guest, ('sudo', '-n', 'crictl', 'info')))['config']
    loaded = config['containerd']
    routes = loaded['runtimes']
    require((run.runtime, run.snapshotter) in (('runc', 'overlayfs'), ('kata-qemu', 'overlayfs'),
            ('kata-qemu', 'devmapper'), ('kata-fc', 'devmapper')),
            'Unsupported sleep runtime or snapshotter')
    verify_snapshotters(routes, run.runtime, run.snapshotter, live=True)
    paths = ('runtimePath', 'runtimeEngine', 'runtimeRoot', 'baseRuntimeSpec')
    handler = routes['runc']
    require(config['sandboxImage'] == pause and loaded['defaultRuntimeName'] == 'runc'
            and loaded['snapshotter'] == 'overlayfs'
            and handler['runtimeType'] == 'io.containerd.runc.v2'
            and handler['options']['SystemdCgroup'] is True
            and handler['options']['BinaryName'] == ''
            and all(handler[k] == '' for k in paths), 'Default runc route differs')
    if run.runtime != 'runc':
        handler = routes[run.runtime]
        require(handler['runtimeType'] == f'io.containerd.{run.runtime}.v2'
                and handler['options'] is None and all(handler[k] == '' for k in paths),
                'Selected Kata route differs')
    return handler


def active_pair(record, sandbox, runtime, reference):
    """Match live application and sandbox roles to the staged image on the chosen handler."""
    require(record['status']['imageRef'] == reference, 'Sleep image reference differs')
    for native, kind in ((record, 'container'), (sandbox, 'sandbox')):
        annotations = native['info']['runtimeSpec']['annotations']
        require(annotations['io.kubernetes.cri.container-type'] == kind,
                'Sleep container type differs')
    return control.cri_lifetime(record, sandbox, '' if runtime == 'runc' else runtime)


def check_task_absence(run, guest):
    """Include the cache even after its API and CRI identities have been retired."""
    known = run.cids | run.sids
    if run.cache:
        known.update(run.cache.tasks)
    tasks = run.command(guest, kube_kata_bindings.TASKS).decode().splitlines()
    rows = [line.split() for line in tasks[1:]]
    require(tasks and tasks[0].split() == ['TASK', 'PID', 'STATUS']
            and all(len(row) == 3 and row[0] not in known for row in rows),
            'Missing task list or workload task still present')


def verify(run, proofs, pods, pairs, *, observer=kube_kata_bindings.observe_workers):
    """Partition the measured identities by their confirmed API and CRI placement."""
    count = run.request['spec']['parallelism']
    identifiers = {key for pair in pairs.values() for key in pair}
    require(len(pods) == count and pods.keys() == pairs.keys() and len(identifiers) == 2*count
            and run.cids == {cid for cid, _ in pairs.values()}
            and run.sids == {sid for _, sid in pairs.values()}
            and identifiers.isdisjoint(run.cache.tasks)
            and run.cache.pairs.keys().isdisjoint(pairs),
            'Incomplete measured identity set')
    require(proofs.keys() == run.workers.keys(), 'Expected binding for each sleep worker')
    pending = {}
    for name, proof in proofs.items():
        local = {uid: pair for uid, pair in pairs.items() if run.placements[uid] == name}
        require(proof.worker is run.workers[name] and len(local) == run.size.pods,
                'Sleep worker placement differs')
        pending[name] = local
    observer(pending, lambda name, local: proofs[name].verify(pods, local))


class _WorkerBindings:
    """Pin all observed processes to the guest and boot admitted before either Job."""

    def __init__(self, run, worker, pause):
        self.run = run
        self.worker = worker
        self.guest = worker.guest
        self.boot = worker.boot
        self.pause = pause
        self.generations = []
        self.incomplete = False

    def _task_table(self, pairs):
        """Keep retired or other workers' tasks out of the local PID checks."""
        raw = self.run.command(self.guest, kube_kata_bindings.TASKS)
        observed = {row.split()[0] for row in raw.decode().splitlines()[1:] if row.strip()}
        local = {key for pair in pairs.values() for key in pair}
        other = (self.run.cids | self.run.sids | self.run.cache.tasks)-local
        require(observed.isdisjoint(other), 'Workload task outside its phase or worker')
        return raw

    def check_pair(self, pod, row, pair):
        """Join the two native specs to exactly the pair observed at the measurement."""
        run = self.run
        record, sandbox, bindings = row
        cid, sid = pair
        identity = kata.cri_identity(record, sandbox, pod, cid, run.reference, run.config_digest)
        app, = pod['status']['containerStatuses']
        life = active_pair(record, sandbox, run.runtime, run.reference)
        started = timestamp(app['state']['running']['startedAt'])
        require(identity['sandbox_id'] == sid and app['containerID'] == 'containerd://'+cid
                and life['started_ns']//10**9 == started//10**9
                and record['status']['state'] == 'CONTAINER_RUNNING'
                and sandbox['status']['state'] == 'SANDBOX_READY'
                and sandbox['info']['image'] == self.pause
                and sandbox['info']['runtimeSpec']['process']['args'] == ['/pause'],
                'Measured CRI identity differs')
        containers = {}
        for native in (record, sandbox):
            key = native['status']['id']
            current = bindings[key]
            container, snapshot = current['container'], current['snapshot']
            check_attempt(native, run.runtime)
            runtime_options = container['Runtime']['Options']
            if run.runtime == 'runc':
                require(snapshot['Name'] == key and snapshot['Kind'] == 'Active',
                        'Measured runc snapshot differs')
                require(runtime_options == {
                            'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='},
                        'Measured runc options differ')
            else:
                require(runtime_options is None, 'Measured Kata options differ')
            containers[key] = container
        run.check_measured(self.worker, record, sandbox, containers)

    def verify_absence(self):
        """Check all task IDs and each observed generation after API and CRI cleanup."""
        failures = []
        try:
            check_task_absence(self.run, self.guest)
        except Exception as error:
            failures.append(str(error) or type(error).__name__)
        for start in range(0, len(self.generations), 30):
            payload = canonical_json({'action': 'gone',
                                      'processes': self.generations[start:start+30]})
            try:
                raw = self.run.command(self.guest, _PYTHON+(control.NATIVE,), payload=payload)
                doc = decode(raw)
                require(doc['boot_id'] == self.boot and doc['absent'] is True
                        and doc['alive'] == [],
                        'Worker process absence unconfirmed')
            except Exception as error:
                failures.append(str(error) or type(error).__name__)
        require(not failures, ' / '.join(failures))
        kind = 'runc' if self.run.runtime == 'runc' else 'Kata'
        require(not self.incomplete, f'Incomplete {kind} process coverage')


class RuncBindings(_WorkerBindings):
    """Track verified process generations, including those observed before a failure."""

    def __init__(self, run, worker, pause, *, grouped=True):
        super().__init__(run, worker, pause)
        self.grouped = grouped
        self.runtime = None

    def _remember(self, row, key):
        """Keep each usable PID and start tick before enforcing the complete batch join."""
        try:
            pid, ticks = integer(row[key]), integer(row['start_ticks'])
        except (KeyError, TypeError, ValueError):
            return
        if 1 < pid < 2**31 and ticks > 0:
            self.generations.append({'pid': pid, 'start_ticks': ticks})

    def _tasks(self, natives):
        """Read only the ordered application and pause PIDs from the verified CRI records."""
        run = self.run
        pids = [integer(native['info']['pid']) for native in natives]
        require(0 < len(pids) <= TASKS_PER_READ and len(set(pids)) == len(pids)
                and all(1 < pid < 2**31 for pid in pids), 'Invalid CRI task PIDs')
        if self.grouped:
            rows = decode(run.command(self.guest, _PYTHON+(trace.PROCESSES,),
                                      payload=canonical_json({'pids': pids})))
        else:
            rows = [decode(run.command(self.guest, _PYTHON+(trace.NATIVE,),
                           payload=canonical_json({'action': 'process', 'pid': pid})))
                    for pid in pids]
        require(isinstance(rows, list), 'Task observation batch differs')
        previous = {row['pid'] for row in self.generations}
        for row in rows:
            if (isinstance(row, dict) and row.get('boot_id') == self.boot
                    and row.get('host_pid') in pids):
                self._remember(row, 'host_pid')
        require(not previous.intersection(pids), 'Reused task PID')
        require(len(rows) == len(pids) and all(isinstance(row, dict) and 'error' not in row
                and row.get('boot_id') == self.boot for row in rows),
                'Incomplete task observation or changed boot')
        require([row.get('host_pid') for row in rows] == pids, 'Task PID differs')
        require(len(self.generations) == len(previous)+len(pids), 'Incomplete task generations')
        return [self._task(native, row) for native, row in zip(natives, rows, strict=True)]

    def _task(self, native, row):
        cid = native['status']['id']
        # check_specs already bound the CRI slice to this Pod UID and QoS class.
        parent = native['info']['runtimeSpec']['linux']['cgroupsPath'].partition(':')[0]
        qos = parent.partition('-pod')[0]
        scope = f'0::/kubepods.slice/{qos}.slice/{parent}/cri-containerd-{cid}.scope\n'
        require(row['cgroup'] == scope, 'Task cgroup differs')
        proc = trace.process_identity(row, boot=self.boot, container_id=cid)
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
        raw = run.command(self.guest, _PYTHON+(control.NATIVE,), payload=canonical_json(request))
        doc = decode(raw)
        previous = {row['pid'] for row in self.generations}
        if doc.get('boot_id') == self.boot and isinstance(doc.get('shims'), dict):
            for sid, row in doc['shims'].items():
                if sid in sids:
                    self._remember(row, 'pid')
        control.check_runtime(doc, self.boot, set(sids), task_pids=previous)
        require(len(self.generations) == len(previous)+len(sids), 'Incomplete shim generations')
        common = {'containerd': doc['containerd'], 'runc': doc['runc']}
        require(common['runc']['configured_binary'] == '' and self.runtime in (None, common),
                'Worker daemon or runc binary changed')
        self.runtime = common

    def verify(self, by_uid, pairs):
        """Bind both tasks of every measured Pod on one boot."""
        self.incomplete = True
        run = self.run
        require(run.runtime == 'runc', 'Expected the default runc route')
        route(run, self.guest, self.pause)
        applications, sandboxes = {}, {}
        uids = sorted(pairs)
        batch_size = TASKS_PER_READ//2
        for start in range(0, len(uids), batch_size):
            group = uids[start:start+batch_size]
            cids = [pairs[uid][0] for uid in group]
            _, rows, _ = kata.live_bindings(run.command, self.guest, cids, self.boot, run.reference,
                                             runtime='runc')
            for uid, row in zip(group, rows, strict=True):
                self.check_pair(by_uid[uid], row, pairs[uid])
            processes = self._tasks([native for row in rows for native in row[:2]])
            for uid, app, pause in zip(group, processes[::2], processes[1::2], strict=True):
                cid, sid = pairs[uid]
                applications[cid], sandboxes[sid] = app, pause
            self._shims([pairs[uid][1] for uid in group])
        tasks = self._task_table(pairs).decode().splitlines()
        control.check_live_tasks(tasks, applications, sandboxes)
        require(all(row['pid'] != self.runtime['containerd']['pid'] for row in self.generations),
                'Daemon and workload PID overlap')
        self.incomplete = False


class KataBindings(_WorkerBindings):
    """Bind the same memory window to a distinct VMM and parent shim for every Pod."""

    def _remember(self, native, count):
        """Keep valid siblings and later rows even if the worker reply is incomplete."""
        previous = len(self.generations)
        for row in native[:count]:
            for role in ('vmm', 'shim'):
                try:
                    record = kube_kata_bindings.generation(row, self.boot, role)
                except (KeyError, TypeError, ValueError):
                    continue
                self.generations.append(record)
        require(len(native) == count and len(self.generations) == previous+2*count
                and len({row['pid'] for row in self.generations}) == len(self.generations),
                'Incomplete or reused Kata VMM or shim')

    def verify(self, by_uid, pairs):
        """Check the loaded handler, both snapshots and the task and KVM identities."""
        self.incomplete = True
        run = self.run
        require(run.runtime in ('kata-qemu', 'kata-fc'), 'Expected a Kata route')
        route(run, self.guest, self.pause)
        # All Pods are Ready by this point. Bind every group to one common task table.
        tasks = self._task_table(pairs)
        pool, devices = self.worker.cache_pool, set()
        measured, other_members = set(), set()
        if (run.runtime, run.snapshotter) == ('kata-qemu', 'devmapper'):
            require(pool is not None, 'Missing QEMU cache pool')
        uids = sorted(pairs)
        for start in range(0, len(uids), 8):
            group = uids[start:start+8]
            cids = [pairs[uid][0] for uid in group]
            digest, rows, observed = kata.live_bindings(
                run.command, self.guest, cids, self.boot, run.reference,
                runtime=run.runtime, owner=run.software_owner, snapshotter=run.snapshotter)
            for uid, row in zip(group, rows, strict=True):
                self.check_pair(by_uid[uid], row, pairs[uid])
            pids, native = kube_kata_bindings.read_processes(
                run.command, self.guest, rows, tasks=tasks)
            self._remember(native, len(group))
            kube_kata_bindings.check_active(rows, pids, native, self.boot, run.hashes,
                                            runtime=run.runtime)
            require(self.worker.configuration == digest, 'Kata configuration changed')
            if run.snapshotter == 'devmapper':
                require(observed is not None and pool in (None, observed), 'Kata pool changed')
                pool = observed
                kube_kata_bindings.record_devices(rows, devices)
                if run.runtime == 'kata-qemu':
                    kube_kata_bindings.check_scopes(
                        run.command, self.guest, self.boot, rows, native,
                        seen=measured, other_members=other_members)
        self.incomplete = False
