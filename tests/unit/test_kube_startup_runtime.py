"""Run the startup case through CLI admission, the normal runtime and result publication."""

# pylint: disable=missing-function-docstring
from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

import continuum
from input.configuration.runtime_receipt import decode_json
from modules import pilot_execution
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty.descriptor import IMAGE_PIN as RUNC_IMAGE
from modules.benchmarks.empty_kata import cgroups
from modules.benchmarks.empty_kata.descriptor import IMAGE_PIN as KATA_IMAGE
from modules.benchmarks.kube_startup import workload
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit.test_empty_kata_cgroups import scope_reply
from tests.unit.test_kube_startup_timing import StartupGroup
from tests.unit.test_kube_startup_workload import KATA_COMMAND, burstable
from tests.unit.test_mem_usage_runtime import PROJECT, ROOT, Wire, prepared

CASE = 'r07-start-strong-runc-w1'
CASES = {'runc': CASE, 'kata-qemu': 'r07-start-strong-kata-qemu-overlayfs-w1',
         'kata-fc': 'r07-start-strong-kata-fc-devmapper-w1'}
QEMU_DEVMAPPER = 'r07-start-strong-kata-qemu-devmapper-w1'
DEVMAPPER = {'profile': 'kata-study-kata-qemu-devmapper-local', 'runtime_filesystem': 'devmapper'}
SCOPE_COMMAND = cgroups.command()
KATA_LOG = (b'2026-01-01T10:00:00Z stdout F Start the application\n'
            b'2026-01-01T10:00:10Z stdout F End the application\n'
            b'2026-01-01T10:00:10.0001Z stdout F (alpine:3.18.4)\n')


class StartupWire(Wire):
    """Report one missing Pod, a full Running list and then delayed readiness."""

    run_class = workload.StartupRun
    group_class = StartupGroup

    def __init__(self, parent, *, shared=False, arm='runc', qemu_devmapper=False, small=False,
                 workers=1):
        if qemu_devmapper:
            arm = 'kata-qemu'
        self.case = QEMU_DEVMAPPER if qemu_devmapper else CASES[arm]
        if small or workers > 1:
            generate = runpy.run_path(PROJECT/'startup.py')['generate']
            case = self.case.replace('strong', 'weak') if small else self.case
            self.case = generate(case.replace('-w1', f'-w{workers}'), parent)
        options = DEVMAPPER if qemu_devmapper else {}
        super().__init__(parent, shared=shared, arm=arm, **options)
        if self.run.size.pods != 100:
            size = self.run.size
            self.total_kib = {25: 16373056, 50: 32862520}[size.pods]
            self.available = self.total_kib-2000000
            for node in self.nodes:
                node['status']['capacity'].update(cpu=str(size.cores), memory=f'{self.total_kib}Ki')
                node['status']['allocatable'].update(cpu=str(size.cores),
                                                      memory=f'{size.memory_gib-1}Gi')
        self.log = None
        if arm != 'runc':
            self.log = KATA_LOG
            self.cache.exit['finishedAt'] = '2026-01-01T10:00:10Z'
        self.lists = 0
        self.idle_reads = []
        if workers == 1:
            self.bind_tasks()

    def bind_tasks(self):
        self.scopes = []
        for pod in (self.cache.pod, self.cache.ended):
            pod['status']['qosClass'] = 'Burstable'
        self.warm = type(self.native)(self.run, [self.cache.pod], self.run.pause)
        for worker in (self.warm, self.native):
            for row in worker.rows.values():
                burstable(*row[:2], warmup=worker is self.warm, kata=self.run.runtime != 'runc',
                          pods=self.run.size.pods)

    def _cri(self, operation):
        reply = super()._cri(operation)
        if operation == 'inspecti' and self.run.runtime != 'runc':
            reply['info']['imageSpec']['config']['Cmd'] = KATA_COMMAND.copy()
        return reply

    def _worker(self, args, data, timeout):
        if args == SCOPE_COMMAND:
            requested = decode_json(data)
            self.scopes.append(requested)
            boot = self.run.boot
            return {'boot_id': boot, 'boot_after': boot,
                    'scopes': [scope_reply(item) for item in requested]}
        if self.active == self.cache.job and data and 'cids' in decode_json(data):
            return self.warm.command(self.run.worker, args, payload=data, timeout=timeout)
        reply = super()._worker(args, data, timeout)
        if (self.log is not None and args[-1] == trace.NATIVE
                and decode_json(data).get('action') == 'log'):
            reply.update(bytes=len(self.log), data=b64encode(self.log).decode(),
                         sha256=sha(self.log))
        return reply

    def _get_job(self, name):
        job = super()._get_job(name)
        if self.active == self.group.job:
            count = job['spec']['parallelism']
            ready = count-1 if self.lists < 3 else count
            return {**job, 'status': {'active': count, 'ready': ready}}
        if not job and self.deleted:
            self.idle_reads.append(name)
        return job

    def _read_api(self, args):
        value = super()._read_api(args)
        if (self.active == self.group.job and args[:2] == ('get', '--raw')
                and args[2].startswith('/api/v1/namespaces/default/pods?')):
            self.lists += 1
            value['metadata']['resourceVersion'] = str(900+self.lists)
            if self.lists == 1:
                value['items'] = self.group.pods[:-1]
            elif self.lists in (2, 3):
                pending = deepcopy(self.group.pods[-1])
                pending['metadata']['resourceVersion'] = 'earlier'
                pending['status']['conditions'][0]['status'] = 'False'
                pending['status']['containerStatuses'][0]['ready'] = False
                value['items'] = [*self.group.pods[:-1], pending]
        return value

    def capture(self, argv, payload, timeout, **kwargs):
        self.now += 0.125
        return super().capture(argv, payload, timeout, **kwargs)

    def publish(self, *, failure=False):
        clock = SimpleNamespace(monotonic_ns=lambda: int(self.now*10**9))
        with patch.object(workload, 'time', clock):
            return super().publish(failure=failure)

    def document(self, name):
        return decode_json((self.root/'benchmark'/name).read_bytes())


class StartupRuntimeTests(unittest.TestCase):
    """Only validated Burstable cases can export a verified startup observation."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        self.parent = Path(self.enterContext(TemporaryDirectory()))

    def test_exact_published_case_and_instrumented_software(self):
        locked = prepared(self.parent, case=CASE)
        case, = (c for c in decode_json((PROJECT/'cases.json').read_bytes())['cases']
                 if c['id'] == CASE)
        experiment = locked.experiment
        load_software_runtimes(experiment, locked.plan, repo_root=ROOT)
        runtime = load_benchmark_runtime(locked, repo_root=ROOT)
        self.assertEqual(runtime.procedure_id, 'kube_startup')
        selection = experiment.benchmark
        self.assertEqual(selection.id, case['id'])
        options = selection.config
        self.assertEqual((options['runtime'], options['pods'], options['sleep_time']),
                         (case['runtime'], case['pods_per_worker'],
                          case['archived_configuration']['sleep_time']))
        for change in ({'runtime': 'kata-qemu'}, {'pods': 25}, {'sleep_time': 180.0},
                       {'limits': {}}, {'image_pins': {'worker': {
                        **options['image_pins']['worker'], 'config_digest': 'sha256:'+'1'*64}}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                selection.descriptor.resolve_options({**options, **change}, 'fixture', 'config')

    def test_twenty_five_pods_require_the_small_vms_and_short_sleep(self):
        for arm, case in CASES.items():
            lock = prepared(self.parent, case=case, arm=arm)
            exp = lock.experiment
            selection = exp.benchmark
            options = dict(selection.config, pods=25, sleep_time=60)
            resolve = selection.descriptor.resolve_options
            with self.subTest(runtime=arm):
                self.assertEqual(resolve(options, 'fixture', 'config'), options)
                other = replace(exp, benchmark=replace(selection, config=options))
                with self.assertRaises(ValueError):
                    load_benchmark_runtime(replace(lock, experiment=other), repo_root=ROOT)
            for change in ({'pods': 25.0}, {'pods': 24}, {'pods': 51}, {'pods': True},
                           {'pods': []}, {'sleep_time': 60.0}, {'sleep_time': True},
                           {'sleep_time': 180}, {'runtime_filesystem': 'devmapper'}):
                with self.subTest(arm=arm, change=change), self.assertRaises(ValueError):
                    resolve({**options, **change}, 'fixture', 'config')

    def test_total_and_sleep_must_match_the_actual_worker_count(self):
        locked = prepared(self.parent, case=CASE)
        exp = locked.experiment
        selection = exp.benchmark
        resolve = selection.descriptor.resolve_options
        for pods, seconds in ((50, 60), (100, 60), (100, 120)):
            options = dict(selection.config, pods=pods, sleep_time=seconds)
            self.assertEqual(resolve(options, 'fixture', 'config'), options)
            other = replace(exp, benchmark=replace(selection, config=options))
            with self.assertRaises(ValueError):
                load_benchmark_runtime(replace(locked, experiment=other), repo_root=ROOT)
        for pods, seconds in ((50, 120), (50.0, 60), (100, 120.0), (100, []), ({}, 60)):
            options = dict(selection.config, pods=pods, sleep_time=seconds)
            with self.subTest(pods=pods, seconds=seconds), self.assertRaises(ValueError):
                resolve(options, 'fixture', 'config')

    def test_kata_case_binds_the_software_runtime_and_recovered_pin(self):
        catalog = decode_json((PROJECT/'cases.json').read_bytes())['cases']
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm):
                lock = prepared(self.parent, case=CASES[arm], arm=arm)
                experiment = lock.experiment
                selection = experiment.benchmark
                row, = (r for r in catalog if r['id'] == selection.id)
                software, = experiment.software
                archived = row['archived_configuration']
                self.assertEqual((row['runtime'], row['runtime_filesystem'], row['workers'],
                                  row['pods_per_worker'], archived['sleep_time']),
                                 (arm, software.config['runtime_filesystem'], 1, 100, 180))
                self.assertEqual(selection.config['image_pins']['worker'], KATA_IMAGE)
                load_software_runtimes(experiment, lock.plan, repo_root=ROOT)
                load_benchmark_runtime(lock, repo_root=ROOT)
                for change in ({'image_pins': {'worker': RUNC_IMAGE}}, {'sleep_time': 10},
                               {'runtime': 'runc'}, {'warmup_seconds': 30}, {'runtime': 'other'}):
                    with self.assertRaises(ValueError):
                        selection.descriptor.resolve_options(
                            {**selection.config, **change}, 'fixture', 'config')
                other = 'kata-fc' if arm == 'kata-qemu' else 'kata-qemu'
                changed = replace(selection, config={**selection.config, 'runtime': other})
                mismatch = replace(experiment, benchmark=changed)
                with self.assertRaises(ValueError):
                    load_benchmark_runtime(replace(lock, experiment=mismatch), repo_root=ROOT)
                if arm == 'kata-fc':
                    with self.assertRaises(ValueError):
                        load_software_runtimes(mismatch, lock.plan, repo_root=ROOT)

    def test_kata_keeps_the_same_timing_boundary_and_retires_200_generations(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), arm=arm)
                result = wire.publish()
                self.assertTrue(result['acceptance']['passed'])
                self.assertEqual(result['counts'], {'pods.running': 100, 'pods.ready': 100,
                                                    'startup.polls': 2})
                self.assertEqual(result['metrics'], {'startup.observed_ns': 875000000,
                                                     'startup.poll_width_ns': 750000000})
                self.assertEqual(list(map(len, wire.warm.batches)), [1])
                self.assertEqual(list(map(len, wire.native.batches)), [8]*12+[4])
                self.assertEqual(len(wire.native.absences), 200)
                self.assertEqual(wire.document('process-cleanup.json')['generations'], 200)
                self.assertEqual(wire.deleted, [str(UUID(int=1)), str(UUID(int=4))])

    def test_cache_log_cannot_substitute_the_alpine_line_for_the_end_time(self):
        for log in (KATA_LOG.replace(b'10Z stdout F End', b'08Z stdout F End'),
                    KATA_LOG.replace(b'10.0001Z', b'09.9999Z'),
                    KATA_LOG.replace(b'10.0001Z', b'12.0001Z'),
                    KATA_LOG.rsplit(b'2026-', 1)[0], KATA_LOG.replace(b'3.18.4', b'3.18.5')):
            with self.subTest(log=log), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), arm='kata-qemu')
                wire.log = log
                result = wire.publish(failure=True)
                self.assertIn('Warmup log', result['outcome']['detail'])
                self.assertEqual(wire.created, ['warmup'])
                self.assertEqual(wire.deleted, [str(UUID(int=1))])
                self.assertEqual(result['metrics'], {})

    def test_runc_cache_rejects_a_third_marker_even_at_the_right_time(self):
        wire = StartupWire(self.parent)
        wire.log = KATA_LOG.replace(b'00:10', b'00:30')
        result = wire.publish(failure=True)
        self.assertIn('Warmup log', result['outcome']['detail'])
        self.assertEqual(wire.created, ['warmup'])

    def test_kata_cache_needs_both_active_snapshots_and_the_original_route(self):
        for fault in ('configuration', 'options', 'snapshot', 'pid', 'duration'):
            with self.subTest(fault=fault), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), arm='kata-qemu')
                pair, = wire.warm.rows.values()
                if fault == 'configuration':
                    wire.warm.configuration += b'\n'
                elif fault == 'options':
                    pair[2]['Runtime']['Options'] = {}
                elif fault == 'snapshot':
                    pair[-1]['Kind'] = 'Committed'
                elif fault == 'pid':
                    pair[1]['info']['pid'] += 1
                else:
                    wire.cache.exit['finishedAt'] = '2026-01-01T10:00:09Z'
                result = wire.publish(failure=True)
                self.assertEqual(wire.created, ['warmup'])
                self.assertEqual(wire.deleted, [str(UUID(int=1))])
                self.assertFalse(result['acceptance']['passed'])
                self.assertEqual(result['workload_cleanup']['status'], 'succeeded')

    def test_kata_measured_command_change_retains_partial_cleanup_checks(self):
        wire = StartupWire(self.parent, arm='kata-fc')
        record = wire.native.rows[f'{10:064x}'][0]
        record['info']['runtimeSpec']['process']['args'] = ['sleep', '180']
        result = wire.publish(failure=True)
        self.assertIn('sleep command', result['outcome']['detail'])
        self.assertEqual(result['metrics'], {})
        self.assertEqual(len(wire.native.absences), 16)
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertEqual(len(wire.deleted), 2)

    def test_cli_rejects_disabled_caching_before_any_invocation(self):
        prepared(self.parent, case=CASE, cache_worker=False)
        with (patch.dict(os.environ, {'HOME': str(self.parent)}),
              patch.object(pilot_execution, 'prepare_invocation') as invoke,
              self.assertLogs(level='ERROR') as logs):
            status = continuum.cli([str(PROJECT/(CASE+'.yaml')), '--output-dir',
                                    str(self.parent/'out')])
        self.assertEqual(status, 1)
        self.assertIn('pinned stock', logs.output[-1])
        invoke.assert_not_called()

    def test_native_verification_and_delayed_ready_are_outside_startup(self):
        for shared in (False, True):
            with self.subTest(shared=shared), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), shared=shared)
                result = wire.publish()
                self.assertTrue(result['acceptance']['passed'])
                self.assertEqual(wire.created, ['warmup', 'measured'])
                self.assertEqual(wire.deleted, [str(UUID(int=1)), str(UUID(int=4))])
                self.assertEqual(wire.windows, [])
                self.assertEqual(wire.lists, 6)
                self.assertEqual(list(map(len, wire.native.task_batches)), [20]*10)
                self.assertEqual(len(wire.native.absences), 300)
                self.assertEqual(wire.document('process-cleanup.json')['generations'], 300)
                self.assertIn('owner-clock.json', result['expected_artifact_roles'])
                clock = wire.document('owner-clock.json')
                self.assertEqual(len(clock['intervals']), 3)
                startup = wire.document('startup.json')
                self.assertEqual([p['running'] for p in startup['polls']], [99, 100])
                self.assertEqual(len(startup['pairs']), 100)
                self.assertEqual(startup['pods'].keys(), startup['pairs'].keys())
                self.assertEqual(result['counts'], {'pods.running': 100, 'pods.ready': 100,
                                                    'startup.polls': 2})
                self.assertEqual(result['metrics'], {'startup.observed_ns': 875000000,
                                                     'startup.poll_width_ns': 750000000})
                commands = (wire.root/'benchmark/commands.jsonl').read_bytes().splitlines()
                reads = [index for index, row in enumerate(commands, 1)
                         if decode_json(row)['argv'][-1] == trace.PROCESSES]
                self.assertEqual(len(reads), 10)
                self.assertGreater(reads[0], clock['intervals'][-1]['last_command'])

    def test_idle_check_uses_startup_cache_name_after_failed_admission(self):
        class Reduced(StartupWire):
            """Lose headroom before the measured Job."""

            def _system(self, args):
                if self.deleted:
                    self.available = 1
                return super()._system(args)

        wire = Reduced(self.parent)
        result = wire.publish(failure=True)
        self.assertIn('headroom', result['outcome']['detail'])
        self.assertEqual(result['workload_cleanup']['status'], 'succeeded')
        self.assertEqual(wire.created, ['warmup'])
        self.assertEqual(wire.idle_reads[-2:], [wire.run.name, wire.group.job['metadata']['name']])

    def test_disappearing_or_changed_start_at_intermediate_ready_poll_is_fatal(self):
        class Drift(StartupWire):
            """Change only the intermediate list while the Job status lags."""

            change = None

            def _read_api(self, args):
                reply = super()._read_api(args)
                if (self.lists == 3 and self.active == self.group.job
                        and reply.get('kind') == 'PodList'):
                    pod = reply['items'][-1]
                    status = pod['status']
                    if self.change == 'revision':
                        pod['metadata']['annotations'] = {'new': 'change'}
                    elif self.change == 'list':
                        reply['metadata']['resourceVersion'] = '901'
                    else:
                        pod['metadata']['resourceVersion'] = 'new'
                        if self.change == 'phase':
                            status['phase'] = 'Pending'
                            del status['containerStatuses']
                        if self.change == 'time':
                            app = status['containerStatuses'][0]
                            app['state']['running']['startedAt'] = '2026-01-01T10:00:01Z'
                        if self.change == 'qos':
                            status['qosClass'] = 'BestEffort'
                return reply

        for change in ('phase', 'time', 'revision', 'list', 'qos'):
            with self.subTest(change=change), TemporaryDirectory() as tmp:
                wire = Drift(Path(tmp))
                wire.change = change
                result = wire.publish(failure=True)
                self.assertEqual(result['outcome']['status'], 'execution_failed')
                self.assertIn('owner-clock.json', result['artifacts'])
                self.assertNotIn('startup.json', result['artifacts'])
                self.assertEqual(wire.lists, 3)
                self.assertEqual(len(wire.deleted), 2)
                self.assertEqual(result['metrics'], {})

    def test_measured_binding_rejects_different_effective_shares_and_waits_for_absence(self):
        wire = StartupWire(self.parent)
        record = wire.native.rows[f'{10:064x}'][0]
        record['info']['runtimeSpec']['linux']['resources']['cpu']['shares'] = 2
        result = wire.publish(failure=True)
        self.assertEqual(result['outcome']['status'], 'execution_failed')
        self.assertIn('owner-clock.json', result['artifacts'])
        self.assertEqual(len(wire.native.absences), 30)
        self.assertEqual(len(wire.deleted), 2)
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertEqual(result['metrics'], {})

    def test_cleanup_failure_retains_the_measurement_without_acceptance(self):
        wire = StartupWire(self.parent)
        wire.native.live.add(999)
        result = wire.publish(failure=True)
        self.assertEqual(result['outcome']['status'], 'succeeded')
        self.assertEqual(result['workload_cleanup']['status'], 'failed')
        self.assertIn('absence', result['workload_cleanup']['detail'])
        self.assertIn('startup.json', result['artifacts'])
        self.assertFalse(result['acceptance']['passed'])

    def test_last_exited_container_must_still_belong_to_its_original_sandbox(self):
        class LastContainer(StartupWire):
            """Keep an exited container visible for one poll after every sandbox disappears."""

            remaining = None

            def _cri(self, operation):
                if len(self.deleted) == 2 and self.remaining and operation == 'ps':
                    row, self.remaining = self.remaining, None
                    return {'containers': [row]}
                return super()._cri(operation)

        for swap in (False, True):
            with self.subTest(swap=swap), TemporaryDirectory() as tmp:
                wire = LastContainer(Path(tmp))
                wire.remaining = {**wire.group.apps[0], 'state': 'CONTAINER_EXITED'}
                if swap:
                    wire.remaining['podSandboxId'] = wire.group.sandboxes[1]['id']
                result = wire.publish(failure=swap)
                self.assertIsNone(wire.remaining)
                self.assertEqual(result['outcome']['status'], 'succeeded')
                self.assertEqual(result['acceptance']['passed'], not swap)
                self.assertEqual(result['workload_cleanup']['status'],
                                 'failed' if swap else 'succeeded')
                self.assertEqual(len(wire.native.absences), 300)
                self.assertEqual(wire.deleted, [str(UUID(int=1)), str(UUID(int=4))])

    def test_unconfirmed_measured_create_never_deletes_by_name(self):
        class Unconfirmed(StartupWire):
            """Lose the reply to the measured create."""

            def _api(self, args, data):
                reply = super()._api(args, data)
                if args[0] == 'create' and self.active == self.group.job:
                    return b''
                return reply

        wire = Unconfirmed(self.parent)
        result = wire.publish(failure=True)
        self.assertEqual(wire.created, ['warmup', 'measured'])
        self.assertEqual(wire.deleted, [str(UUID(int=1))])
        self.assertIn('unconfirmed', result['workload_cleanup']['detail'])
        self.assertIn('owner-clock.json', result['artifacts'])
        self.assertEqual(result['metrics'], {})

    def test_late_final_read_does_not_skip_cleanup_or_export_metrics(self):
        class Late(StartupWire):
            """Delay the last native inventory."""

            def _cri(self, operation):
                if self.lists == 6 and self.active and operation == 'ps':
                    self.now += 181
                return super()._cri(operation)

        wire = Late(self.parent)
        result = wire.publish(failure=True)
        self.assertIn('late', result['outcome']['detail'])
        self.assertEqual(result['metrics'], {})
        self.assertEqual(result['workload_cleanup']['status'], 'succeeded')
        self.assertEqual(len(wire.native.absences), 300)
        self.assertEqual(len(wire.deleted), 2)

    def test_controller_readiness_is_bounded_after_all_pods_start(self):
        class Waiting(StartupWire):
            """Keep the Job status one Pod behind."""

            def _get_job(self, name):
                reply = super()._get_job(name)
                if self.active == self.group.job:
                    reply['status']['ready'] = 99
                return reply

        wire = Waiting(self.parent)
        result = wire.publish(failure=True)
        self.assertIn('Ready', result['outcome']['detail'])
        self.assertEqual(len(wire.document('owner-clock.json')['intervals']), 3)
        self.assertEqual(wire.lists, 8)
        self.assertEqual(wire.native.batches, [])
        self.assertEqual(len(wire.deleted), 2)
        self.assertEqual(result['metrics'], {})


class SmallStartupTests(unittest.TestCase):
    """Check the 25-Pod resource boundary and both native read sizes."""

    def test_exact_capacity_and_final_partial_batch(self):
        for arm in CASES:
            with self.subTest(arm=arm), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), arm=arm, small=True)
                worker = wire.nodes[1]
                worker['status']['allocatable'].update(cpu='2000m', memory='12500Mi')
                worker['spec']['podCIDR'] = '10.244.1.0/27'
                wire.available = 12500*1024
                result = wire.publish()
                self.assertTrue(result['acceptance']['passed'])
                self.assertEqual(result['counts'], {'pods.running': 25, 'pods.ready': 25,
                                                    'startup.polls': 2})
                for name in ('initial-capacity.json', 'worker-capacity.json'):
                    record = wire.document(name)
                    self.assertEqual(record['free_addresses'], 29)
                    self.assertEqual(record['demand_with_allowance'],
                                     {'cpu': '2', 'memory': '13107200000'})
                jobs = wire.document('protocol.json')
                cache = '30' if arm == 'runc' else '10'
                for role, count, cpu, seconds in (('warmup', 1, '2', cache),
                                                  ('measured', 25, '50m', '60')):
                    job = jobs[role]['spec']
                    self.assertEqual((job['parallelism'], job['completions']), (count, count))
                    app, = job['template']['spec']['containers']
                    self.assertEqual(app['env'], [{'name': 'SLEEP_TIME', 'value': seconds}])
                    self.assertEqual(app['resources'],
                                     {'requests': {'cpu': cpu, 'memory': '500Mi'}})
                self.assertEqual([p['running'] for p in wire.document('startup.json')['polls']],
                                 [24, 25])
                self.assertEqual(list(map(len, wire.native.batches)),
                                 [10, 10, 5] if arm == 'runc' else [8, 8, 8, 1])
                if arm == 'runc':
                    self.assertEqual(list(map(len, wire.native.task_batches)), [20, 20, 10])
                expected = 75 if arm == 'runc' else 50
                self.assertEqual(len(wire.native.absences), expected)
                self.assertEqual(wire.document('process-cleanup.json')['generations'], expected)

    def test_small_capacity_is_checked_before_the_cache(self):
        for change in ('controller', 'worker', 'cpu', 'cidr', 'memory', 'available'):
            with self.subTest(change=change), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), small=True)
                controller, worker = wire.nodes
                if change == 'controller':
                    controller['status']['capacity']['cpu'] = '8'
                elif change == 'worker':
                    worker['status']['capacity']['memory'] = '64Gi'
                elif change == 'cpu':
                    worker['status']['allocatable']['cpu'] = '1999m'
                elif change == 'cidr':
                    worker['spec']['podCIDR'] = '10.244.1.0/28'
                elif change == 'memory':
                    worker['status']['allocatable']['memory'] = '12499Mi'
                else:
                    wire.available = 12500*1024-1
                result = wire.publish(failure=True)
                self.assertEqual(wire.created, [])
                self.assertEqual(result['outcome']['status'], 'launch_failed')

    def test_strong_cache_or_last_measured_binding_fails_the_small_run(self):
        for warmup in (True, False):
            with self.subTest(warmup=warmup), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), small=True)
                worker = wire.warm if warmup else wire.native
                row = next(reversed(worker.rows.values()))
                burstable(*row[:2], warmup=warmup)
                result = wire.publish(failure=True)
                self.assertFalse(result['acceptance']['passed'])
                self.assertEqual(result['metrics'], {})
                self.assertEqual(wire.created, ['warmup'] if warmup else ['warmup', 'measured'])
                self.assertEqual(len(wire.deleted), len(wire.created))


class QemuDevmapperStartupTests(unittest.TestCase):
    """Bind the selected storage, measured QEMU tasks and both Job removals."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        self.parent = Path(self.enterContext(TemporaryDirectory()))

    def test_qemu_devmapper_requires_matching_explicit_storage(self):
        lock = prepared(self.parent, case=QEMU_DEVMAPPER, arm='kata-qemu', **DEVMAPPER)
        exp = lock.experiment
        selection = exp.benchmark
        self.assertEqual(selection.id, QEMU_DEVMAPPER)
        options = dict(selection.config)
        self.assertEqual(options, {'runtime': 'kata-qemu', 'runtime_filesystem': 'devmapper',
                                   'pods': 100, 'sleep_time': 180,
                                   'image_pins': {'worker': KATA_IMAGE}})
        load_software_runtimes(exp, lock.plan, repo_root=ROOT)
        load_benchmark_runtime(lock, repo_root=ROOT)
        with self.assertRaises(ValueError):
            selection.descriptor.resolve_options(dict(options, sleep_time=60), 'fixture', 'config')
        for value in (None, '', True, 'overlayfs', 'other', []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                selection.descriptor.resolve_options(
                    dict(options, runtime_filesystem=value), 'fixture', 'config')
        for other in ('runc', 'kata-fc'):
            with self.subTest(runtime=other), self.assertRaises(ValueError):
                selection.descriptor.resolve_options(dict(options, runtime=other),
                                                     'fixture', 'config')
        del options['runtime_filesystem']
        changed = replace(exp, benchmark=replace(selection, config=options))
        with self.assertRaises(ValueError):
            load_benchmark_runtime(replace(lock, experiment=changed), repo_root=ROOT)
        mismatched = prepared(self.parent, case=QEMU_DEVMAPPER, arm='kata-qemu',
                              profile=DEVMAPPER['profile'])
        with self.assertRaises(ValueError):
            load_benchmark_runtime(mismatched, repo_root=ROOT)

    def test_qemu_uses_the_pool_for_both_jobs_and_checks_all_measured_scopes(self):
        wire = StartupWire(self.parent, qemu_devmapper=True)
        result = wire.publish()
        self.assertTrue(result['acceptance']['passed'])
        self.assertEqual(result['resolved_inputs'], wire.document('protocol.json')['options'])
        self.assertEqual(result['resolved_inputs']['runtime_filesystem'], 'devmapper')
        self.assertEqual((wire.warm.devices, wire.native.devices), (1, 100))
        self.assertEqual(list(map(len, wire.scopes)), [8]*12+[4])
        self.assertEqual({(item['pod_uid'], item['sandbox_id'])
                          for batch in wire.scopes for item in batch},
                         {(uid, sid) for uid, (_, sid) in wire.native.pairs.items()})
        self.assertEqual(len(wire.native.absences), 200)

    def test_final_scope_rejection_still_checks_all_known_generations(self):
        class ChangedScope(StartupWire):
            """Move one thread on the last read."""

            def _worker(self, args, data, timeout):
                result = super()._worker(args, data, timeout)
                if args == SCOPE_COMMAND and len(self.scopes) == 13:
                    result['scopes'][-1]['before'][-1]['cgroup'] = '0::/other\n'
                return result

        wire = ChangedScope(self.parent, qemu_devmapper=True)
        result = wire.publish(failure=True)
        self.assertIn('thread', result['outcome']['detail'])
        self.assertFalse(result['acceptance']['passed'])
        self.assertFalse(result['metrics'])
        self.assertEqual(len(wire.native.absences), 200)
        self.assertEqual(wire.deleted, [str(UUID(int=1)), str(UUID(int=4))])
        self.assertNotIn('process-cleanup.json', result['artifacts'])

    def test_reused_thin_mapping_in_later_measured_batch_blocks_acceptance(self):
        wire = StartupWire(self.parent, qemu_devmapper=True)
        original = wire.native.command

        def changed(*args, **kwargs):
            reply = original(*args, **kwargs)
            if len(wire.native.batches) == 1:
                wire.native.devices = 0
            return reply

        wire.native.command = changed
        result = wire.publish(failure=True)
        self.assertIn('device reused', result['outcome']['detail'])
        self.assertEqual(len(wire.native.absences), 32)

    def test_qemu_devmapper_requires_the_sandbox_policy_before_submission(self):
        for setting in (b'', b'sandbox_cgroup_only=false', b'sandbox_cgroup_only="true"'):
            with self.subTest(setting=setting), TemporaryDirectory() as tmp:
                wire = StartupWire(Path(tmp), qemu_devmapper=True)
                wire.native.configuration = wire.native.configuration.split(
                    b'sandbox_cgroup_only')[0]+setting
                result = wire.publish(failure=True)
                self.assertIn('sandbox cgroup', result['outcome']['detail'])
                self.assertFalse(wire.created)
