"""Exercise the Kata CPU path with inert Kubernetes, containerd and worker replies."""

# pylint: disable=missing-function-docstring,protected-access
import base64
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from infrastructure.pinned_image_registry import SharedRegistry
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.kata import KataRuntime
from tests.unit.test_stress_runtime import (
    UID, binding_records, node_list, pod_reply, prepared, run_fixture,
)


KATA = 'io.containerd.kata-qemu.v2'
HASHES = {kata.QEMU: '1'*64, kata.SHIM: '2'*64}


def wire(value):
    return json.dumps(value).encode()


def setup_run(root, workers=1, *, arm='kata-qemu'):
    run = run_fixture(root, workers)
    hashes = dict(HASHES)
    if arm == 'kata-fc':
        hashes[kata.FC_EXECUTABLE] = kata.FIRECRACKER_SHA256
    run.kata = KataRuntime(hashes, 'software.module:stock', 'jaeger@sha256:'+'3'*64, arm)
    for worker in run.workers:
        worker.uuid = UID[:-1]+str(worker.vm_id)
        run.nodes[worker.vm_id] = {'boot_id': worker.uuid}
    return run


class StressKataInputTests(unittest.TestCase):
    """Match both selection and effective handler to the pinned software deployment."""

    def test_exact_runtime_metrics_and_overlayfs_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            locked = prepared(Path(tmp), runtime='kata-qemu')
            experiment = locked.experiment
            runtime.planned_scope(experiment, locked.plan)
            software, = experiment.software
            for change in ({'runtime': 'runc'}, {'runtime_filesystem': 'devmapper'},
                           {'clock_witness': {}}, {'pod_capacity': {}},
                           {'resource_metrics': {'r04_selection_capture': True}}):
                bad = replace(software, config={**software.config, **change})
                with self.subTest(change=change), self.assertRaises(ValueError):
                    runtime.planned_scope(replace(experiment, software=(bad,)), locked.plan)

    def test_pinned_collector_with_both_registry_modes_and_verified_archive(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm):
                self._check_archive(arm)

    def _check_archive(self, arm):
        with tempfile.TemporaryDirectory() as tmp:
            locked = prepared(Path(tmp), runtime=arm)
            phase, = (p for p in locked.plan.phases if p.phase == 'software')
            image, = (i for i in phase.images if i.role == 'jaeger')
            host = '127.0.0.1:5000'
            shared = SharedRegistry(host, 'continuum/test', (image,))
            for registry, alias in ((shared, shared.destination(image)),
                                    (SimpleNamespace(guest_authority=host), image.local_name)):
                reference = host+'/'+alias.split(':')[0]+'@'+image.source_manifest_digest
                staged = [SimpleNamespace(local_name=image.local_name, immutable_ref=reference)]
                forward = SimpleNamespace(registry=registry)
                with patch('modules.benchmarks.stress.kata.verify_archive') as archive, \
                        patch.object(kata, 'archive_hashes', return_value=dict(HASHES)) as hashes:
                    proof = KataRuntime.from_software(
                        locked.experiment, locked.plan, staged, forward)
                    archive.assert_called_once_with(
                        locked.experiment.software[0].config['kata_artifact'])
                    hashes.assert_called_once_with(archive.return_value)
                    self.assertEqual((proof.owner, proof.reference), (image.owner, reference))
                    self.assertEqual(proof.runtime, arm)
                    expected = dict(HASHES)
                    if arm == 'kata-fc':
                        expected[kata.FC_EXECUTABLE] = kata.FIRECRACKER_SHA256
                    self.assertEqual(proof.hashes, expected)
                staged[0].immutable_ref = reference.split('@')[0]+'@sha256:'+'f'*64
                with self.assertRaises(ValueError):
                    kata.jaeger_reference(phase.images, staged, forward, image.owner)

    def test_exact_class_uid_and_handler_across_both_jobs(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm):
                self._check_class(arm)

    def _check_class(self, arm):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), arm=arm)
            run.nodes.clear()
            guests = {g.vm_id: g for g in (run.controller, *run.workers)}
            nodes = node_list(guests, {k: UID[:-1]+str(k) for k in guests})
            current = {'metadata': {'uid': UID, 'name': arm}, 'handler': arm}
            for warming in (True, False):
                run.warming = warming
                with patch.object(run, 'kube', side_effect=[nodes, wire(current)]) as query:
                    run.ready()
                    query.assert_called_with('get', 'runtimeclass', arm, '-o', 'json')
                request = run.request
                request['metadata']['uid'] = UID
                run.check_job(request)
                job_spec = request['spec']['template']['spec']
                pod_spec = pod_reply(run, 0)['spec']
                for spec in (job_spec, pod_spec):
                    self.assertEqual(spec['runtimeClassName'], arm)
                    for change in ({'runtimeClassName': None}, {'runtimeClassName': 'runc'},
                                   {'overhead': {'cpu': '1'}}):
                        with patch.dict(spec, change), self.assertRaises(ValueError):
                            run._check_spec(spec, pod=spec is pod_spec)
            deleting = {**current['metadata'], 'deletionTimestamp': 'now'}
            for change in ({'metadata': deleting}, {'handler': 'runc'},
                           {'metadata': {'uid': UID, 'name': 'other'}},
                           {'metadata': {'uid': 'b'+UID[1:], 'name': arm}},
                           {'scheduling': {'tolerations': ['all']}}, {'overhead': {'cpu': '1'}}):
                with self.subTest(change=change), self.assertRaises(ValueError), \
                        patch.object(run, 'kube', side_effect=[nodes, wire({**current, **change})]):
                    run.ready()


def replies(run, pod, pid):
    """Build one Pod's raw CRI, containerd, task, process and snapshot observations."""
    record, sandbox = binding_records(run, pod)
    cid, sid = record['status']['id'], sandbox['status']['id']
    boot = run.hosts[pod['spec']['nodeName']].uuid
    engine = f'io.containerd.{run.runtime}.v2'
    filesystem = 'devmapper' if run.runtime == 'kata-fc' else 'overlayfs'
    for row in (sandbox, record):
        row['info'].update(runtimeType=engine, pid=pid, snapshotter=filesystem)
    sandbox['status']['runtimeHandler'] = sandbox['info']['runtimeHandler'] = run.runtime
    containers = [{'ID': row['status']['id'], 'Runtime': {'Name': engine},
        'Snapshotter': filesystem, 'SnapshotKey': row['status']['id'],
        'Image': run.reference if row is record else 'pause-image',
        'Spec': row['info']['runtimeSpec']} for row in (sandbox, record)]
    tasks = f'TASK PID STATUS\n{cid} {pid} RUNNING\n{sid} {pid} RUNNING\n'
    native = {'boot_id': boot, 'shim_configuration': kata.CONFIG,
        'kvm_fds': ['/dev/kvm', 'anon_inode:kvm-vcpu:0', 'anon_inode:kvm-vm'],
        'vmm': {'pid': pid, 'start_ticks': 55, 'ppid': pid-1,
                'executable': kata.QEMU, 'executable_sha256': HASHES[kata.QEMU]},
        'shim': {'pid': pid-1, 'start_ticks': 50, 'executable': kata.SHIM,
                 'executable_sha256': HASHES[kata.SHIM],
                 'argv': [kata.SHIM, '-id', sid, '-namespace', 'k8s.io',
                          '-address', kata.CONTAINERD]}}
    if run.runtime == 'kata-fc':
        native.update(kvm_fds=['anon_inode:kvm-vm', 'anon_inode:kvm-vcpu:0'],
                      shim_configuration=kata.FC_CONFIG)
        native['vmm'].update(executable=kata.FC_EXECUTABLE,
                             executable_sha256=kata.FIRECRACKER_SHA256,
                             argv=[kata.FC_EXECUTABLE, '--id', sid[:32]])
    return [record, sandbox, *containers, tasks.encode(), native,
            {'Name': sid, 'Kind': 'Active'}, {'Name': cid, 'Kind': 'Active'}]


def collector(run, guest):
    return {'Id': str(guest.vm_id)*64, 'Name': '/continuum-kata-'+guest.uuid,
            'State': {'Running': True}, 'Image': kata.JAEGER_CONFIG,
            'Config': {'Image': run.kata.reference, 'Labels': {
                'io.continuum.owner': run.kata.owner, 'io.continuum.guest_uuid': guest.uuid}}}


def encoded(value):
    return base64.b64encode(value if isinstance(value, bytes) else wire(value)).decode()


def batch(worker, replies_by_pod):
    """Build the common CRI and ctr observations and two independent task and process reads."""
    def command(argv, value):
        return {'argv': argv, 'returncode': 0, 'stdout': encoded(value), 'stderr': ''}

    rows, native = [], []
    tasks = b'TASK PID STATUS\n'
    prefix = ['ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io']
    for record, sandbox, pause, app, pair, processes, first, second in replies_by_pod:
        cid, sid = record['status']['id'], sandbox['status']['id']
        commands = [command(['crictl', 'inspect', '-o', 'json', cid], record),
                    command(['crictl', 'inspectp', '-o', 'json', sid], sandbox)]
        for container, snapshot in ((pause, first), (app, second)):
            commands.append(command(prefix+['containers', 'info', container['ID']], container))
            commands.append(command(prefix+['snapshots', '--snapshotter', container['Snapshotter'],
                                            'info', container['SnapshotKey']], snapshot))
        rows.append({'cid': cid, 'sid': sid, 'commands': commands})
        tasks += pair.partition(b'\n')[2]
        native.append(processes)
    return ({'boot_id': worker.uuid, 'containers': rows,
             'configuration': encoded(CONFIG)}, tasks, native)


def bind(run, pod, records):
    run.assigned[pod['metadata']['uid']] = pod['spec']['nodeName']
    worker = run.hosts[pod['spec']['nodeName']]
    document, tasks, native = batch(worker, [records])
    with patch.object(run, 'command', side_effect=[wire(document), tasks, wire(native)]) as command:
        run._bind_kata(worker, [pod])
    return command.call_args_list


def route_info(**changes):
    selected = {'runtimeType': KATA, **changes}
    return wire({'config': {'containerd': {'defaultRuntimeName': 'runc',
                 'snapshotter': 'overlayfs', 'runtimes': {'kata-qemu': selected}}}})


CONFIG = f'[hypervisor.qemu]\npath="{kata.QEMU}"\n[runtime]\nenable_tracing=true\n'.encode()


class StressKataBindingTests(unittest.TestCase):
    """Reject mixed bindings, replaced software, duplicates and residual processes."""

    def test_one_worker_reads_only_new_running_pods_in_one_batch_per_poll(self):
        for sizes in ((1, 7), (8,)):
            with self.subTest(sizes=sizes), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp))
                worker, = run.workers
                pods = [pod_reply(run, i) for i in range(8)]
                run.assigned = {pod['metadata']['uid']: 'worker' for pod in pods}
                end = 0
                for size in sizes:
                    group = pods[end:end+size]
                    data = [replies(run, pod, 500+2*i) for i, pod in enumerate(group, end)]
                    doc, tasks, native = batch(worker, data)
                    answers = [wire(doc), tasks, wire(native)]
                    end += size
                    if end == len(pods):
                        answers.extend([route_info(), CONFIG, wire([collector(run, worker)])])
                    with patch.object(run, 'command', side_effect=answers) as command:
                        run._bind_running(pods[:end])
                    self.assertEqual(command.call_count, len(answers))
                    first, tasks_call, processes = command.call_args_list[:3]
                    self.assertEqual(first.args[1][-1], kata.trace.BINDINGS)
                    self.assertEqual(json.loads(first.kwargs['payload']),
                                     {'cids': [v[0]['status']['id'] for v in data]})
                    self.assertEqual(tasks_call.args[1][-2:], ('tasks', 'list'))
                    self.assertEqual(processes.args[1][-1], kata.trace.NATIVE)
                    self.assertEqual(json.loads(processes.kwargs['payload']),
                                     {'pids': [v['vmm']['pid'] for v in native]})
                    self.assertEqual(len(run.processes), end)
                    self.assertEqual(len(run.routes), int(end == len(pods)))
                self.assertEqual(len(run.cri), 8)
                for pod in pods:
                    uid = pod['metadata']['uid']
                    self.assertEqual(run.cri[uid]['created_at'], '2026-12-18T07:48:43.305067072Z')
                    path = run.directory/'benchmark'/('binding-'+uid+'.json')
                    self.assertEqual(json.loads(path.read_bytes())['process'], run.processes[uid])

    def test_worker_batch_rejects_reordering_overlaps_and_invalid_native_replies(self):
        for fault in ('order', 'missing', 'duplicate', 'stderr', 'cleanup', 'rc', 'nested',
                      'config', 'tasks', 'foreign-key', 'bad-native', 'truncated', 'swapped'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp))
                pods = [pod_reply(run, i) for i in range(2)]
                run.assigned = {pod['metadata']['uid']: 'worker' for pod in pods}
                rows = [replies(run, pod, 500+2*i) for i, pod in enumerate(pods)]
                if fault == 'foreign-key':
                    rows[0][2]['SnapshotKey'] = rows[0][-2]['Name'] = 'another'
                doc, tasks, native = batch(run.workers[0], rows)
                first, second = doc['containers'][0], doc['containers'][1]
                if fault == 'order':
                    doc['containers'].reverse()
                elif fault == 'missing':
                    doc['containers'].pop()
                elif fault == 'duplicate':
                    second['cid'] = first['cid']
                elif fault == 'stderr':
                    second['commands'][2]['stderr'] = encoded(b'foreign')
                elif fault == 'cleanup':
                    second['commands'][3]['cleanup_errors'] = ['reap']
                elif fault == 'rc':
                    first['commands'][0]['returncode'] = False
                elif fault == 'nested':
                    body = wire(rows[0][0])
                    first['commands'][0]['stdout'] = encoded(b'{"info":{},'+body[1:])
                elif fault == 'config':
                    run.kata.configurations[2] = 'a'*64
                elif fault == 'tasks':
                    tasks = tasks.replace(b'502', b'500')
                elif fault == 'bad-native':
                    native[0]['kvm_fds'] = []
                elif fault == 'truncated':
                    native.pop()
                elif fault == 'swapped':
                    native.reverse()
                with patch.object(run, 'command', side_effect=[wire(doc), tasks, wire(native)]), \
                        self.assertRaises(ValueError):
                    run._bind_running(pods)
                self.assertFalse(run.routes)
                if fault == 'truncated':
                    gone = wire({'boot_id': run.workers[0].uuid, 'absent': True, 'alive': []})
                    with patch.object(run, 'command', return_value=gone) as probe, \
                            self.assertRaises(ValueError):
                        run._processes_absent('worker')
                    known = json.loads(probe.call_args.kwargs['payload'])['processes']
                    self.assertEqual({row['pid'] for row in known}, {499, 500})
                if fault in ('bad-native', 'swapped', 'foreign-key', 'config'):
                    self.assertEqual(len(run.processes), 2)
                    gone = wire({'boot_id': run.workers[0].uuid, 'absent': True, 'alive': []})
                    with patch.object(run, 'command', return_value=gone) as probe:
                        self.assertTrue(run._processes_absent('worker'))
                    checked = json.loads(probe.call_args.kwargs['payload'])['processes']
                    self.assertEqual({p['pid'] for p in checked}, {499, 500, 501, 502})

    def test_split_reads_cannot_share_a_vmm_or_parent_or_substitute_an_unrelated_pid(self):
        for fault in ('vmm', 'shim', 'other'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp))
                first, second = pod_reply(run, 0), pod_reply(run, 1)
                bind(run, first, replies(run, first, 500))
                data = replies(run, second, 500 if fault == 'vmm' else 502)
                if fault == 'shim':
                    data[5]['vmm']['ppid'] = data[5]['shim']['pid'] = 499
                if fault == 'other':
                    data[5]['vmm']['pid'] = 700
                with self.assertRaises(ValueError):
                    bind(run, second, data)
                gone = wire({'boot_id': run.workers[0].uuid, 'absent': True, 'alive': []})
                with patch.object(run, 'command', return_value=gone) as probe, \
                        self.assertRaisesRegex(ValueError, 'generation differs'):
                    run._processes_absent('worker')
                observed = json.loads(probe.call_args.kwargs['payload'])['processes']
                self.assertEqual({row['pid'] for row in observed},
                                 {499, 500, data[5]['vmm']['pid'], data[5]['shim']['pid']})

    def test_bad_second_container_read_keeps_both_attempted_ids_in_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp))
            run.attempted, run.uid = True, UID
            worker, = run.workers
            pods = [pod_reply(run, i) for i in range(2)]
            run.assigned = {pod['metadata']['uid']: 'worker' for pod in pods}
            doc, _, _ = batch(worker, [replies(run, pod, 500+2*i) for i, pod in enumerate(pods)])
            doc['containers'][1]['commands'][2]['returncode'] = 1
            with patch.object(run, 'command', return_value=wire(doc)), \
                    self.assertRaisesRegex(ValueError, 'batch command'):
                run._bind_running(pods)
            for index, row in enumerate(doc['containers']):
                entry = {'id': row['cid'], 'podSandboxId': f'{index+7000:064x}'}
                residual = wire({'containers': [entry]})
                with patch.object(run, 'command', side_effect=[b'{"items":[]}', residual]):
                    self.assertFalse(run._cri_absent(worker))
            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(run, 'command', side_effect=[b'{"items":[]}', b'{"containers":[]}']),
                  self.assertRaisesRegex(ValueError, 'generation differs')):
                run.cleanup()
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_new_container_cannot_reuse_an_earlier_sandbox_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp))
            first, second = pod_reply(run, 0), pod_reply(run, 1)
            bind(run, first, replies(run, first, 500))
            cid = run.cri[first['metadata']['uid']]['sandbox_id']
            state, = second['status']['containerStatuses']
            state['containerID'] = 'containerd://'+cid
            record, sandbox = binding_records(run, second)
            record['info']['sandboxID'] = sandbox['status']['id'] = 'd'*64
            with self.assertRaisesRegex(ValueError, 'CRI reuse'):
                run._record_cri(second, cid, record, sandbox)

    def test_incomplete_second_read_still_probes_the_first_pair_and_refuses_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp))
            run.attempted, run.uid = True, UID
            first, second = pod_reply(run, 0), pod_reply(run, 1)
            bind(run, first, replies(run, first, 500))
            run.assigned[second['metadata']['uid']] = 'worker'
            worker, = run.workers
            doc, tasks, _ = batch(worker, [replies(run, second, 502)])
            with patch.object(run, 'command', side_effect=[wire(doc), tasks, b'[]']), \
                    self.assertRaisesRegex(ValueError, 'process batch'):
                run._bind_running([first, second])
            gone = wire({'boot_id': worker.uuid, 'alive': [], 'absent': True})
            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(run, '_cri_absent', return_value=True),
                  patch.object(run, 'command', return_value=gone) as probe,
                  self.assertRaisesRegex(ValueError, 'generation differs')):
                run.cleanup()
            probe.assert_called_once()
            checked = json.loads(probe.call_args.kwargs['payload'])['processes']
            self.assertEqual({p['pid'] for p in checked}, {499, 500})
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_parallel_workers_keep_batches_and_processes_on_their_own_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), workers=2)
            pods = [pod_reply(run, i) for i in range(8)]
            run.assigned = {pod['metadata']['uid']: pod['spec']['nodeName'] for pod in pods}
            responses = {}
            for worker in run.workers:
                local = [pod for pod in pods if pod['spec']['nodeName'] == worker.name]
                rows = [replies(run, pod, 500+2*i) for i, pod in enumerate(local)]
                doc, tasks, native = batch(worker, rows)
                responses[worker.vm_id] = [wire(doc), tasks, wire(native), route_info(),
                                          CONFIG, wire([collector(run, worker)])]

            def read(worker, *_args, **_kwargs):
                return responses[worker.vm_id].pop(0)

            with patch.object(run, 'command', side_effect=read):
                run._bind_running(pods)
            self.assertEqual(run.routes.keys(), run.hosts.keys())
            self.assertEqual(run.processes.keys(), run.assigned.keys())
            for uid, native in run.processes.items():
                self.assertEqual(native['boot_id'], run.hosts[run.assigned[uid]].uuid)
            self.assertFalse(any(responses.values()))

    def test_both_jobs_bind_worker_local_generations_and_keep_exact_cleanup(self):
        for warmup in (True, False):
            with self.subTest(warmup=warmup), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp), workers=2)
                run.warming = warmup
                run.kata.class_uid = UID
                for index in range(run.count):
                    pod = pod_reply(run, index)
                    pid = 500+2*(index//2)
                    data = replies(run, pod, pid)
                    calls = bind(run, pod, data)
                    self.assertEqual(json.loads(calls[0].kwargs['payload']),
                                     {'cids': [data[0]['status']['id']]})
                    self.assertEqual(calls[1].args[1][-2:], ('tasks', 'list'))
                    self.assertEqual(json.loads(calls[2].kwargs['payload']), {'pids': [pid]})
                for node, worker in run.hosts.items():
                    responses = [route_info(), CONFIG, wire([collector(run, worker)])]
                    with patch.object(run, 'command', side_effect=responses):
                        run._runtime_identity(node, 'before')
                    run.completed = run.count
                    with patch.object(run, 'command', side_effect=responses):
                        run._runtime_identity(node, 'after')
                    gone = wire({'boot_id': worker.uuid, 'alive': [], 'absent': True})
                    with patch.object(run, 'command', return_value=gone) as command:
                        self.assertTrue(run._processes_absent(node))
                    self.assertIs(command.call_args.args[0], worker)
                    check = json.loads(command.call_args.kwargs['payload'])
                    self.assertEqual({r['pid'] for r in check['processes']},
                                     set(range(499, 499+2*run.per_worker)))
                self.assertEqual(len(run.kata.workers), 2)
                run.save_proof()
                proof = ('warmup-' if warmup else '')+'runtime-proof.json'
                doc = json.loads((run.directory/'benchmark'/proof).read_bytes())
                self.assertEqual(doc['kata-qemu'], run.routes)

    def test_rejected_native_identity_or_snapshot_still_requires_both_absences(self):
        for fault in ('pid', 'tasks', 'vmm', 'shim', 'parent', 'kvm', 'guest', 'snapshot',
                      'class', 'boot', 'ticks', 'committed', 'missing-kind'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp))
                pod = pod_reply(run, 0)
                data = replies(run, pod, 500)
                if fault == 'pid':
                    data[1]['info']['pid'] += 1
                elif fault == 'tasks':
                    data[4] = data[4].replace(b'500', b'501')
                elif fault in ('vmm', 'shim'):
                    data[5][fault]['executable_sha256'] = '0'*64
                elif fault == 'parent':
                    data[5]['vmm']['ppid'] = 1
                elif fault == 'kvm':
                    data[5]['kvm_fds'] = []
                elif fault == 'guest':
                    data[5]['shim']['argv'][2] = 'foreign'
                elif fault == 'snapshot':
                    data[-1]['Name'] = 'foreign'
                elif fault == 'committed':
                    data[-2]['Kind'] = 'Committed'
                elif fault == 'missing-kind':
                    del data[-1]['Kind']
                elif fault == 'class':
                    data[1]['info']['runtimeHandler'] = ''
                elif fault == 'boot':
                    data[5]['boot_id'] = 'other'
                else:
                    data[5]['shim']['start_ticks'] = True
                with self.assertRaises(ValueError):
                    bind(run, pod, data)
                if fault in ('pid', 'tasks'):
                    self.assertFalse(run.processes)
                    continue
                if fault in ('boot', 'ticks', 'parent'):
                    gone = wire({'boot_id': run.workers[0].uuid, 'alive': [], 'absent': True})
                    with patch.object(run, 'command', return_value=gone) as probe, \
                            self.assertRaisesRegex(ValueError, 'generation differs'):
                        run._processes_absent('worker')
                    if fault == 'boot':
                        probe.assert_not_called()
                    else:
                        checked = json.loads(probe.call_args.kwargs['payload'])['processes']
                        self.assertEqual({row['pid'] for row in checked},
                                         {500} if fault == 'ticks' else {500, 499})
                    continue
                still = wire({'boot_id': run.workers[0].uuid, 'alive': [499], 'absent': False})
                with patch.object(run, 'command', return_value=still) as command:
                    self.assertFalse(run._processes_absent('worker'))
                self.assertEqual(json.loads(command.call_args.kwargs['payload']),
                    {'action': 'gone', 'processes': [{'pid': 500, 'start_ticks': 55},
                                                     {'pid': 499, 'start_ticks': 50}]})

    def test_worker_rejects_reuse_and_changed_handler_configuration_or_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp))
            run.kata.class_uid = UID
            worker, = run.workers
            for index in range(run.count):
                pod = pod_reply(run, index)
                bind(run, pod, replies(run, pod, 500+2*index))
            existing = collector(run, worker)
            with patch.object(run, 'command', side_effect=[route_info(), CONFIG, wire([existing])]):
                run._runtime_identity('worker', 'before')
            run.completed = run.count
            other = deepcopy(existing)
            other['Config']['Labels']['io.continuum.guest_uuid'] = UID
            wrong_owner = deepcopy(existing)
            wrong_owner['Config']['Labels']['io.continuum.owner'] = 'another'
            for objects in ([], [existing, existing], [dict(existing, Id='e'*64)],
                            [dict(existing, Image='foreign')], [other], [wrong_owner]):
                with self.subTest(objects=objects), self.assertRaises(ValueError), \
                        patch.object(run, 'command',
                                     side_effect=[route_info(), CONFIG, wire(objects)]):
                    run._runtime_identity('worker', 'after')
            for bad in (route_info(runtimeType='io.containerd.runc.v2'),
                        route_info(snapshotter='devmapper')):
                with patch.object(run, 'command', side_effect=[bad]), self.assertRaises(ValueError):
                    run._runtime_identity('worker', 'after')
            for config in (CONFIG+b'\n', CONFIG.replace(b'true', b'false')):
                with self.assertRaises(ValueError), patch.object(run, 'command',
                        side_effect=[route_info(), config, wire([existing])]):
                    run._runtime_identity('worker', 'after')
            first, second, *_ = run.processes.values()
            for role in ('shim', 'vmm'):
                with patch.dict(second[role], pid=first[role]['pid']), \
                        patch.object(run, 'command', return_value=route_info()), \
                        self.assertRaisesRegex(ValueError, 'reused Kata'):
                    run._runtime_identity('worker', 'after')

    def test_bad_worker_boot_preserves_failure_and_checks_healthy_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), workers=2)
            run.attempted, run.uid = True, UID
            for index in range(2):
                pod = pod_reply(run, index)
                bind(run, pod, replies(run, pod, 500))
            first, second = run.processes.values()
            first['boot_id'] = 'other'
            gone = wire({'boot_id': second['boot_id'], 'absent': True, 'alive': []})
            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(run, '_cri_absent', return_value=True),
                  patch.object(run, 'command', return_value=gone) as command,
                  self.assertRaisesRegex(ValueError, 'generation differs')):
                run.cleanup()
            command.assert_called_once()
            self.assertIs(command.call_args.args[0], run.workers[1])
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_collector_rejects_duplicate_ownership_even_with_valid_value_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp))
            guest, = run.workers
            raw = wire([collector(run, guest)])
            key = b'"io.continuum.owner":'
            duplicate = raw.replace(key, key+b'"foreign",'+key)
            with self.assertRaises(ValueError):
                kata.collector_identity(duplicate, guest, run.kata.owner, run.kata.reference, None)
