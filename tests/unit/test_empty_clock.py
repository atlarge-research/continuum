"""Synthetic R03 causal clock contracts without remote execution or clock changes."""

# Fixed source and private protocol internals are exercised with stdlib fixture peers.
# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel,exec-used

import base64
import errno
import io
import json
from pathlib import Path
import tempfile
import unittest
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from modules.benchmarks import analysis
from modules.benchmarks.empty.analysis import analyze
from modules.benchmarks.empty import runtime
from tests.unit.test_empty_runtime import run_fixture, POD
from tests.unit.test_columbo_analysis import correlated_fixture, save_proof


def observation(clock_id='clock', node='node', boot='boot'):
    """Finite causal samples deliberately carry broad absolute uncertainty."""
    rows = []
    for index in range(10):
        wall = index*1000000000
        rows.append({'request': json.dumps({'action': 'sample', 'id': index})+'\n',
            'before_ns': wall+100, 'after_ns': wall+200000100,
            'response': json.dumps({'type': 'sample', 'id': index,
                                   'wall_ns': wall, 'boot_id': boot})+'\n'})
    ready = {'type': 'ready', 'boot_id': boot, 'armed': True, 'wall_ns': 0}
    final = {'type': 'stopped', 'id': 10, 'boot_id': boot, 'step_free': True,
             'samples': 10, 'wall_ns': 10000000000}
    return {'protocol': 'r03-causal-envelope-v1', 'run_id': 'synthetic-only',
            'clock_id': clock_id, 'node_uid': node, 'boot_id': boot,
            'reference': {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner-boot'},
            'observer_source_sha256': analysis.CAUSAL_OBSERVER_SHA256, 'samples': rows,
            'ready': ready, 'ready_raw': json.dumps(ready)+'\n',
            'final': final, 'final_raw': json.dumps(final)+'\n',
            'stop_request': '{"action":"stop","id":10}\n',
            'owner_boot_id_after': 'owner-boot',
            'returncode': 0, 'stderr': '', 'errors': [], 'partial_stdout_b64': '',
            'remote_exit': 'normal_foreground_stop'}


def causal_fixture(root):
    manifest, proof, _records = correlated_fixture(root)
    worker_files = set()
    for row in manifest['files']:
        if row['component'] in ('kubelet', 'application'):
            row.update(clock_id='worker', node_uid='worker', boot_id='worker-boot')
            worker_files.add(row['path'])
    for row in proof['associations']:
        if row['file'] in worker_files:
            row.update(node_uid='worker', boot_id='worker-boot')
    proof['clock_protocol'] = 'r03-causal-envelope-v1'
    proof['clock_files'] = {}
    for clock_id, node, boot in (('clock', 'node', 'boot'), ('worker', 'worker', 'worker-boot')):
        raw = analysis.encode(observation(clock_id, node, boot))
        path = clock_id+'.json'
        (root/path).write_bytes(raw)
        proof['clock_files'][clock_id] = {'path': path, 'bytes': len(raw),
                                         'sha256': analysis.sha(raw)}
    log = (root/'app.log').read_bytes()
    read = {'boot_id': 'worker-boot',
            'path': '/var/log/pods/default_empty-1-abc_pod-uid/empty-1/0.log',
            'bytes': len(log), 'sha256': analysis.sha(log), 'device': 1, 'inode': 2,
            'data': base64.b64encode(log).decode()}
    proof['clock_start'] = {'owner_before_ns': 7300000000, 'owner_after_ns': 7400000000}
    for name, raw in (('log', log), ('read', analysis.encode(read))):
        path = 'start-'+name+'.json'
        (root/path).write_bytes(raw)
        proof['clock_start'][name] = {'path': path, 'bytes': len(raw), 'sha256': analysis.sha(raw)}
    save_proof(root, manifest, proof)
    return manifest, proof


class EmptyClockTests(unittest.TestCase):
    def test_exact_foreground_observer_command_for_both_protocols(self):
        import shlex
        from infrastructure.ansible import scoped_ssh_options
        from modules.benchmarks.empty import clock

        guest = SimpleNamespace(vm_id=2, name='cloud2_operator_with_a_very_long_login_name',
                                ip='192.0.2.2')
        node = {'metadata': {'uid': 'node'}, 'status': {'nodeInfo': {'bootID': 'boot'}}}
        deployment = SimpleNamespace(known_hosts=Path('/my run/known'), ssh_key=Path('/my run/key'))
        for resource, source in ((False, clock.OBSERVER), (True, clock.R04_RESOURCE_OBSERVER)):
            expected = ['/usr/bin/ssh', *scoped_ssh_options(deployment.known_hosts), '-T', '-i',
                        '/my run/key', '--', 'cloud2_operator_with_a_2e52d126@192.0.2.2',
                        shlex.join(('/usr/bin/python3', '-I', '-B', '-c', source))]
            with self.subTest(resource=resource), patch.object(clock, '_Observer') as make:
                clock.Window(deployment, [(guest, node)], 'run', Mock(), resource=resource)
                self.assertEqual(make.call_args.args[0], expected)
                actual = clock.observer_argv(deployment, guest, resource=resource)
                self.assertEqual(actual, expected)

    def test_r04_resource_observer_has_a_separate_source_and_protocol(self):
        from modules.benchmarks.empty import clock
        import hashlib
        record = observation()
        record['protocol'] = clock.R04_RESOURCE_PROTOCOL
        record['observer_source_sha256'] = hashlib.sha256(
            clock.R04_RESOURCE_OBSERVER.encode()).hexdigest()
        with self.assertRaises(ValueError):
            analysis.validate_causal_clock(record, 'synthetic-only', 'clock')
        verified = analysis.validate_causal_clock(
            record, 'synthetic-only', 'clock', resource=True)
        self.assertEqual(len(verified['samples']), 10)
        with self.assertRaises(ValueError):
            analysis.validate_causal_clock(observation(), 'synthetic-only', 'clock', resource=True)
        self.assertEqual(hashlib.sha256(clock.OBSERVER.encode()).hexdigest(),
                         analysis.CAUSAL_OBSERVER_SHA256)

    def test_observer_cadence_preserves_default_and_rejects_nonfinite_nonpositive_values(self):
        from modules.benchmarks.empty import clock
        observer = clock._Observer([], {}, {})
        self.addCleanup(observer.selector.close)
        self.assertEqual(observer.sample_interval, .001)
        slower = clock._Observer([], {}, {}, sample_interval=.015)
        self.addCleanup(slower.selector.close)
        self.assertEqual(slower.sample_interval, .015)
        for value in (0, -1, True, '0.015', float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                clock._Observer([], {}, {}, sample_interval=value)

    def test_window_passes_explicit_cadence_to_both_observers(self):
        from modules.benchmarks.empty import clock
        guest = SimpleNamespace(vm_id=1, name='guest_user', ip='192.0.2.1')
        node = {'metadata': {'uid': 'node'}, 'status': {'nodeInfo': {'bootID': 'boot'}}}
        deployment = SimpleNamespace(known_hosts=Path('/known'), ssh_key=Path('/key'))
        with patch.object(clock, '_Observer') as observer:
            clock.Window(deployment, [(guest, node), (guest, node)], 'run', lambda *_: None,
                         sample_interval=.015, initial_sampling=(.003, 10))
        self.assertEqual(observer.call_count, 2)
        for call in observer.call_args_list:
            self.assertEqual(call.kwargs['sample_interval'], .015)
            self.assertEqual(call.kwargs['initial_sampling'], (.003, 10))
        with patch.object(clock, 'owner_boot') as owner:
            with self.assertRaises(ValueError):
                clock.Window(deployment, [], 'run', lambda *_: None,
                             initial_sampling=(.003, 0))
        owner.assert_not_called()

    def test_initial_sampling_membership_and_validation_preserve_default_pacing(self):
        from modules.benchmarks.empty import clock
        observer = clock._Observer([], {}, {}, sample_interval=.015,
                                   initial_sampling=(.003, 10))
        default = clock._Observer([], {}, {})
        self.addCleanup(observer.selector.close)
        self.addCleanup(default.selector.close)
        for elapsed, interval in ((0, .003), (9.999, .003), (10, .015), (179, .015)):
            with self.subTest(elapsed=elapsed):
                self.assertEqual(observer._wait_interval(elapsed), interval)
                self.assertEqual(default._wait_interval(elapsed), .001)
        for value in ((0, 10), (.003, 0), (True, 10), (.003, float('inf')),
                      (.003, float('nan')), (.003,), [.003, 10], 'bad'):
            with self.subTest(initial_sampling=value), self.assertRaises(ValueError):
                clock._Observer([], {}, {}, initial_sampling=value)

    def test_cancelled_owner_clock_read_preserves_original_and_partial_receipt(self):
        from modules.benchmarks.empty import clock
        observer = clock._Observer([], {'clock_id': 'unstarted'}, {})
        first = KeyboardInterrupt('clock finalization interrupted')
        window = clock.Window.__new__(clock.Window)
        window.closed, window.files = False, {}
        window.observers = [observer, SimpleNamespace(identity={'clock_id': 'other'},
            finish=Mock(return_value={'fixture': 'other'}))]
        window.save = Mock()
        with patch.object(clock, 'owner_boot', side_effect=first):
            with self.assertRaises(KeyboardInterrupt) as caught:
                window.finish()
        self.assertIs(caught.exception, first)
        self.assertEqual(window.save.call_count, 2)
        partial = json.loads(window.save.call_args_list[0].args[1])
        self.assertIsNone(partial['owner_boot_id_after'])
        self.assertEqual(partial['remote_exit'], 'unverified_until_owned_guest_teardown')
        self.assertIn('KeyboardInterrupt', partial['errors'][0])

    def test_r03_clock_failure_after_launch_keeps_workload_and_independent_finalization(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            events = []
            window = SimpleNamespace(start=lambda: events.append('armed'), closed=False, files={})
            def finish():
                events.append('clock-close')
                raise OSError('clock receipt failed')
            window.finish = finish
            def workload():
                events.append('workload-completed')
            with (patch.object(runtime.clock, 'Window', return_value=window),
                  patch.object(run, '_execute_workload', side_effect=workload)):
                run.execute()
            self.assertEqual(events, ['armed', 'workload-completed', 'clock-close'])
            self.assertIn('OSError', run.clock_holds[0])
            first = KeyboardInterrupt('workload cancellation')
            with (patch.object(runtime.clock, 'Window', return_value=window),
                  patch.object(run, '_execute_workload', side_effect=first),
                  self.assertRaises(KeyboardInterrupt) as caught):
                run.execute()
            self.assertIs(caught.exception, first)
            self.assertIn('clock finalization', ' '.join(getattr(first, '__notes__')))

    def test_r03_current_cri_start_read_precedes_final_sample_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.app = {'path': '/var/log/pods/default_current_'+POD+'/empty/0.log'}
            events = []
            window = SimpleNamespace(closed=False, finish=lambda: events.append('final-sample'))
            run.clock_window = window
            raw = b'2026-11-23T12:00:00Z stdout F Start the application\n'
            def read_log(_component, _guest, _path, suffix, **_options):
                events.append('current-cri-read')
                run.save('application.log.'+suffix+'.json', b'{"native":"fixture"}')
                return {}, raw
            with patch.object(run, 'read_log', side_effect=read_log):
                run.clock_application_start(runtime.time.monotonic()+30)
            self.assertEqual(events, ['current-cri-read', 'final-sample'])
            self.assertIsNotNone(run.clock_start)
            self.assertLessEqual(run.clock_start['owner_before_ns'],
                                 run.clock_start['owner_after_ns'])

    def test_current_cri_start_retry_never_reads_after_workload_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.app = {'path': '/var/log/pods/default_current_'+POD+'/empty/0.log'}
            run.clock_window = SimpleNamespace(closed=False, finish=Mock())
            with (patch.object(runtime.time, 'monotonic', return_value=100),
                  patch.object(run, 'read_log') as read):
                run.clock_application_start(99)
            read.assert_not_called()
            run.clock_window.finish.assert_called_once_with()
            self.assertIn('deadline exhausted', run.clock_holds[0])

    def test_strict_portable_trace_reader_replays_new_clock_files_and_keeps_old_path(self):
        from scripts.test.check_results import _check_canonical_trace
        from modules.benchmarks.empty import trace
        from tests.unit.test_columbo_analysis import fixture
        for causal in (False, True):
            with self.subTest(causal=causal), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = causal_fixture(root) if causal else fixture(root)
                annotated = trace.annotate(root, manifest, proof)
                annotated['native_collection_holds'] = []
                (root/'annotated.json').write_bytes(analysis.encode(annotated))
                (root/'collection.json').write_bytes(analysis.encode({'complete': True, 'errors': []}))
                receipt = {'artifacts': {name: {'path': name} for name in (
                    'manifest.json', 'annotated.json', 'timings.csv', 'collection.json')}}
                _check_canonical_trace(root, receipt)
                if causal:
                    raw = json.loads((root/'worker.json').read_bytes())
                    raw['final']['step_free'] = False
                    (root/'worker.json').write_bytes(analysis.encode(raw))
                    with self.assertRaises(ValueError):
                        _check_canonical_trace(root, receipt)

    def test_clock_record_cap_holds_before_another_request(self):
        from modules.benchmarks.empty import clock
        observer = clock._Observer([], {'clock_id': 'unstarted'}, {})
        observer.bytes = clock.CAP-262144-2047
        with patch.object(observer, 'request') as request:
            with self.assertRaisesRegex(ValueError, 'resource cap'):
                observer.sample()
        request.assert_not_called()
        with patch.object(clock, 'owner_boot', return_value='owner'):
            observer.finish()

    def test_never_started_observer_closes_its_owned_selector(self):
        from modules.benchmarks.empty import clock
        observer = clock._Observer([], {'clock_id': 'unstarted'}, {})
        with (patch.object(clock, 'owner_boot', return_value='owner'),
              patch.object(observer.selector, 'close', wraps=observer.selector.close) as close):
            observer.finish()
        close.assert_called_once_with()

    def test_actual_foreground_observer_handshakes_and_reaps_a_stdlib_fixture_peer(self):
        from modules.benchmarks.empty import clock
        peer = '''import json,sys,time
boot='guest-boot';n=0
print(json.dumps(dict(type='ready',boot_id=boot,armed=True,wall_ns=time.time_ns())),flush=True)
for raw in sys.stdin:
 q=json.loads(raw)
 if q['action']=='stop':
  print(json.dumps(dict(type='stopped',id=n,samples=n,step_free=True,boot_id=boot,
                       wall_ns=time.time_ns())),flush=True);break
 print(json.dumps(dict(type='sample',id=n,wall_ns=time.time_ns(),boot_id=boot)),flush=True)
 n+=1
'''
        identity = {'run_id': 'fixture', 'clock_id': 'guest', 'node_uid': 'node',
                    'boot_id': 'guest-boot'}
        observer = clock._Observer([sys.executable, '-I', '-B', '-c', peer], identity,
            {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner'}, sample_interval=.015,
            initial_sampling=(.003, 10))
        with (patch.object(clock, 'owner_boot', return_value='owner'),
              patch.object(observer.stop, 'wait', wraps=observer.stop.wait) as wait):
            try:
                observer.start()
            finally:
                raw = observer.finish()
        checked = analysis.validate_causal_clock(raw, 'fixture', 'guest')
        self.assertGreaterEqual(len(checked['samples']), 2)
        self.assertEqual(raw['returncode'], 0)
        self.assertTrue(observer.child.stdout.closed)
        self.assertTrue(observer.child.stderr.closed)
        self.assertTrue(observer.child.stdin.closed)
        wait.assert_called_with(.003)

    def test_actual_guest_observer_arms_cancel_on_set_and_preserves_step_failure(self):
        from modules.benchmarks.empty import clock
        for stepped in (False, True):
            with self.subTest(stepped=stepped):
                library = SimpleNamespace(timerfd_create=Mock(return_value=42),
                                          timerfd_settime=Mock(return_value=0))
                output, error = io.StringIO(), io.StringIO()
                requests = b''.join((json.dumps({'action': action, 'id': index})+'\n').encode()
                    for index, action in enumerate(('sample', 'sample', 'stop')))
                stream = io.BytesIO(requests)
                def read(fd, count, stepped=stepped, stream=stream):
                    if fd == 0:
                        return stream.readline(count)
                    if stepped:
                        raise OSError(errno.ECANCELED, 'clock step')
                    raise BlockingIOError()
                with (patch('ctypes.CDLL', return_value=library),
                      patch('pathlib.Path.read_text', return_value='guest-boot'),
                      patch('os.read', side_effect=read), patch('os.close') as close,
                      patch('select.select', return_value=([0], [], [])),
                      patch('sys.stdin', SimpleNamespace(buffer=io.BytesIO(requests))),
                      patch('sys.stdout', output), patch('sys.stderr', error)):
                    if stepped:
                        with self.assertRaises(SystemExit):
                            exec(compile(clock.OBSERVER, '<guest clock fixture>', 'exec'), {})
                    else:
                        exec(compile(clock.OBSERVER, '<guest clock fixture>', 'exec'), {})
                self.assertEqual(library.timerfd_settime.call_args.args[1], 3)
                close.assert_called_once_with(42)
                if stepped:
                    self.assertEqual(error.getvalue(), 'OSError\n')
                    self.assertEqual(output.getvalue(), '')
                else:
                    rows = [json.loads(line) for line in output.getvalue().splitlines()]
                    self.assertEqual([row['type'] for row in rows],
                                     ['ready', 'sample', 'sample', 'stopped'])
                    self.assertTrue(rows[-1]['step_free'])

    def test_window_attempts_every_stop_and_receipt_preserving_first_persistence_failure(self):
        from modules.benchmarks.empty import clock
        window = clock.Window.__new__(clock.Window)
        first = KeyboardInterrupt('receipt interrupted')
        second = OSError('other receipt failed')
        window.closed, window.files = False, {}
        window.observers = [SimpleNamespace(identity={'clock_id': 'node-'+str(index)},
            finish=Mock(return_value={'fixture': index})) for index in (1, 2)]
        window.save = Mock(side_effect=[first, second])
        with self.assertRaises(KeyboardInterrupt) as caught:
            window.finish()
        self.assertIs(caught.exception, first)
        self.assertEqual(window.save.call_count, 2)
        self.assertTrue(all(observer.finish.call_count == 1 for observer in window.observers))
        self.assertIn('OSError', ' '.join(getattr(first, '__notes__')))
        window.finish()
        self.assertEqual(window.save.call_count, 2)

    def test_actual_analyzer_replays_causal_operands_without_historical_offsets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof = causal_fixture(root)
            proof['clocks'] = {}
            save_proof(root, manifest, proof)
            actual = analyze(manifest, root)
            self.assertTrue(actual['analysis_complete'], actual['holds'])
            self.assertEqual(actual['clock_protocol'], 'r03-causal-envelope-v1')
            self.assertEqual(actual['timings'][0]['nominal_basis'], 'causal interval midpoint')
            self.assertIn('elapsed_lower_ns', actual['timings'][0])
            self.assertFalse(actual['qualified'])

    def test_actual_analyzer_holds_each_malformed_or_incomplete_clock_operand(self):
        for fault in ('id', 'request', 'backwards_owner', 'backwards_guest', 'boot',
                      'step', 'terminal', 'source', 'error', 'reference', 'window'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = causal_fixture(root)
                row = observation()
                if fault == 'id':
                    row['samples'][1]['response'] = row['samples'][0]['response']
                if fault == 'request':
                    row['samples'][1]['request'] = '{"action":"stop","id":1}\n'
                if fault == 'backwards_owner':
                    row['samples'][1]['before_ns'] = 0
                if fault == 'backwards_guest':
                    row['samples'][1]['response'] = row['samples'][0]['response'].replace(
                        '"id": 0', '"id": 1')
                if fault == 'boot':
                    row['ready']['boot_id'] = 'different'
                if fault == 'step':
                    row['final']['step_free'] = False
                if fault == 'terminal':
                    row['returncode'] = 1
                if fault == 'source':
                    row['observer_source_sha256'] = 'not-a-hash'
                if fault == 'error':
                    row['errors'] = ['transport timeout']
                if fault == 'reference':
                    row['reference']['clock'] = 'CLOCK_REALTIME'
                if fault == 'window':
                    row['samples'] = row['samples'][:2]
                    row['final']['samples'] = 2
                raw = analysis.encode(row)
                (root/'clock.json').write_bytes(raw)
                proof['clock_files']['clock'].update(bytes=len(raw), sha256=analysis.sha(raw))
                save_proof(root, manifest, proof)
                result = analyze(manifest, root)
                self.assertFalse(result['analysis_complete'])
                self.assertTrue(result['holds'])

    def test_same_clock_raw_order_is_strict_even_when_absolute_envelopes_overlap(self):
        clock = analysis.validate_causal_clock(observation(), 'synthetic-only', 'clock')
        before = analysis.causal_event(2000000000, clock)
        after = analysis.causal_event(2000083800, clock)
        self.assertGreater(before['upper_ns'], after['lower_ns'])
        self.assertTrue(analysis.causal_order(before, after, same_clock=True))
        self.assertFalse(analysis.causal_order(before, before, same_clock=True))
        self.assertFalse(analysis.causal_order(before, after, same_clock=False))


class ClockFrameTests(unittest.TestCase):
    """Replay the bounded wire protocol against the original clock records."""

    def test_clock_frames_preserve_exact_scalar_types(self):
        for key, index, field, value in (
                ('ready_raw', None, 'armed', 1),
                ('final_raw', None, 'step_free', 1),
                ('final_raw', None, 'samples', 10.0),
                ('request', 0, 'id', False),
                ('request', 1, 'id', True),
                ('request', 0, 'id', 0.0),
                ('stop_request', None, 'id', 10.0)):
            with self.subTest(key=key, field=field, value=value), self.assertRaises(ValueError):
                record = observation()
                row = record if index is None else record['samples'][index]
                row[key] = json.dumps({**json.loads(row[key]), field: value})+'\n'
                analysis.validate_causal_clock(record, 'synthetic-only', 'clock')

    def test_clock_replay_checks_each_request_and_reply_line(self):
        for key, limit in (('ready_raw', 1024), ('final_raw', 1024), ('stop_request', 128),
                           ('request', 128), ('response', 1024)):
            record = observation()
            row = record if key in record else record['samples'][0]
            line = row[key]
            row[key] = line.rjust(limit)
            analysis.validate_causal_clock(record, 'synthetic-only', 'clock')
            for invalid in (line.rstrip(), '\n'+line, line.rjust(limit+1)):
                with self.subTest(key=key, size=len(invalid)), self.assertRaises(ValueError):
                    row[key] = invalid
                    analysis.validate_causal_clock(record, 'synthetic-only', 'clock')

        record = observation(boot='böot')
        record['ready_raw'] = (json.dumps(record['ready'], ensure_ascii=False)+'\n').rjust(1024)
        with self.assertRaisesRegex(ValueError, 'byte cap'):
            analysis.validate_causal_clock(record, 'synthetic-only', 'clock')

    def test_clock_replay_requires_the_observers_record_shapes(self):
        for key in ('ready', 'final', 'sample'):
            record = observation()
            if key == 'sample':
                record['samples'][0]['extra'] = 1
            else:
                record[key]['extra'] = 1
                record[key+'_raw'] = json.dumps(record[key])+'\n'
            with self.subTest(key=key), self.assertRaises(ValueError):
                analysis.validate_causal_clock(record, 'synthetic-only', 'clock')

    def test_clock_lines_use_the_same_text_decoder_as_the_observer(self):
        record = observation()
        row = record['samples'][0]
        line = row['response']
        for invalid in ('\ufeff'+line, line.encode('utf-16be').decode('ascii')):
            with self.subTest(line=invalid), self.assertRaises(ValueError):
                row['response'] = invalid
                analysis.validate_causal_clock(record, 'synthetic-only', 'clock')

    def test_stop_clock_must_advance_past_last_sample(self):
        record = observation()
        record['final']['wall_ns'] = json.loads(record['samples'][-1]['response'])['wall_ns']
        record['final_raw'] = json.dumps(record['final'])+'\n'
        with self.assertRaisesRegex(ValueError, 'terminal window'):
            analysis.validate_causal_clock(record, 'synthetic-only', 'clock')
