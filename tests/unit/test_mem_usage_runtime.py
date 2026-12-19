"""Run a complete memory procedure through discovery and the portable result publisher."""

# pylint: disable=missing-function-docstring
from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

import yaml

from infrastructure.pinned_image_registry import OwnedRegistry, SharedRegistry
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import execution, kube_headroom, kube_sleep, result_bundle
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.mem_usage import admission, bindings, descriptor, measurement, workload
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from modules.software.kube_kata import artifact
from tests.unit.kubernetes_fixtures import kata_options
from tests.unit.test_mem_usage_bindings import Worker
from tests.unit.test_mem_usage_kata import KataWorker
from tests.unit.test_mem_usage_measurement import BOOT, memory_record
from tests.unit.test_mem_usage_membership import Group
from tests.unit.test_mem_usage_workload import Cache, END, LOG
from tests.unit.test_stress_inputs import RUN_ID, write_guest_inputs
from tests.unit.test_stress_kata import collector

ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT/'projects/kata-isolation'
CASES = {'runc': 'r07-mem-runc-w1-p100', 'kata-qemu': 'r07-mem-kata-qemu-overlayfs-w1-p100',
         'kata-fc': 'r07-mem-kata-fc-devmapper-w1-p100'}
HASHES = {kata.QEMU: artifact.QEMU_SHA256, kata.SHIM: artifact.SHIM_SHA256}
AUTHORITY = '127.0.0.1:5000'


def prepared(root, shared=False, *, arm='runc', case=None, profile=None, **changes):
    """Supply private profiles for the unchanged project YAML."""
    config = {'base_path': str(root/'runtime'), 'cpu_pin': True, 'delete_on_exit': True,
              'guest_release': '22.04'}
    if shared:
        config['registry_namespace'] = 'continuum/test'
    options = kata_options(arm, metrics=True)
    options.update(kube_deployment='pod', cache_worker=True)
    options['node_artifact'].update(sha256=kube_sleep.NODE_PIN,
                                    manifest_sha256=kube_sleep.MANIFEST_PIN)
    options.update(changes)
    env = {'kind': 'ContinuumEnvironment', 'provider': {'name': 'qemu', 'config': config}}
    software = {'kind': 'ContinuumSoftware', 'software': {'modules': [{
        'id': 'stock', 'type': 'kube_kata', 'assign_to': {'match': {'tier': 'cloud'}},
        'config': options}]}}
    for key, name, document in (('environment', 'kata-study-local', env),
                                ('software', profile or f'kata-study-{arm}-local', software)):
        path = root/'.continuum/configs/profiles'/key/(name+'.yaml')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({'schema_version': 1, **document}))
    source = case if isinstance(case, Path) else PROJECT/((case or CASES[arm])+'.yaml')
    with patch.dict(os.environ, {'HOME': str(root)}):
        return prepare_lock(resolve_experiment(source))


def _staged(pin, registry):
    destination = registry.destination(pin).partition(':')[0]
    return SimpleNamespace(local_name=pin.local_name, bindings=((pin.owner, pin.role),),
        immutable_ref=f'{AUTHORITY}/{destination}@{pin.source_manifest_digest}',
        identity=SimpleNamespace(config_digest=pin.expected_config_digest,
            manifest_digest=pin.source_manifest_digest, platform='linux/amd64'))


def _node(guest):
    version = 'v1.27.0-16+1b4ffff113e941.r03corr1'
    flags = ('NetworkUnavailable', 'MemoryPressure', 'DiskPressure', 'PIDPressure')
    info = {'systemUUID': guest.uuid, 'bootID': BOOT if guest.vm_id == 2 else str(UUID(int=81)),
            'architecture': 'amd64', 'operatingSystem': 'linux', 'osImage': 'Ubuntu 22.04.5 LTS',
            'containerRuntimeVersion': 'containerd://1.7.27', 'kubeletVersion': version,
            'kubeProxyVersion': version, 'kernelVersion': '5.15.0-198-generic'}
    return {'kind': 'Node', 'apiVersion': 'v1',
            'metadata': {'uid': str(UUID(int=guest.vm_id+70)), 'name': guest.name.replace('_', '')},
            'spec': {'podCIDR': f'10.244.{guest.vm_id-1}.0/24'},
            'status': {'nodeInfo': info,
                'capacity': {'cpu': '8', 'pods': '110', 'memory': '64Gi'},
                'allocatable': {'cpu': '8', 'pods': '110', 'memory': '63Gi'},
                'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
                'conditions': [{'type': key, 'status': 'False'} for key in flags]
                              + [{'type': 'Ready', 'status': 'True'}]}}


class Wire:
    """Replace SSH and waits, preserving complete arguments, payloads and native replies."""

    case = None
    run_class = workload.MemoryRun
    group_class = Group

    def __init__(self, parent, *, shared=False, arm='runc', **options):
        with TemporaryDirectory() as source:
            self.locked = prepared(Path(source), shared, arm=arm, case=self.case, **options)
        self.root = parent/UUID(RUN_ID).hex
        self.root.mkdir(mode=0o700)
        workers = len(self.locked.experiment.infrastructure.resources)-1
        self.inputs = write_guest_inputs(self.root, self.locked, workers, shared=shared)
        del self.inputs['experiment.lock']
        software, = (p for p in self.locked.plan.phases if p.phase == 'software')
        registry = (SharedRegistry(AUTHORITY, 'continuum/test', software.images) if shared
                    else OwnedRegistry(AUTHORITY, AUTHORITY, 'a'*64, True, 'b'*32))
        pin, = self.locked.plan.phases[-1].images
        pause = admission.software_image(self.locked.experiment, self.locked.plan, 'pause')
        self.staged = _staged(pin, registry), _staged(pause, registry)
        names = ['cloud_controller', *(f'cloud{i}' for i in range(2, workers+2))]
        guests = tuple(SimpleNamespace(vm_id=i, name=prefix+'_operator', ip=f'192.168.100.{i+1}',
                       uuid=str(UUID(int=i+30)), owner_id='local', owner_login='operator')
                       for i, prefix in enumerate(names, 1))
        self.forwards = SimpleNamespace(guests=guests, registry=registry)
        self.deployment = SimpleNamespace(bindings=guests, ssh_key=self.root/'unused',
                                          known_hosts=self.root/'guest_known_hosts')
        self.nodes = [_node(g) for g in guests]
        self.total_kib = 64*1024**2
        self.available = 60000000
        hashes, ref, owner = {}, '', ''
        if arm != 'runc':
            jaeger, = (i for i in software.images if i.role == 'jaeger')
            self.staged += (_staged(jaeger, registry),)
            ref, owner = self.staged[-1].immutable_ref, jaeger.owner
            hashes = {**HASHES, kata.FC_EXECUTABLE: kata.FIRECRACKER_SHA256}
            target = SimpleNamespace(kata=SimpleNamespace(reference=ref, owner=owner))
            self.collector = collector(target, guests[1])
            self.runtime_class = {'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                'metadata': {'uid': str(UUID(int=88)), 'name': arm}, 'handler': arm}
        per_worker = self.locked.experiment.benchmark.config['pods']//workers
        self.run = self.run_class(self.root, None, *guests[:2], self.staged[0].immutable_ref,
            pin.expected_config_digest, hashes, ref, owner, runtime=arm, boot=BOOT,
            snapshotter=self.locked.experiment.software[0].config['runtime_filesystem'],
            size=kube_headroom.worker_size(per_worker), additional_workers=guests[2:])
        self.cache = Cache(self.run, pause=self.staged[1].immutable_ref)
        self.group = self.group_class(self.run)
        worker = Worker if arm == 'runc' else KataWorker
        self.native = worker(self.run, self.group.pods, self.staged[1].immutable_ref)
        self.native.cleaned = True
        self.created, self.deleted, self.windows = [], [], []
        self.active, self.completed = None, False
        self.late_warmup = None
        self.residual = None
        self.flannel = {'metadata': {'namespace': 'kube-flannel', 'uid': str(UUID(int=45)),
            'name': 'flannel', 'labels': {'app': 'flannel'}, 'resourceVersion': '12'},
            'spec': {'nodeName': self.run.worker_name, 'hostNetwork': True, 'containers': [{}]},
            'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}]}}
        self.now = 0

    def _get_job(self, name):
        if not self.active:
            return b''
        if name != self.active['metadata']['name']:
            raise AssertionError('other Job')
        if self.active == self.cache.job:
            status = self.cache.done if self.completed else self.cache.waiting
            return {**self.active, 'status': status}
        return self.active

    def _read_api(self, args):
        if args == ('get', 'runtimeclass', self.run.runtime, '-o', 'json'):
            return self.runtime_class
        if args[:2] == ('get', 'nodes'):
            return {'kind': 'List', 'apiVersion': 'v1', 'items': self.nodes}
        if args[:2] == ('get', 'job'):
            return self._get_job(args[2])
        if args[:2] == ('get', '--raw'):
            if args[2].endswith('/proxy/configz'):
                return {'kubeletconfig': {'maxPods': 110}}
            rows = []
            if self.active == self.cache.job:
                rows = [self.cache.ended if self.completed else self.cache.pod]
                self.completed = True
            elif self.active:
                rows = self.group.pods
            elif self.deleted and self.late_warmup:
                rows, self.late_warmup = [self.late_warmup], None
            if args[2].startswith('/api/v1/pods?'):
                rows = [self.flannel, *rows]
            return {'kind': 'PodList', 'apiVersion': 'v1',
                    'metadata': {'resourceVersion': '806'}, 'items': rows}
        raise AssertionError(args)

    def _api(self, args, data):
        if args[0] == 'get':
            return self._read_api(args)
        if args[0] == 'create':
            phase = decode_json(data)['metadata']['labels']['continuum.io/phase']
            self.created.append(phase)
            self.active = self.cache.job if phase == 'warmup' else self.group.job
            self.native.cleaned = phase == 'warmup'
            return self.active
        if args[:2] == ('delete', '--raw'):
            uid = decode_json(data)['preconditions']['uid']
            if uid != self.active['metadata']['uid']:
                raise AssertionError('foreign delete')
            self.deleted.append(uid)
            current = self.active
            if current == self.cache.job:
                current = self._get_job(current['metadata']['name'])
            deleted = deepcopy(current)
            deleted['metadata'].update(deletionTimestamp=END, finalizers=['foregroundDeletion'])
            self.native.cleaned = True
            self.active = None
            return deleted
        raise AssertionError(args)

    def _cri(self, operation):
        digest = self.run.config_digest
        if operation == 'pull':
            return f'Image is up to date for {digest}\n'.encode()
        if operation == 'inspecti':
            return {'status': {'id': digest, 'repoDigests': [self.run.reference]},
                    'info': {'imageSpec': {'config': {'Cmd': bindings.COMMAND}}}}
        if operation in ('inspect', 'inspectp'):
            return self.cache.application if operation == 'inspect' else self.cache.sandbox
        if operation == 'pods':
            return {'items': self.group.sandboxes if self.active else []}
        if operation == 'ps':
            if self.windows and self.residual:
                return {'containers': [self.residual]}
            return {'containers': self.group.apps if self.active else []}
        raise AssertionError(operation)

    def window(self):
        self.windows.append(self.active is not None)
        if self.active:
            self.flannel['metadata']['resourceVersion'] = '13'
            return memory_record(50*10**9, 30102400)
        return memory_record(10**9, 30000000)

    def _system(self, args):
        if args == ('sudo', '-n', '/usr/bin/test', '-c', '/dev/kvm'):
            return b''
        if args == ('sudo', '-n', 'docker', 'inspect', 'continuum-kata-'+self.run.worker.uuid):
            return [self.collector]
        if args[:3] == ('sudo', '-n', 'cat'):
            path = kata.FC_CONFIG if self.run.runtime == 'kata-fc' else kata.CONFIG
            assert args == ('sudo', '-n', 'cat', path)
            return self.native.configuration
        if args[-1] == '/proc/sys/kernel/random/boot_id':
            return (self.run.boot+'\n').encode()
        if args[-1] == '/proc/meminfo':
            return f'MemTotal: {self.total_kib} kB\nMemAvailable: {self.available} kB\n'.encode()
        raise AssertionError(args)

    def _worker(self, args, data, timeout):
        if args[0] == '/usr/bin/cat' or args[:3] in (
                ('sudo', '-n', '/usr/bin/test'), ('sudo', '-n', 'docker'), ('sudo', '-n', 'cat')):
            return self._system(args)
        if args == measurement.COMMAND:
            return self.window()
        if args[:3] == ('sudo', '-n', 'crictl') and args[3] != 'info':
            return self._cri(args[3])
        if args[-1] == trace.NATIVE and decode_json(data)['action'] == 'log':
            return {'boot_id': self.run.boot, 'path': self.cache.path, 'sha256': sha(LOG),
                    'bytes': len(LOG), 'data': b64encode(LOG).decode()}
        return self.native.command(self.run.worker, args, payload=data, timeout=timeout)

    def capture(self, argv, payload, timeout, **_kwargs):
        args = tuple(shlex.split(argv[-1]))
        controller = args[0] == '/usr/bin/kubectl'
        expected = self.run.controller if controller else self.run.worker
        if not argv[-2].endswith('@'+expected.ip):
            raise AssertionError('wrong guest')
        raw = self._api(args[3:], payload) if controller else self._worker(args, payload, timeout)
        return 0, raw if isinstance(raw, bytes) else canonical_json(raw), b''

    def sleep(self, seconds):
        self.now += seconds

    def publish(self, *, failure=False):
        locked = self.locked
        procedure = load_benchmark_runtime(locked, repo_root=ROOT)
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)
        primary, evidence = None, None
        with (patch.object(kube_sleep, 'time', clock), patch.object(kata, 'time', clock),
              patch.object(kata, 'verify_archive') as archive,
              patch.object(kata, 'archive_hashes', return_value=dict(HASHES)) as hashes,
              patch.object(execution, 'capture', self.capture)):
            try:
                evidence = procedure.run_benchmark(locked.experiment, locked.plan, self.deployment,
                                                    None, self.staged, self.forwards, self.root)
            except execution.BenchmarkFailure as error:
                if not failure:
                    raise
                primary = error
        if self.run.runtime == 'runc':
            archive.assert_not_called()
        elif not failure:
            archive.assert_called_once_with(locked.experiment.software[0].config['kata_artifact'])
            hashes.assert_called_once_with(archive.return_value)
        if failure and primary is None:
            raise AssertionError('invalid memory run succeeded')
        procedure.finalize_result(SimpleNamespace(
            run_id=RUN_ID, directory=self.root, primary_failure=primary, benchmark=evidence,
            lock_sha256=sha(locked.serialized), phase_completed='benchmark', cleanup='verified',
            teardown_failure=None, retained_artifacts=tuple(self.inputs.items())))
        return result_bundle.load_result_bundle(self.root)


class MemoryRuntimeTests(unittest.TestCase):
    """Use the ordinary project case, software and benchmark owners with an inert transport."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        self.parent = Path(self.enterContext(TemporaryDirectory()))

    def test_project_uses_the_stock_software_and_pinned_100_pod_procedure(self):
        locked = prepared(self.parent)
        load_software_runtimes(locked.experiment, locked.plan, repo_root=ROOT)
        self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id, 'mem_usage')
        options = locked.experiment.benchmark.config
        for change in ({'runtime': 'other'}, {'pods': 50}, {'sleep_time': 6000.0},
                       {'limits': {}}, {'image_pins': {'worker': {
                            **descriptor.IMAGE_PIN, 'config_digest': 'sha256:'+'1'*64}}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        for change in ({'cache_worker': False}, {'kube_deployment': 'call'},
                       {'node_artifact': kata_options('runc')['node_artifact']}):
            with self.subTest(options=change), self.assertRaises(ValueError):
                load_benchmark_runtime(prepared(self.parent, **change), repo_root=ROOT)

    def test_ordinary_and_namespaced_staging_through_publication(self):
        for shared in (False, True):
            with self.subTest(shared=shared), TemporaryDirectory() as tmp:
                wire = Wire(Path(tmp), shared=shared)
                result = wire.publish()
                self.assertTrue(result['acceptance']['passed'])
                self.assertEqual(wire.created, ['warmup', 'measured'])
                self.assertEqual(wire.deleted, [str(UUID(int=1)), str(UUID(int=4))])
                self.assertEqual(wire.windows, [False, True])
                self.assertEqual(list(map(len, wire.native.task_batches)), [20]*10)
                self.assertEqual(len(wire.native.absences), 300)
                self.assertEqual(result['counts'], {'pods.ready': 100, 'samples.baseline': 11,
                                                    'samples.loaded': 11})
                self.assertEqual(result['metrics'], {'worker.mib_per_pod': -1})
                measured = decode_json((wire.root/'benchmark/memory.json').read_bytes())
                self.assertEqual(len(measured['pairs']), 100)
                sources = measured['background']
                self.assertNotEqual(sources['before_loaded'], sources['after_loaded'])

    def test_wrong_pause_binding_cannot_start(self):
        wire = Wire(self.parent, shared=True)
        wire.staged[1].identity.config_digest = 'sha256:'+'f'*64
        result = wire.publish(failure=True)
        self.assertEqual(result['outcome']['status'], 'invalid_input')
        self.assertEqual(result['workload_cleanup']['status'], 'not_started')
        self.assertEqual(wire.created, [])

    def test_worker_admission_precedes_warmup(self):
        for change in ('available', 'slots', 'cidr', 'pressure', 'guest', 'init', 'overhead'):
            with self.subTest(change=change), TemporaryDirectory() as tmp:
                wire = Wire(Path(tmp))
                node = wire.nodes[1]
                if change == 'available':
                    wire.available = 50000*1024-1
                elif change == 'slots':
                    node['status']['allocatable']['pods'] = '99'
                elif change == 'cidr':
                    node['spec']['podCIDR'] = '10.244.1.0/26'
                elif change == 'pressure':
                    node['status']['conditions'][1]['status'] = 'True'
                elif change == 'guest':
                    node['status']['nodeInfo']['systemUUID'] = str(UUID(int=200))
                elif change == 'init':
                    wire.flannel['spec']['initContainers'] = [
                        {'resources': {'requests': {'cpu': '3001m'}}}]
                else:
                    wire.flannel['spec']['overhead'] = {'memory': '15Gi'}
                result = wire.publish(failure=True)
                self.assertEqual(result['outcome']['status'], 'launch_failed')
                self.assertEqual(wire.created, [])

    def test_headroom_loss_after_baseline_prevents_the_measured_job(self):
        wire = Wire(self.parent)
        window = wire.window

        def reduced():
            wire.available = 20000000
            return window()

        wire.window = reduced
        result = wire.publish(failure=True)
        self.assertIn('headroom', result['outcome']['detail'])
        self.assertEqual(wire.windows, [False])
        self.assertEqual(wire.created, ['warmup'])
        self.assertEqual(result['workload_cleanup']['status'], 'succeeded')

    def test_pod_version_change_during_probe_withholds_metric(self):
        wire = Wire(self.parent)
        window = wire.window

        def changed():
            if wire.active:
                wire.group.pods[-1]['metadata']['resourceVersion'] = 'changed'
            return window()

        wire.window = changed
        result = wire.publish(failure=True)
        self.assertIn('resourceVersion', result['outcome']['detail'])
        self.assertNotIn('process-cleanup.json', result['artifacts'])
        self.assertEqual(len(wire.deleted), 2)
        self.assertEqual(result['metrics'], {})
        self.assertFalse(result['acceptance']['passed'])

    def test_residual_container_after_warmup_keeps_cleanup_unverified(self):
        wire = Wire(self.parent)
        wire.residual = {**wire.group.apps[0], 'state': 'CONTAINER_EXITED'}
        result = wire.publish(failure=True)
        self.assertIn('Residual workload', result['outcome']['detail'])
        self.assertEqual(wire.created, ['warmup'])
        self.assertEqual(wire.deleted, [str(UUID(int=1))])
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertIn('process-cleanup.json', result['artifacts'])

    def test_extra_warmup_task_still_gets_an_absence_check(self):
        wire = Wire(self.parent)
        wire.late_warmup = deepcopy(wire.cache.pod)
        extra = wire.late_warmup['status']['containerStatuses'][0]
        extra['containerID'] = 'containerd://'+'d'*64
        result = wire.publish(failure=True)
        self.assertIn('identity or cleanup', result['outcome']['detail'])
        self.assertEqual(wire.created, ['warmup'])
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertIn('process-cleanup.json', result['artifacts'])

    def test_failed_partial_binding_cannot_claim_full_cleanup(self):
        wire = Wire(self.parent)
        wire.native.tasks[710]['executable'] = '/tmp/other'
        result = wire.publish(failure=True)
        self.assertIn('executable', result['outcome']['detail'])
        self.assertEqual(len(wire.deleted), 2)
        self.assertEqual(len(wire.native.absences), 50)
        self.assertNotIn('process-cleanup.json', result['artifacts'])
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertFalse(result['acceptance']['passed'])
        self.assertEqual(result['metrics'], {})

    def test_late_task_failure_holds_cleanup_even_after_all_absences(self):
        wire = Wire(self.parent)
        wire.native.table = wire.native.table.replace(b' 799 RUNNING', b' 799 STOPPED')
        result = wire.publish(failure=True)
        self.assertIn('not running', result['outcome']['detail'])
        self.assertEqual(len(wire.native.absences), 300)
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertNotIn('process-cleanup.json', result['artifacts'])

    def test_lingering_shim_blocks_acceptance_after_a_successful_measurement(self):
        wire = Wire(self.parent)
        wire.native.live.add(999)
        result = wire.publish(failure=True)
        self.assertEqual(result['outcome']['status'], 'succeeded')
        self.assertIn('absence', result['workload_cleanup']['detail'])
        self.assertFalse(result['acceptance']['passed'])
        self.assertNotIn('process-cleanup.json', result['artifacts'])

    def test_matched_catalog_inputs_use_both_software_and_benchmark_preflights(self):
        cases = decode_json((PROJECT/'cases.json').read_bytes())['cases']
        cases = {row['id']: row for row in cases if row['pass'] == 'mem'}
        self.assertEqual(set(cases), set(CASES.values()))
        original = yaml.safe_load((PROJECT/(CASES['runc']+'.yaml')).read_bytes())
        for arm, name in CASES.items():
            with self.subTest(runtime=arm):
                expected = deepcopy(original)
                expected['use']['software'] = f'kata-study-{arm}-local'
                expected['benchmark']['id'] = name
                expected['benchmark']['config']['runtime'] = arm
                self.assertEqual(yaml.safe_load((PROJECT/(name+'.yaml')).read_bytes()), expected)
                locked = prepared(self.parent, arm=arm)
                experiment = locked.experiment
                config = experiment.software[0].config
                self.assertEqual((cases[name]['runtime'], cases[name]['runtime_filesystem'],
                                  cases[name]['workers'], cases[name]['pods_per_worker']),
                                 (arm, config['runtime_filesystem'], 1, 100))
                load_software_runtimes(experiment, locked.plan, repo_root=ROOT)
                load_benchmark_runtime(locked, repo_root=ROOT)
                other = 'kata-qemu' if arm == 'runc' else 'runc'
                mismatch = replace(experiment.benchmark, config={
                    **experiment.benchmark.config, 'runtime': other})
                changed = replace(experiment, benchmark=mismatch)
                with self.assertRaises(ValueError):
                    load_benchmark_runtime(replace(locked, experiment=changed), repo_root=ROOT)
                if arm == 'kata-fc':
                    with self.assertRaises(ValueError):
                        load_software_runtimes(changed, locked.plan, repo_root=ROOT)
                    unknown = replace(experiment.benchmark, descriptor=replace(
                        experiment.benchmark.descriptor, name='other'))
                    with self.assertRaisesRegex(ValueError, 'Firecracker'):
                        load_software_runtimes(replace(experiment, benchmark=unknown),
                                               locked.plan, repo_root=ROOT)
        with self.assertRaises(ValueError):
            load_benchmark_runtime(prepared(self.parent, arm='kata-qemu',
                                            runtime_filesystem='devmapper'), repo_root=ROOT)

    def test_wrong_jaeger_stage_rejected_before_launch(self):
        wire = Wire(self.parent, shared=True, arm='kata-qemu')
        wire.staged[-1].identity.config_digest = 'sha256:'+'f'*64
        result = wire.publish(failure=True)
        self.assertEqual(result['outcome']['status'], 'invalid_input')
        self.assertEqual(result['workload_cleanup']['status'], 'not_started')
        self.assertEqual(wire.created, [])

    def test_kata_admission_and_failed_final_binding(self):
        for fault in ('overhead', 'collector', 'vmm'):
            with self.subTest(fault=fault), TemporaryDirectory() as tmp:
                wire = Wire(Path(tmp), arm='kata-fc')
                if fault == 'overhead':
                    wire.runtime_class['overhead'] = {'podFixed': {'cpu': '1'}}
                elif fault == 'collector':
                    wire.collector['Config']['Labels']['io.continuum.owner'] = 'another'
                else:
                    wire.native.rows[f'{99:064x}'][5]['vmm']['pid'] = 2500
                result = wire.publish(failure=True)
                self.assertFalse(result['acceptance']['passed'])
                if fault == 'vmm':
                    self.assertEqual(len(wire.deleted), 2)
                    self.assertEqual(len(wire.native.absences), 200)
                    self.assertEqual(result['workload_cleanup']['status'], 'failed')
                    self.assertNotIn('process-cleanup.json', result['artifacts'])
                else:
                    self.assertFalse(wire.created)
                    self.assertEqual(result['workload_cleanup']['status'], 'not_started')
