"""Causal startup bounds from exact initial stdout and a finite worker window."""

# pylint: disable=missing-function-docstring,missing-class-docstring
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from modules.benchmarks import analysis
from modules.benchmarks.empty import clock
from modules.benchmarks.wasm_memory import runtime, startup_clock
from tests.unit.test_empty_clock import observation
from tests.unit.test_wasm_memory_runtime import UID, run_fixture


def _worker(run):
    run.nodes[2] = {'node_uid': 'worker', 'boot_id': 'boot'}
    return {'metadata': {'uid': 'worker'}, 'status': {'nodeInfo': {'bootID': 'boot'}}}


def _hello(second):
    return ('1970-01-01T00:00:'+second+'Z stdout F Hello, World!\n').encode()


def _case(run, count=10):
    worker = _worker(run)
    run.count, run.uid = count, UID
    run.pod_uids = {f'pod-{n}': str(n) for n in range(count)}
    run.cri = dict.fromkeys(run.pod_uids.values())
    data = observation('node-2', 'worker')
    with patch.object(clock, '_Observer') as make:
        clock.Window(run.deployment, [(run.worker, worker)], run.directory.name,
                     Mock(), resource=True)
    data.update(run_id=run.directory.name, argv=make.call_args.args[0],
                observer_source_sha256=analysis.R04_RESOURCE_OBSERVER_SHA256,
                protocol=clock.R04_RESOURCE_PROTOCOL, stderr_encoding='base64')
    receipt = {'errors': [], 'observation_end_ns': 8000000000, 'observer': data}
    submission = {'job_uid': UID, 'clock': 'CLOCK_MONOTONIC_RAW', 'owner_boot_id': 'owner-boot',
                  'owner_before_ns': 500000000, 'owner_after_ns': 600000000}
    starts = dict.fromkeys(run.cri, _hello('03.000000000'))
    return receipt, submission, starts


class StartupClockTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.run_state = run_fixture(Path(temporary))

    def test_exact_and_rounded_hello_use_outer_submission_and_sample_bounds(self):
        run = self.run_state
        for count in (10, 400):
            with self.subTest(count=count):
                receipt, submission, starts = _case(run, count)
                self.assertEqual(startup_clock.bounds(run, receipt, submission, starts),
                                 {'lower_ns': 2400000100, 'upper_ns': 2700000100})
                starts['1'] = _hello('04')
                starts['3'] = _hello('04.000000000')
                self.assertEqual(startup_clock.bounds(run, receipt, submission, starts),
                                 {'lower_ns': 3400000100, 'upper_ns': 4700000100})

    def test_rejects_bad_sample_route_both_boot_changes_and_uncovered_brackets(self):
        run = self.run_state
        original, before, starts = _case(run)
        for part, key, wrong in (
                ('capture', 'errors', ['timeout']), ('capture', 'observation_end_ns', True),
                ('capture', 'observation_end_ns', 9000000101),
                ('submission', 'job_uid', 'other'), ('submission', 'owner_boot_id', 'other'),
                ('submission', 'owner_before_ns', 200000099),
                ('submission', 'owner_after_ns', 499999999),
                ('submission', 'owner_after_ns', 3000000100),
                ('observer', 'run_id', 'other'), ('observer', 'clock_id', 'node-1'),
                ('observer', 'node_uid', 'other'), ('observer', 'boot_id', 'other'),
                ('observer', 'owner_boot_id_after', 'other'),
                ('observer', 'argv', [*original['observer']['argv'][:-1], 'different']),
                ('observer', 'observer_source_sha256', analysis.CAUSAL_OBSERVER_SHA256),
                ('observer', 'remote_exit', 'unverified'),
                ('observer', 'returncode', False), ('observer', 'errors', ['timeout'])):
            with self.subTest(part=part, key=key), self.assertRaises(ValueError):
                capture, submission = deepcopy(original), before.copy()
                {'capture': capture, 'submission': submission,
                 'observer': capture['observer']}[part][key] = wrong
                startup_clock.bounds(run, capture, submission, starts)

    def test_rejects_nonoriginal_starts_and_outside_uncertainty(self):
        run = self.run_state
        capture, submission, starts = _case(run)
        for row in (_hello('03').replace(b'stdout', b'stderr'),
                    _hello('03').replace(b'Hello', b'Goodbye'), _hello('00'),
                    _hello('07'), _hello('09'), _hello('10.000000000')):
            with self.subTest(row=row), self.assertRaises(ValueError):
                startup_clock.bounds(run, capture, submission, {**starts, '1': row})
        starts['foreign'] = starts.pop('1')
        with self.assertRaisesRegex(ValueError, 'population'):
            startup_clock.bounds(run, capture, submission, starts)
        for count, memory in ((100, False), (10, True)):
            run.memory = memory
            with self.assertRaisesRegex(ValueError, 'population'):
                startup_clock.bounds(run, *_case(run, count))

    def test_observer_always_retires_and_preserves_execution_error(self):
        run = self.run_state
        worker = _worker(run)
        for phase in ('start', 'finish', 'cancel'):
            capture = startup_clock.Capture()
            with self.subTest(phase=phase), patch.object(clock, 'Window') as make, \
                    patch.object(run, 'execute', side_effect=ValueError('workload failed')):
                window = make.return_value
                failure = KeyboardInterrupt() if phase == 'cancel' else OSError('clock failed')
                getattr(window, 'start' if phase == 'start' else 'finish').side_effect = failure
                with self.assertRaisesRegex(ValueError, 'workload failed'):
                    capture.execute(run, [worker])
                self.assertTrue(capture.errors)
                window.finish.assert_called_once()

    def test_worker_sampling_stops_after_execution_and_holds_oversize_clock(self):
        run = self.run_state
        worker = _worker(run)
        capture = startup_clock.Capture()
        order = []
        with patch.object(clock, 'Window') as make, \
                patch.object(run, 'execute', side_effect=lambda: order.append('execute')):
            window = make.return_value
            window.start.side_effect = lambda: order.append('start')
            window.finish.side_effect = lambda: order.append('finish')
            capture.execute(run, [worker])
            self.assertEqual(order, ['start', 'execute', 'finish'])
            self.assertTrue(make.call_args.kwargs['resource'])
            self.assertEqual(make.call_args.args[1], [(run.worker, worker)])
            self.assertIsNotNone(capture.end_ns)
            make.call_args.args[3]('clock-node-2.json', analysis.encode({'raw': 'x'*1024}))
        self.assertNotIn(startup_clock.ROLE, run.artifacts)
        run.native_byte_limit = 512
        capture.save(run, runtime.NATIVE_STREAM_LIMIT)
        saved = analysis.decode((run.directory/run.artifacts[startup_clock.ROLE]).read_bytes())
        self.assertTrue(saved['errors'])
        self.assertIsNone(saved['observer'])
        self.assertLessEqual(run.native_bytes, 512)

    def test_partial_start_and_cancellation_stop_once_without_replacing_workload_failure(self):
        run = self.run_state
        worker = _worker(run)
        with patch.object(clock, 'Window') as make, patch.object(run, 'execute') as execute:
            make.return_value.start.side_effect = ValueError('not ready')
            make.return_value.finish.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                startup_clock.Capture().execute(run, [worker])
            make.return_value.finish.assert_called_once()
            execute.assert_not_called()
        with (patch.object(clock, 'Window') as make,
              patch.object(run, 'execute', side_effect=ValueError('application')),
              patch.object(startup_clock.time, 'clock_gettime_ns', side_effect=KeyboardInterrupt)):
            capture = startup_clock.Capture()
            with self.assertRaisesRegex(ValueError, 'application') as failure:
                capture.execute(run, [worker])
            self.assertIn('KeyboardInterrupt', str(failure.exception.__notes__))
            self.assertTrue(capture.errors)
            self.assertIsNone(capture.end_ns)
            make.return_value.finish.assert_called_once()

    def test_missing_worker_clock_holds_timing_without_losing_functional_attempt(self):
        run = self.run_state
        _worker(run)
        with patch.object(clock, 'Window') as make, patch.object(run, 'execute') as execute:
            capture = startup_clock.Capture()
            capture.execute(run, [])
            make.assert_not_called()
            execute.assert_called_once()
            self.assertTrue(capture.errors)
            self.assertIsNone(capture.observer)
            self.assertIsNone(capture.end_ns)
