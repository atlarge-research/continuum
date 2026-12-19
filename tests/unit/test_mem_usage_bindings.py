"""Replay complete containerd, CRI, process and cleanup replies for one memory worker."""

# pylint: disable=missing-function-docstring
from functools import partial
from types import SimpleNamespace
import unittest
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty.descriptor import IMAGE_PIN
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.mem_usage import bindings
from modules.benchmarks.mem_usage.workload import MemoryRun
from modules.benchmarks.wasm_memory import runtime as control
from tests.unit.test_stress_kata import batch
from tests.unit.test_stress_runtime import binding_records


START = '2026-01-01T10:00:00Z'
PAUSE = 'staged-pause'
TASKS = ('sudo', '-n', 'ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io', 'tasks', 'list')


def _process(pid, executable):
    return {'pid': pid, 'start_ticks': pid*10, 'sha256': 'a'*64, 'executable': executable}


def runc_config(pause=PAUSE):
    return {'config': {'sandboxImage': pause, 'containerd': {
        'snapshotter': 'overlayfs', 'defaultRuntimeName': 'runc', 'runtimes': {'runc': {
            'snapshotter': '', 'runtimeType': 'io.containerd.runc.v2',
            'options': {'SystemdCgroup': True, 'BinaryName': ''},
            'baseRuntimeSpec': '', 'runtimeRoot': '', 'runtimePath': '', 'runtimeEngine': ''}}}}}


class Worker:
    """Supply raw command streams for the exact Linux sleep image and native task set."""

    def __init__(self, run, pods, pause=PAUSE):
        self.run = run
        self.rows, self.pairs, self.shims, self.tasks = {}, {}, {}, {}
        self.config = runc_config(pause)
        self.daemon = _process(10, '/usr/bin/containerd')
        self.batches, self.absences = [], []
        self.table = b'TASK PID STATUS\n'
        for index, pod in enumerate(pods):
            self._add(pod, index)
        self.live = set()
        self.cleaned = False

    def _add(self, pod, index):
        run = self.run
        uid = pod['metadata']['uid']
        record, sandbox = binding_records(SimpleNamespace(warming=False, reference=run.reference),
                                          pod)
        cid, sid = record['status']['id'], sandbox['status']['id']
        config, spec = record['info']['config'], record['info']['runtimeSpec']
        config['envs'] = [{'key': 'SLEEP_TIME', 'value': '6000'}]
        config['image']['image'] = record['status']['image']['image'] = run.config_digest
        spec['process'].update(args=bindings.COMMAND.copy(), env=['SLEEP_TIME=6000'])
        record['status'].update(createdAt=START, startedAt=START, exitCode=0,
                                finishedAt='0001-01-01T00:00:00Z')
        sandbox['status']['createdAt'] = START
        pause = self.config['config']['sandboxImage']
        sandbox['info']['image'] = pause
        sandbox['info']['runtimeSpec']['process'] = {'args': ['/pause']}
        row = [record, sandbox]
        for native, kind, pid, image in ((sandbox, 'sandbox', 500+index, pause),
                                           (record, 'container', 700+index, run.reference)):
            identifier = native['status']['id']
            native['info'].update(pid=pid, runtimeOptions={'systemd_cgroup': True})
            spec = native['info']['runtimeSpec']
            spec['annotations']['io.kubernetes.cri.container-type'] = kind
            row.append({'ID': identifier, 'Spec': spec, 'Snapshotter': 'overlayfs',
                        'SnapshotKey': identifier, 'Image': image,
                        'Runtime': {'Name': 'io.containerd.runc.v2', 'Options': {
                            'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='}}})
            self.table += f'{identifier} {pid} RUNNING\n'.encode()
            self.tasks[pid] = {'boot_id': run.boot, 'host_pid': pid, 'namespace_pid': 1,
                'start_ticks': pid*10,
                'executable': '/pause' if identifier == sid else '/bin/busybox',
                'executable_sha256': '1'*64 if identifier == sid else
                    '97ddcfce2d8f7504315984402d805d0194cecd45a4d3cd6d2ff8397dbeb66a8e',
                'cgroup': '0::/cri-containerd-'+identifier+'.scope\n',
                'cmdline_sha256': sha(('\0'.join(spec['process']['args'])+'\0').encode())}
        self.rows[cid] = [*row, b'header\n', {}, {'Name': sid, 'Kind': 'Active'},
                          {'Name': cid, 'Kind': 'Active'}]
        self.pairs[uid] = (cid, sid)
        self.shims[sid] = {**_process(900+index, '/usr/bin/containerd-shim-runc-v2'),
                           'argv': ['shim', '-namespace', 'k8s.io', '-id', sid]}

    def command(self, guest, arguments, *, payload=None, timeout=30):
        if guest is not self.run.worker:
            raise AssertionError('wrong worker')
        if arguments == TASKS:
            return b'TASK PID STATUS\n' if self.cleaned else self.table
        if arguments == ('sudo', '-n', 'crictl', 'info'):
            return canonical_json(self.config)
        if arguments[:-1] != ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c'):
            raise AssertionError('unexpected transport')
        request = decode_json(payload)
        if arguments[-1] == kata.trace.RUNC_BINDINGS and timeout == 45:
            self.batches.append(request['cids'])
            worker = SimpleNamespace(uuid=self.run.boot)
            doc, _, _ = batch(worker, [self.rows[cid] for cid in request['cids']])
            del doc['configuration']
            return canonical_json(doc)
        if arguments[-1] == trace.NATIVE:
            return canonical_json(self.tasks[request['pid']])
        if arguments[-1] == control.NATIVE:
            return self.runtime(request)
        raise AssertionError('unknown command')

    def runtime(self, request):
        if request['action'] == 'runtime':
            return canonical_json({'boot_id': self.run.boot, 'containerd': self.daemon,
                'runc': {'path': '/usr/bin/runc', 'sha256': 'b'*64,
                         'version': 'runc version 1.2.0', 'configured_binary': ''},
                'shims': {key: self.shims[key] for key in request['sandboxes']}})
        if request['action'] == 'gone':
            rows = request['processes']
            self.absences.extend(rows)
            live = [r['pid'] for r in rows if r['pid'] in self.live]
            return canonical_json({'boot_id': self.run.boot, 'alive': live, 'absent': not live})
        raise AssertionError('unknown runtime action')


def measured_pods():
    """Give every measured sleep Pod a distinct UID and attempt-zero container."""
    return [{'metadata': {'uid': str(UUID(int=100+i)), 'name': 'work-'+str(i)},
             'status': {'containerStatuses': [{'containerID': f'containerd://{i:064x}',
                        'state': {'running': {'startedAt': START}}}]}} for i in range(100)]


class MemoryBindingTests(unittest.TestCase):
    """Native proof requires the current measured set on a single, unchanged worker."""

    def setUp(self):
        self.pods = measured_pods()
        self.run_state = SimpleNamespace(worker=object(), runtime='runc', snapshotter='overlayfs',
            boot=str(UUID(int=1)), config_digest=IMAGE_PIN['config_digest'], reference='pinned',
            request={'spec': {'parallelism': 100}},
            cache={'container_id': 'a'*64, 'sandbox_id': 'b'*64, 'pod_uid': str(UUID(int=2))})
        self.worker = Worker(self.run_state, self.pods)
        self.run_state.check_measured = partial(MemoryRun.check_measured, self.run_state)
        self.run_state.command = self.worker.command
        self.run_state.cids = set(self.worker.rows)
        self.run_state.sids = set(self.worker.shims)
        self.proof = bindings.RuncBindings(self.run_state, PAUSE)

    def verify(self):
        self.proof.verify(self.pods, self.worker.pairs)

    def test_exact_native_batches_and_cleanup(self):
        self.verify()
        self.assertEqual(list(map(len, self.worker.batches)), [10]*10)
        self.assertEqual(len(self.proof.generations), 300)
        with self.assertRaisesRegex(ValueError, 'task still present'):
            self.proof.verify_absence()
        self.worker.cleaned = True
        self.proof.verify_absence()
        self.assertEqual({r['pid']: r['start_ticks'] for r in self.worker.absences},
                         self.proof.generations)
        self.worker.live.add(999)
        with self.assertRaisesRegex(ValueError, 'absence'):
            self.proof.verify_absence()

    def test_cleanup_includes_retired_cache_tasks(self):
        for key in ('container_id', 'sandbox_id'):
            task_id = self.run_state.cache[key]
            self.worker.table = b'TASK PID STATUS\n'+task_id.encode()+b' 44 STOPPED\n'
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'task still present'):
                self.proof.verify_absence()
        self.worker.table = b'TASK PID STATUS\nother 555 RUNNING\n'
        self.proof.verify_absence()

    def test_cross_batch_pid_collision(self):
        self.worker.shims['c'+f'{99:063x}']['pid'] = 500
        with self.assertRaisesRegex(ValueError, 'PID overlap'):
            self.verify()

    def test_cross_batch_daemon_change(self):
        runtime = self.worker.runtime

        def replaced(request):
            if len(self.worker.batches) == 2:
                self.worker.daemon = _process(11, '/usr/bin/containerd')
            return runtime(request)

        self.worker.runtime = replaced
        with self.assertRaisesRegex(ValueError, 'daemon or runc binary changed'):
            self.verify()
        self.worker.cleaned = True
        self.worker.live.add(919)
        with self.assertRaisesRegex(ValueError, 'absence'):
            self.proof.verify_absence()
        self.assertEqual(len(self.proof.generations), 60)

    def test_substituted_task_executable(self):
        for pid, key, value in ((500, 'executable', '/tmp/other'),
                                (700, 'executable', '/tmp/other'),
                                (700, 'executable_sha256', 'e'*64)):
            with self.subTest(pid=pid, key=key):
                old = self.worker.tasks[pid][key]
                self.worker.tasks[pid][key] = value
                proof = bindings.RuncBindings(self.run_state, PAUSE)
                with self.assertRaisesRegex(ValueError, 'executable'):
                    proof.verify(self.pods, self.worker.pairs)
                self.assertIn(pid, proof.generations)
                self.worker.tasks[pid][key] = old

    def test_reused_identifier(self):
        self.run_state.cache['container_id'] = '0'*64
        with self.assertRaisesRegex(ValueError, 'identity set'):
            self.verify()

    def test_missing_current_task(self):
        self.worker.table = self.worker.table.replace(b' 799 RUNNING', b' 799 STOPPED')
        with self.assertRaisesRegex(ValueError, 'not running'):
            self.verify()

    def test_replacement_boot_or_runtime(self):
        self.worker.tasks[500]['boot_id'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'boot'):
            self.verify()
        self.worker.config['config']['containerd']['defaultRuntimeName'] = 'other'
        with self.assertRaisesRegex(ValueError, 'route'):
            self.verify()

    def test_reject_changed_native_evidence(self):
        for path, replacement in (
                ((0, 'status', 'imageRef'), 'different'),
                ((0, 'status', 'metadata', 'attempt'), False),
                ((0, 'info', 'runtimeSpec', 'process', 'args'), ['sleep', '6000']),
                ((0, 'info', 'runtimeSpec', 'process', 'env'), ['SLEEP_TIME=30']),
                ((0, 'info', 'config', 'linux', 'resources', 'cpu_quota'), 1000),
                ((1, 'status', 'metadata', 'uid'), str(UUID(int=400))),
                ((1, 'info', 'runtimeHandler'), 'runc'),
                ((1, 'info', 'runtimeOptions', 'systemd_cgroup'), 1),
                ((2, 'Snapshotter'), 'devmapper'),
                ((3, 'Runtime', 'Options', 'value'), 'other'),
                ((6, 'Name'), 'other'),
                ((7, 'Kind'), 'Committed')):
            row = self.worker.rows['0'*64]
            target = row
            for key in path[:-1]:
                target = target[key]
            key = path[-1]
            old = target.copy()
            target[key] = replacement
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.verify()
            target.clear()
            target.update(old)
