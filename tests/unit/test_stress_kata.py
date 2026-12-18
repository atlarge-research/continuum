"""Exercise the Kata CPU path with inert Kubernetes, containerd and worker replies."""

# pylint: disable=missing-function-docstring,protected-access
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
from modules.benchmarks.stress.kata import KataQemu
from tests.unit.test_stress_runtime import (
    UID, binding_records, node_list, pod_reply, prepared, run_fixture,
)


KATA = 'io.containerd.kata-qemu.v2'
HASHES = {kata.QEMU: '1'*64, kata.SHIM: '2'*64}


def wire(value):
    return json.dumps(value).encode()


def setup_run(root, workers=1):
    run = run_fixture(root, workers)
    run.kata = KataQemu(HASHES, 'software.module:stock', 'jaeger@sha256:'+'3'*64)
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
        with tempfile.TemporaryDirectory() as tmp:
            locked = prepared(Path(tmp), runtime='kata-qemu')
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
                        patch.object(kata, 'archive_hashes', return_value=HASHES) as hashes:
                    proof = KataQemu.from_software(locked.experiment, locked.plan, staged, forward)
                    archive.assert_called_once_with(
                        locked.experiment.software[0].config['kata_artifact'])
                    hashes.assert_called_once_with(archive.return_value)
                    self.assertEqual((proof.owner, proof.reference), (image.owner, reference))
                staged[0].immutable_ref = reference.split('@')[0]+'@sha256:'+'f'*64
                with self.assertRaises(ValueError):
                    kata.jaeger_reference(phase.images, staged, forward, image.owner)

    def test_exact_class_uid_and_handler_across_both_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp))
            run.nodes.clear()
            guests = {g.vm_id: g for g in (run.controller, *run.workers)}
            nodes = node_list(guests, {k: UID[:-1]+str(k) for k in guests})
            current = {'metadata': {'uid': UID, 'name': 'kata-qemu'}, 'handler': 'kata-qemu'}
            for warming in (True, False):
                run.warming = warming
                with patch.object(run, 'kube', side_effect=[nodes, wire(current)]) as query:
                    run.ready()
                    query.assert_called_with('get', 'runtimeclass', 'kata-qemu', '-o', 'json')
                request = run.request
                request['metadata']['uid'] = UID
                run.check_job(request)
                job_spec = request['spec']['template']['spec']
                pod_spec = pod_reply(run, 0)['spec']
                for spec in (job_spec, pod_spec):
                    self.assertEqual(spec['runtimeClassName'], 'kata-qemu')
                    for change in ({'runtimeClassName': None}, {'runtimeClassName': 'runc'},
                                   {'overhead': {'cpu': '1'}}):
                        with patch.dict(spec, change), self.assertRaises(ValueError):
                            run._check_spec(spec, pod=spec is pod_spec)
            deleting = {**current['metadata'], 'deletionTimestamp': 'now'}
            for change in ({'metadata': deleting}, {'handler': 'runc'},
                           {'metadata': {'uid': UID, 'name': 'other'}},
                           {'metadata': {'uid': 'b'+UID[1:], 'name': 'kata-qemu'}},
                           {'scheduling': {'tolerations': ['all']}}, {'overhead': {'cpu': '1'}}):
                with self.subTest(change=change), self.assertRaises(ValueError), \
                        patch.object(run, 'kube', side_effect=[nodes, wire({**current, **change})]):
                    run.ready()


def replies(run, pod, pid):
    """Build the real command sequence through both snapshot lookups."""
    record, sandbox = binding_records(run, pod)
    cid, sid = record['status']['id'], sandbox['status']['id']
    boot = run.hosts[pod['spec']['nodeName']].uuid
    for row in (sandbox, record):
        row['info'].update(runtimeType=KATA, pid=pid)
    sandbox['status']['runtimeHandler'] = sandbox['info']['runtimeHandler'] = 'kata-qemu'
    containers = [{'ID': row['status']['id'], 'Runtime': {'Name': KATA},
        'Snapshotter': 'overlayfs', 'SnapshotKey': row['status']['id'],
        'Image': run.reference if row is record else 'pause-image',
        'Spec': row['info']['runtimeSpec']} for row in (sandbox, record)]
    tasks = f'TASK PID STATUS\n{cid} {pid} RUNNING\n{sid} {pid} RUNNING\n'
    native = {'boot_id': boot, 'kvm_fds': ['/dev/kvm'], 'shim_configuration': kata.CONFIG,
        'vmm': {'pid': pid, 'start_ticks': 55, 'ppid': pid-1,
                'executable': kata.QEMU, 'executable_sha256': HASHES[kata.QEMU]},
        'shim': {'pid': pid-1, 'start_ticks': 50, 'executable': kata.SHIM,
                 'executable_sha256': HASHES[kata.SHIM],
                 'argv': [kata.SHIM, '-id', sid, '-namespace', 'k8s.io',
                          '-address', kata.CONTAINERD]}}
    return [record, sandbox, *containers, tasks.encode(), native, {'Name': sid}, {'Name': cid}]


def collector(run, guest):
    return {'Id': str(guest.vm_id)*64, 'Name': '/continuum-kata-'+guest.uuid,
            'State': {'Running': True}, 'Image': kata.JAEGER_CONFIG,
            'Config': {'Image': run.kata.reference, 'Labels': {
                'io.continuum.owner': run.kata.owner, 'io.continuum.guest_uuid': guest.uuid}}}


def bind(run, pod, records):
    run.assigned[pod['metadata']['uid']] = pod['spec']['nodeName']
    outputs = [r if isinstance(r, bytes) else wire(r) for r in records]
    with patch.object(run, 'command', side_effect=outputs) as command:
        run.bind(pod)
    return command.call_args_list


def route_info(**changes):
    selected = {'runtimeType': KATA, **changes}
    return wire({'config': {'containerd': {'defaultRuntimeName': 'runc',
                 'snapshotter': 'overlayfs', 'runtimes': {'kata-qemu': selected}}}})


CONFIG = f'[hypervisor.qemu]\npath="{kata.QEMU}"\n[runtime]\nenable_tracing=true\n'.encode()


class StressKataBindingTests(unittest.TestCase):
    """Reject mixed bindings, replaced software, duplicates and residual processes."""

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
                    self.assertEqual(calls[4].args[1][-2:], ('tasks', 'list'))
                    self.assertEqual(json.loads(calls[5].kwargs['payload']), {'pid': pid})
                    self.assertEqual([call.args[1][-1] for call in calls[-2:]],
                                     [r['status']['id'] for r in (data[1], data[0])])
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
                      'class', 'boot', 'ticks'):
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
                if fault in ('boot', 'ticks'):
                    with self.assertRaises(ValueError):
                        run._processes_absent('worker')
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
