"""Focused native-clock receipt and provisional R12 enclosure regressions."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.benchmarks import result_bundle
from modules.benchmarks.wasm_memory import memory_clock as mc
from modules.benchmarks import analysis
from tests.unit.empty_clock_fixtures import observation

RUN = 'a'*32
NODE = {'node_uid': 'worker-uid', 'boot_id': 'worker-boot'}
SECOND = 10**9


def sealed_memory_bundle(root, phase, fault, contract=None, *, arm='runc-python'):  # pylint: disable=too-many-locals
    """Produce one portable memory result with a partially enclosed source history."""
    (root/'benchmark').mkdir(mode=0o700)
    paths = {}

    def save(role, value):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        path = 'benchmark/'+role
        (root/path).write_bytes(raw)
        paths[role] = path
        return {'bytes': len(raw), 'sha256': analysis.sha(raw), 'path': path}

    epoch = analysis.timestamp('2026-11-26T00:00:00Z')
    observer = observation('node-2', NODE['node_uid'], NODE['boot_id'])
    observer['run_id'] = RUN
    long_phase = contract in ((80, 16), (110, 16), (150, 12)) and fault != 'short'
    for i, row in enumerate(observer['samples']):
        elapsed = 175*SECOND if long_phase and i == 9 else i*10*SECOND
        row.update(before_ns=elapsed+100, after_ns=elapsed+200)
        record = json.loads(row['response'])
        row['response'] = json.dumps({**record, 'wall_ns': epoch+elapsed})+'\n'
    observer['final']['wall_ns'] = epoch+(178 if long_phase else 100)*SECOND
    observer['final_raw'] = json.dumps(observer['final'])+'\n'
    if fault == 'boot':
        observer['owner_boot_id_after'] = 'other-boot'
    pin = save(phase+'-clock-node-2.json', observer)
    pods = {'pod-'+str(i): 'pod-uid-'+str(i) for i in range(10)} if phase == 'loaded' else {}
    identity = {'node_uid': NODE['node_uid']} if fault == 'missing-boot' else NODE
    runtime = {'nodes': {'1': {}, '2': identity}, 'job_uid': 'owned-job',
               'pods': {uid: {'container_id': str(index)}
                        for index, uid in enumerate(pods.values())}}
    save('runtime-proof.json', runtime)
    if pods:
        if fault != 'budget_missing_window':
            save('memory-window.json', {'pod_uids': pods, 'job_uid': runtime['job_uid']})
        owner = {'kind': 'Job', 'controller': True, 'uid': runtime['job_uid'], 'name': 'run-job'}
        running = [{'metadata': {'name': name, 'namespace': 'default', 'uid': uid,
                                'ownerReferences': [owner]},
                    'status': {'phase': 'Running', 'containerStatuses': [{
                        'name': 'empty', 'restartCount': 0, 'state': {'running': {}},
                        'containerID': 'containerd://'+runtime['pods'][uid]['container_id']}]},
                    'spec': {'nodeName': 'worker'}}
                   for name, uid in pods.items()]
        if fault == 'running':
            running[0]['metadata']['uid'] = 'another-uid'
        if fault == 'mixed':
            running[0]['status']['containerStatuses'][0]['state']['terminated'] = {}
        if fault == 'deleted':
            running[0]['metadata']['deletionTimestamp'] = 'now'
        if fault == 'restart':
            running[0]['status']['containerStatuses'][0]['restartCount'] = False
        if fault == 'changed':
            running[0]['status']['containerStatuses'][0]['containerID'] = 'containerd://another'
        if fault == 'native':
            save('runtime-proof.json', {**runtime, 'pods': {}})
        save('running.json', running)
    commands, observations = [], []
    job = 'command-0001' if pods else 'command-0050'
    save(job+'.stdout', {'metadata': {'uid': runtime['job_uid'], 'name': 'run-job',
                                      'namespace': 'default'}})
    controller = True if fault == 'boolean-controller' else 1
    commands.append({'receipt': job, 'vm_id': controller, 'returncode': 0,
                     'argv': mc.KUBE+['create', '-f', '-', '-o', 'json']})
    tick = 2
    sequence = ((28, 42), (45, 52), (50, 62)) if fault == 'joint' else (
        (28, 32), (39, 42), (50, 62))
    quarantine = fault is not None and fault.startswith('quarantine_')
    if quarantine:
        sequence = ((35, 42), (37, 45), (46, 54), (55, 62))
    for index, (second, owner) in enumerate(sequence, 1):
        stamp = f'2026-11-26T00:00:{second:02d}Z'
        node = {'metadata': {'name': 'worker', 'uid': NODE['node_uid']},
                'timestamp': stamp, 'window': '5s'}
        pod_rows = {name: {'metadata': {'name': name, 'namespace': 'default'},
                           'timestamp': stamp, 'window': '5s'} for name in pods}
        if fault == 'joint' and index == 1:
            pod_rows['pod-0']['timestamp'] = '2026-11-26T00:00:39Z'
        if fault == 'joint' and index == 2:
            pod_rows['pod-0']['window'] = '25s'
        if quarantine and index == 2:
            pod_rows['pod-0'].update(timestamp='2026-11-26T00:00:35Z', window='4s')
        if fault == 'quarantine_uid' and index in (1, 2):
            pod_rows['pod-0']['metadata']['uid'] = 'another-uid'
        if fault == 'quarantine_all' and index == 4:
            pod_rows['pod-0'].update(timestamp='2026-11-26T00:00:46Z', window='4s')
        if fault == 'quarantine_insufficient' and index == 3:
            pod_rows['pod-0']['window'] = '25s'
        if fault == 'quarantine_regression' and index == 2:
            pod_rows['pod-0']['timestamp'] = '2026-11-26T00:00:34Z'
        free = 'Mem: 1000 200 500 0 300 700\n'
        meminfo = 'MemTotal: 1000 kB\nMemFree: 500 kB\nMemAvailable: 700 kB\n'
        native_pods = list(pod_rows.values())
        if fault == 'duplicate':
            native_pods.append(native_pods[0])
        if fault == 'missing':
            native_pods.pop()
        if fault == 'unrelated':
            native_pods.append({'metadata': {'name': 'other'}})
        raw_commands = {}
        native = (
            ('node', 1, mc.KUBE+['get', '--raw', mc.METRICS_NODE], {'items': [node]}),
            ('pods', 1, mc.KUBE+['get', '--raw', mc.METRICS_PODS],
             {'items': native_pods}),
            ('free', 2, list(mc.FREE), free.encode()),
            ('meminfo', 2, list(mc.MEMINFO), meminfo.encode()),
        )
        for offset, (kind, vm, argv, body) in enumerate(native):
            label = f'command-{tick:04d}'
            save(label+'.stdout', body)
            save(label+'.stderr', b'')
            commands.append({'receipt': label, 'vm_id': vm, 'argv': argv, 'returncode': 0})
            raw_commands[kind] = {'receipt': label, 'before_ns': owner*SECOND+offset*10,
                                  'after_ns': owner*SECOND+offset*10+5}
            tick += 1
        if fault == 'copied' or (fault == 'quarantine_raw' and index == 1):
            node = {**node, 'window': '6s'}
        observations.append({'attempt': index, 'raw_commands': raw_commands,
            'node_metrics': node, 'pod_metrics': pod_rows, 'free_raw': free,
            'meminfo_raw': meminfo, 'free_memory_bytes': 500})
    if fault == 'excess_attempt':
        observations[-1]['attempt'] = 13
    commands.sort(key=lambda row: row['receipt'])
    save('commands.jsonl', b''.join(json.dumps(row).encode()+b'\n' for row in commands))
    groups = []
    if quarantine and fault not in ('quarantine_missing', 'quarantine_regression'):
        groups.append({'source': 'pod/pod-0', 'timestamp_ns': epoch+35*SECOND,
                       'attempts': [True, 2] if fault == 'quarantine_forged' else [1, 2]})
        if fault == 'quarantine_all':
            groups.append({'source': 'pod/pod-0', 'timestamp_ns': epoch+46*SECOND,
                           'attempts': [3, 4]})
    save(phase+'.json', {'phase': phase, 'node': identity, 'pod_uids': pods,
        **({'metrics_quarantine': groups} if groups else {}),
        **({'requested_duration_seconds': contract[0], 'max_attempts': contract[1]}
           if contract else {}),
        **({'sample_stop_reason': 'loaded_command_reserve'}
           if fault in ('budget', 'budget_missing_window') else {}),
        'capture_bounds': {'owner_boot_id': 'owner-boot'},
        'clock_capture': {'clock': pin, 'reference': mc.RAW_CLOCK, 'errors': [],
                          'before_ns': 23*SECOND,
                          'after_ns': (23+contract[0] if long_phase else 63)*SECOND},
        'observations': observations})
    result_bundle.write_result_bundle(root, result={
        'run_id': RUN, 'procedure_id': 'wasm_memory', 'lock_sha256': 'sha256:'+'b'*64,
        'resolved_inputs': {'arm': arm, 'pods': 10, 'pass': 'memory', 'sleep_time': 6000},
        'observed_images': [], 'placements': [{'role': 'worker', 'vm_id': 2,
            'runtime_node': 'worker', 'guest_name': 'worker'}], 'counts': {}, 'metrics': {},
        'outcome': {'status': 'succeeded', 'detail': None},
        'workload_cleanup': {'status': 'succeeded', 'detail': None},
        'deployment_teardown': {'status': 'succeeded', 'requested': True, 'detail': None}},
        expected_artifact_roles=(phase+'.json',), artifact_paths=paths)


class WasmMemoryClockTests(unittest.TestCase):
    """Replay native window boundaries without a live Kubernetes dependency."""

    def test_same_attempt_native_linux_and_distinct_metrics_from_moved_bundle(self):
        """Replay both phases and retain an early row without counting its source."""
        for phase in mc.PHASES:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)/'original'
                root.mkdir(mode=0o700)
                sealed_memory_bundle(root, phase, None)
                report = mc.replay(root.rename(root.with_name('moved')), phase)
                self.assertEqual(report['status'], 'provisional_enclosures_observed', report)
                self.assertTrue(all(row['linux_enclosed'] for row in report['samples']))
                self.assertEqual(set(report['distinct_enclosed_metrics'].values()), {2})
                self.assertEqual(report['joint_attempts'], [2, 3])
                self.assertEqual(set(report['distinct_joint_metrics'].values()), {2})
                outside = report['samples'][0]['metrics_outside_provisional_range']
                self.assertIn('node/worker', outside)
                self.assertFalse(report['producer_clock_qualified'])
                self.assertFalse(report['continuous_coverage'])
                self.assertFalse(report['scientific_qualified'])

    def test_separate_source_advances_do_not_establish_joint_repeats(self):
        """Hold when each source advances but their enclosed attempts differ."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sealed_memory_bundle(root, 'loaded', 'joint')
            report = mc.replay(root, 'loaded')
            self.assertEqual(set(report['distinct_enclosed_metrics'].values()), {2})
            self.assertEqual(report['status'], 'held', report)
            self.assertEqual(report['joint_attempts'], [3])
            self.assertEqual(set(report['distinct_joint_metrics'].values()), {1})

    def test_loaded_duration_and_attempt_cap_travel_together(self):
        """Keep reserve stops and short spans visible on both ten-Pod schedules."""
        for contract in ((110, 16), (150, 12)):
            for phase, fault, expected in (
                ('loaded', None, 'provisional_enclosures_observed'),
                ('baseline', None, 'held'), ('loaded', 'budget', 'held'),
                ('loaded', 'budget_missing_window', 'held'), ('loaded', 'short', 'held'),
            ):
                with (self.subTest(phase=phase, contract=contract, fault=fault),
                      tempfile.TemporaryDirectory() as temporary):
                    root = Path(temporary)
                    sealed_memory_bundle(root, phase, fault, contract)
                    report = mc.replay(root, phase)
                    self.assertEqual(report['status'], expected, report)
                    if fault in ('budget', 'budget_missing_window'):
                        self.assertIn('R12 loaded sampling stopped to reserve native commands',
                                      report['holds'])
                    if fault == 'short':
                        self.assertIn('R12 loaded memory phase ended before the requested duration',
                                      report['holds'])

    def test_mixed_limits_and_thirteenth_attempt_are_held(self):
        """Require the complete recorded pair and enforce the lower attempt cap."""
        for contract, fault in (((150, 16), None), ((110, 12), None),
                                ((150, 12), 'excess_attempt')):
            with self.subTest(contract=contract), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                sealed_memory_bundle(root, 'loaded', fault, contract)
                report = mc.replay(root, 'loaded')
                self.assertEqual(report['status'], 'held')
                expected = 'observation order' if fault else 'phase duration or attempt limit'
                self.assertIn(expected, str(report['holds']))

    def test_clock_identity_copied_rows_and_post_manifest_change_hold(self):
        """Reject changed clocks, copied values, and corrupted native files."""
        for fault in ('boot', 'missing-boot', 'boolean-controller', 'copied', 'tampered'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                sealed_memory_bundle(root, 'loaded', fault)
                if fault == 'tampered':
                    (root/'benchmark'/'command-0002.stdout').write_bytes(b'changed')
                report = mc.replay(root, 'loaded')
                self.assertEqual(report['status'], 'held')
                self.assertTrue(report['holds'])

    def test_metrics_require_each_selected_pod_once(self):
        """Other workloads may share the namespace but cannot replace our Pods."""
        for fault in ('duplicate', 'missing', 'unrelated'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                sealed_memory_bundle(root, 'loaded', fault)
                report = mc.replay(root, 'loaded')
                self.assertEqual(bool(report['holds']), fault != 'unrelated', report)

    def test_loaded_population_must_match_running_and_runtime_proof(self):
        """Hold when other role bytes disagree with UID-less Metrics responses."""
        for fault in ('running', 'native', 'mixed', 'deleted', 'restart', 'changed'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                sealed_memory_bundle(root, 'loaded', fault)
                report = mc.replay(root, 'loaded')
                self.assertEqual(report['status'], 'held')
                self.assertIn('R12 loaded Running population differs', report['holds'])

    def test_ten_stock_memory_requires_current_windows_and_quarantines_all_conflicts(self):
        """Require both current windows and every member of each conflicting timestamp group."""
        for arm in ('shim-wasmer', 'shim-wasmtime', 'shim-wasmedge', 'crun-wasmer', 'crun-python'):
            for phase, contract, fault, success in (
                ('loaded', (110, 16), 'quarantine_valid', True),
                ('loaded', (150, 12), 'quarantine_valid', True),
                ('loaded', (160, 19), 'quarantine_valid', False),
                ('baseline', (80, 16), None, True),
                ('loaded', (80, 16), None, False),
                ('baseline', None, None, False),
                ('baseline', (80, 16), 'short', False),
                ('loaded', (110, 16), 'quarantine_missing', False),
            ):
                with (self.subTest(arm=arm, phase=phase, contract=contract, fault=fault),
                      tempfile.TemporaryDirectory() as temporary):
                    root = Path(temporary)
                    sealed_memory_bundle(root, phase, fault, contract, arm=arm)
                    report = mc.replay(root, phase)
                    self.assertEqual(report['status'], 'provisional_enclosures_observed'
                                     if success else 'held', report)
                    if success and phase == 'loaded':
                        self.assertEqual(report['joint_attempts'], [3, 4])
                    if contract == (160, 19):
                        self.assertIn('R12 memory phase duration or attempt limit differs',
                                      report['holds'])

    def test_wasmtime_loaded_quarantine_preserves_native_rows_and_excludes_both_pairs(self):
        """Keep the conflicting rows out of every joint source on the longer schedule."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sealed_memory_bundle(root, 'loaded', 'quarantine_valid', (150, 12), arm='crun-wasmtime')
            report = mc.replay(root, 'loaded')
            self.assertEqual(report['status'], 'provisional_enclosures_observed', report)
            self.assertEqual([row['attempt'] for row in report['samples']], [1, 2, 3, 4])
            self.assertEqual(report['joint_attempts'], [3, 4])
            self.assertEqual([row['attempt'] for row in report['samples']
                              if row.get('qualification_excluded')], [1, 2])
            self.assertEqual(set(report['distinct_joint_metrics'].values()), {2})
            self.assertFalse(report['producer_clock_qualified'])
            self.assertFalse(report['scientific_qualified'])

    def test_wasmtime_loaded_quarantine_holds_on_bad_custody_and_insufficient_pairs(self):
        """Reject unverified exclusions and insufficient remaining coverage."""
        faults = {
            'quarantine_missing': 'quarantine differs',
            'quarantine_forged': 'quarantine differs',
            'quarantine_raw': 'Metrics',
            'quarantine_uid': 'Metrics source UID differs',
            'quarantine_all': 'fewer than two',
            'quarantine_insufficient': 'fewer than two',
            'quarantine_regression': 'regressed',
        }
        for fault, reason in faults.items():
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                sealed_memory_bundle(root, 'loaded', fault, (150, 12), arm='crun-wasmtime')
                report = mc.replay(root, 'loaded')
                self.assertEqual(report['status'], 'held', report)
                self.assertTrue(any(reason in issue for issue in report['holds']), report)
                if fault == 'quarantine_all':
                    self.assertEqual(set(report['distinct_enclosed_metrics'].values()), {0})
                    self.assertEqual(set(report['distinct_joint_metrics'].values()), {0})

    def test_quarantine_is_scoped_to_the_stock_memory_cohort(self):
        """Keep the original Python control independent of the stock quarantine rule."""
        for arm, fault, expected in (('crun-wasmtime', None, [2, 3]),
                                     ('runc-python', 'quarantine_valid', [1, 2, 3, 4])):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                sealed_memory_bundle(root, 'loaded', fault, (110, 16), arm=arm)
                report = mc.replay(root, 'loaded')
                self.assertEqual(report['status'], 'provisional_enclosures_observed', report)
                self.assertEqual(report['joint_attempts'], expected)
                self.assertFalse(any(r.get('qualification_excluded') for r in report['samples']))

    def test_partial_observer_start_retires_once_and_keeps_phase_receipt(self):
        """A partially started clock must close while leaving its hold accessible."""
        run = SimpleNamespace(worker=SimpleNamespace(vm_id=2), directory=Path(RUN),
                              deployment=None)
        phase = mc.PhaseClock(run, 'loaded')
        with patch.object(mc.clock, 'Window') as create:
            window = create.return_value
            window.closed = False
            window.files = {}
            window.start.side_effect = OSError('observer unavailable')
            window.finish.side_effect = lambda: setattr(window, 'closed', True)
            phase.start([{'metadata': {'name': 'worker'}}], 'worker')
            receipt = phase.receipt(1, 2)
            window.finish.assert_called_once_with()
        self.assertIsNone(receipt['clock'])
        self.assertIn('observer unavailable', receipt['errors'][0])

    def test_capture_pins_only_worker_and_brackets_original_receipt(self):
        """Pin the clock's exact worker and keep the underlying command bytes."""
        run = SimpleNamespace(worker=SimpleNamespace(vm_id=2), directory=Path(RUN),
                              deployment=None, serial=10)
        phase = mc.PhaseClock(run, 'baseline')
        worker = {'metadata': {'name': 'worker'}}

        def command():
            run.serial += 1
            return b'original native bytes'

        with (patch.object(mc.clock, 'Window') as create,
              patch.object(phase, 'stamp', side_effect=[20, 30])):
            window = create.return_value
            window.closed = False
            window.files = {'node-2': {'path': 'clock-node-2.json', 'bytes': 42, 'sha256': 'a'*64}}
            phase.start([{'metadata': {'name': 'other'}}, worker], 'worker')
            self.assertEqual(create.call_args.args[1], [(run.worker, worker)])
            self.assertEqual(phase.measure('node', command), b'original native bytes')
            phase.retire()
            capture = phase.receipt(10, 40)
        self.assertEqual(phase.commands['node'],
                         {'receipt': 'command-0011', 'before_ns': 20, 'after_ns': 30})
        self.assertEqual(capture['clock']['path'], 'benchmark/baseline-clock-node-2.json')
