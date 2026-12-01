"""Bounded read-only child waves for the exact Python startup400 observer."""

import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from modules.benchmarks.wasm_memory import runtime
from tests.unit.test_wasm_memory_runtime import pod_reply, run_fixture


class WasmStartupNativeTests(unittest.TestCase):
    def wave_scope(self, *, remaining=1024, seconds=4, program=None):
        program = program or runtime.DENSE_STARTUP_400_NATIVE
        start = program.index('def retain(')
        stop = program.index('\ntry:', program.index('def observe(', start))
        scope = {'base64': base64, 'contextlib': contextlib, 'io': io,
                 'json': json, 'os': os, 'selectors': selectors, 'sys': sys,
                 'subprocess': subprocess, 'time': time, 'remaining': remaining,
                 'deadline': time.monotonic()+seconds, 'out': {'records': []}}
        exec(compile(program[start:stop], '<startup-query-wave>', 'exec'), scope)
        return scope

    def process_args(self, code, *args):
        return [sys.executable, '-B', '-c', code, *args]

    def test_wave_preserves_logical_receipt_order_with_out_of_order_children(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = str(Path(temporary)/'sibling-finished')
            first = self.process_args(
                "from pathlib import Path; import sys,time\n"
                "p=Path(sys.argv[1]); deadline=time.monotonic()+2\n"
                "while not p.exists() and time.monotonic()<deadline: time.sleep(.01)\n"
                "assert p.exists(); print('{\"position\":1}')", marker)
            second = self.process_args(
                "from pathlib import Path; import sys\n"
                "Path(sys.argv[1]).write_text('done'); print('{\"position\":2}')", marker)
            scope = self.wave_scope()
            self.assertEqual(scope['external_wave']([first,second]),
                             [{'position': 1}, {'position': 2}])
            rows = scope['out']['records']
            self.assertEqual([row['argv'] for row in rows],
                             [['sudo','-n',*first], ['sudo','-n',*second]])
            self.assertEqual([row['returncode'] for row in rows], [0,0])

    def test_wave_caps_combined_stdout_and_stderr_without_leaving_children(self):
        output = self.process_args("import os; os.write(1,b'x'*96); os.write(2,b'y'*96)")
        sibling = self.process_args("import time; time.sleep(30)")
        scope = self.wave_scope(remaining=128)
        children = []
        popen = subprocess.Popen
        def record(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child
        with patch.object(subprocess, 'Popen', side_effect=record):
            with self.assertRaisesRegex(AssertionError, 'byte cap'):
                scope['external_wave']([output,sibling])
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.poll() is not None for child in children))
        rows = scope['out']['records']
        self.assertTrue(any(row.get('output_truncated') for row in rows))
        self.assertLessEqual(sum(len(base64.b64decode(row[key]))
                                 for row in rows for key in ('stdout','stderr')), 128)

    def test_wave_deadline_preserves_finished_sibling_and_reaps_stuck_child(self):
        stuck = self.process_args("import time; time.sleep(30)")
        completed = self.process_args("print('{\"valid\": true}')")
        scope = self.wave_scope(seconds=.8)
        children = []
        popen = subprocess.Popen
        def record(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child
        with patch.object(subprocess, 'Popen', side_effect=record):
            with self.assertRaisesRegex(AssertionError, 'deadline'):
                scope['external_wave']([stuck,completed])
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.poll() is not None for child in children))
        first, second = scope['out']['records']
        self.assertLess(first['returncode'], 0)
        self.assertEqual(second['returncode'], 0)
        self.assertEqual(json.loads(base64.b64decode(second['stdout'])), {'valid': True})

    def test_inline_observer_cannot_exceed_budget_left_by_wave(self):
        scope = self.wave_scope(remaining=32)
        wave = self.process_args("print('{\"position\":1}')")
        self.assertEqual(scope['external_wave']([wave]), [{'position': 1}])
        with self.assertRaisesRegex(AssertionError, 'byte cap'):
            scope['observe']("print('x'*32)", {})
        first, inline = scope['out']['records']
        self.assertTrue(inline['output_truncated'])
        self.assertEqual(scope['remaining'], 0)
        self.assertEqual(sum(len(base64.b64decode(row[key]))
                             for row in (first, inline) for key in ('stdout', 'stderr')), 32)

    def test_timing_keeps_existing_inline_capture_byte_cap(self):
        scope = self.wave_scope(remaining=32, program=runtime.DENSE_STARTUP_400_TIMED_NATIVE)
        with self.assertRaisesRegex(AssertionError, 'byte cap'):
            scope['observe']("print('x'*32)", {})
        row, = scope['out']['records']
        self.assertTrue(row['output_truncated'])
        self.assertEqual(len(base64.b64decode(row['stdout'])), 32)

    def test_wave_stops_stuck_sibling_on_observed_nonzero_exit(self):
        stuck = self.process_args("import time; time.sleep(30)")
        failed = self.process_args("import sys; sys.stderr.write('query error'); sys.exit(7)")
        scope = self.wave_scope(seconds=2)
        with self.assertRaisesRegex(AssertionError, 'native command failed'):
            scope['external_wave']([stuck,failed])
        first, second = scope['out']['records']
        self.assertLess(first['returncode'], 0)
        self.assertEqual(second['returncode'], 7)
        self.assertEqual(base64.b64decode(second['stderr']), b'query error')

    def test_compiled_command_and_dispatch_keep_existing_observer_bytes(self):
        self.assertEqual(hashlib.sha256(runtime.DENSE_NATIVE.encode()).hexdigest(),
                         '7a8b29173e9b4f38e449f9eccfcc7f016be42fea77bdb5944e2077d650bb9a03')
        self.assertEqual(hashlib.sha256(runtime.DENSE_WASMEDGE_NATIVE.encode()).hexdigest(),
                         '6f34b6a1867a7e446ec6ec5fbe32948a8816fea8111b38827dfaa0508fdb06f7')
        native = runtime.DENSE_STARTUP_400_NATIVE
        self.assertEqual(hashlib.sha256(native.encode()).hexdigest(),
                         'a9fbd0238cefed7b215590d451b13089c7a37903a2e2b0d8fb76ec0e228656de')
        self.assertIn("q['arm']=='runc-python'", native)
        compile(native,'<python-startup400>','exec')
        for count, memory, action, wanted in (
                (400, False, 'bind', runtime.DENSE_STARTUP_400_TIMED_NATIVE),
                (400, False, 'logs', native), (100, False, 'bind', runtime.DENSE_NATIVE),
                (400, True, 'bind', runtime.DENSE_NATIVE)):
            with self.subTest(count=count,memory=memory,action=action), \
                    tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.count,run.memory = count,memory
                def command(guest, argv, *, payload, timeout):
                    self.assertEqual(guest,run.worker)
                    self.assertEqual(argv[-1],wanted)
                    self.assertEqual(timeout,20)
                    self.assertEqual(json.loads(payload)['arm'],'runc-python')
                    run.serial = 1
                    return run.save('command-0001.stdout', b'{"records":[{}]}')
                with patch.object(run,'command',side_effect=command):
                    run.dense_capture([pod_reply(run)], action)

    def test_worker_stamps_preserve_native_records_and_close_held_prefix(self):
        stub = """
def external_wave(calls):
    out['records'].extend(calls)
    return [{'info': {'sandboxID': args[-1], 'pid': 42}} for args in calls]
def external(args):
    external_wave([args])
def observe(program, request):
    out['records'].append(request)
    if fail and request.get('action')=='process': raise FileNotFoundError('held process')
"""
        request = {'arm':'runc-python','action':'bind','pods':[
            {'pod_uid': f'a0000000-0000-0000-0000-{number:012d}', 'pod_name': f'pod-{number}',
             'container_id': f'{number:064x}'} for number in range(1,9)]}
        for failure in (False, True):
            outputs = []
            for observer in (runtime.DENSE_STARTUP_400_NATIVE,
                             runtime.DENSE_STARTUP_400_TIMED_NATIVE):
                tail = observer.index('\ntry:', observer.index('def observe('))
                program = observer[:tail]+stub+observer[tail:]
                stdout = io.StringIO()
                with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                        contextlib.redirect_stdout(stdout):
                    exec(compile(program,'<timed-startup400>','exec'), {'fail':failure})
                outputs.append(json.loads(stdout.getvalue()))
            original, timed = outputs
            stamps = timed.pop('worker_monotonic_ns')
            self.assertEqual(timed, original)
            expected = (['entry', 'cri-info', 'native-0', 'pre-serialize'] if failure else
                        ['entry', 'cri-info', 'native-0', 'inline-0', 'native-1', 'inline-1',
                         'tasks', 'runtime', 'pre-serialize'])
            self.assertEqual([name for name, _ in stamps], expected)
            self.assertEqual([ns for _, ns in stamps], sorted(ns for _, ns in stamps))
            self.assertEqual(len(timed['records']), 18 if failure else 59)

    def test_mapped_crun_startup400_wave_preserves_mapped_process_operands(self):
        stub = """
def external_wave(calls):
    assert 1 <= len(calls) <= 4
    out['records'].extend(calls)
    return [{'info': {'sandboxID': args[-1], 'pid': int(args[-1], 16)}}
            for args in calls]
def external(args):
    out['records'].append(args)
def observe(program, request):
    label = {WAMR_EXEC: 'executable', WAMR_MAP: 'map', READER: 'reader',
             RUNTIME: 'runtime'}[program]
    out['records'].append([label, request])
    return {'start_ticks': request['pid']+10} if label == 'executable' else {}
"""
        for arm, engine, observer in (
                ('crun-wamr', 'WAMR', runtime.DENSE_STARTUP_400_WAMR_NATIVE),
                ('crun-wasmtime', 'WASMTIME', runtime.DENSE_STARTUP_400_WASMTIME_NATIVE)):
            instrumented = stub.replace('WAMR_', engine + '_')
            request = {'arm': arm,'pods':[
                {'pod_uid': f'a0000000-0000-0000-0000-{number:012d}', 'pod_name': f'pod-{number}',
                 'container_id': f'{number:064x}'} for number in range(1,9)]}
            tail = observer.index('\ntry:', observer.index('def observe('))
            program = compile(observer[:tail] + instrumented + observer[tail:],
                              '<mapped-crun-startup400>', 'exec')
            for action in ('bind', 'logs'):
                with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                    run = run_fixture(Path(tmp))
                    run.arm, run.count = arm, 400
                    stdout = io.StringIO()
                    with patch.object(sys, 'stdin', io.StringIO(json.dumps(
                            {**request, 'action': action}))), contextlib.redirect_stdout(stdout):
                        exec(program, {})
                    document = json.loads(stdout.getvalue())
                    self.assertNotIn('error_type', document)
                    self.assertNotIn('worker_monotonic_ns', document)
                    if action == 'bind':
                        self.assertEqual(len(document['records']), 60)
                        self.assertEqual(document['records'][-1], ['map', {'processes': {
                            f'{number:064x}': {'pid': number, 'start_ticks': number+10}
                            for number in range(1,9)}}])
                    else:
                        self.assertEqual(len(document['records']), 8)
                        self.assertTrue(all(row[0] == 'reader' and row[1]['action'] == 'log'
                                            for row in document['records']))
                    run.serial = 1
                    reply = run.save('command-0001.stdout', b'{"records":[{}]}')
                    with patch.object(run, 'command', return_value=reply) as command:
                        run.dense_capture([pod_reply(run)], action)
                    guest, argv = command.call_args.args
                    self.assertEqual(guest, run.worker)
                    self.assertEqual((argv[-1], command.call_args.kwargs['timeout']),
                                     (observer, 20))
                    request_sent = json.loads(command.call_args.kwargs['payload'])
                    self.assertEqual(request_sent['arm'], arm)
                    self.assertEqual(request_sent['action'], action)

    def test_wasmtime_startup400_has_exact_native_inputs_and_bounded_task_reply(self):
        """Exercise the Wasmtime bind envelope with a representative full task list."""
        observer = runtime.DENSE_STARTUP_400_WASMTIME_NATIVE
        self.assertIn("q['arm']=='crun-wasmtime'", observer)
        self.assertIn(repr(runtime.WASMTIME_EXECUTABLE), observer)
        self.assertIn(repr(runtime.DENSE_WASMTIME_PROCESS), observer)
        self.assertNotIn(repr(runtime.WAMR_EXECUTABLE), observer)
        scope = self.wave_scope(remaining=1024 * 1024, program=observer)
        # Largest other operands from the retained Wasmtime100 bind.
        prior = 852503
        scope['retain']({}, b'x' * prior, b'')
        # Four hundred application tasks and their four hundred sandbox tasks.
        tasks = b'TASK PID STATUS\n' + b''.join(
            f'{value:064x}    {200000 + value}    RUNNING\n'.encode() for value in range(800))
        record = {}
        scope['retain'](record, tasks, b'')
        self.assertEqual(base64.b64decode(record['stdout']), tasks)
        self.assertGreater(scope['remaining'], 0)

    def test_owner_preserves_timed_transport_attempt_with_partial_stdout(self):
        argv = ('sudo','-n','/usr/bin/python3','-I','-B','-c',
                runtime.DENSE_STARTUP_400_TIMED_NATIVE)
        for failed in (False, True):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.count = 400
                reply = (runtime.execution.CaptureFailure(TimeoutError('elapsed'), b'partial', b'')
                         if failed else (0,b'complete',b''))
                def bind(_rows):
                    run.command(run.worker, argv, payload=b'{}', timeout=20)
                with patch.object(run,'dense_bind',side_effect=bind), patch.object(
                        runtime.execution,'capture',side_effect=[reply]):
                    if failed:
                        with self.assertRaises(runtime.execution.CaptureFailure):
                            run.timed_startup_bind([pod_reply(run)], 'command-0032')
                    else:
                        run.timed_startup_bind([pod_reply(run)], 'command-0032')
                timing, = run.startup_400_timings
                self.assertEqual(timing['preceding_pod_list'], 'command-0032')
                self.assertEqual(timing['receipt'], 'command-0001')
                self.assertEqual(timing['capture_failure'], failed)
                self.assertEqual('commands.jsonl' in run.artifacts, not failed)
                self.assertEqual((run.directory/run.artifacts['command-0001.stdout']).read_bytes(),
                                 b'partial' if failed else b'complete')
                lifecycle = [timing[key] for key in ('bind_begin_ns', 'capture_begin_ns',
                    'capture_end_ns', 'post_capture_receipts_end_ns', 'bind_end_ns')]
                self.assertEqual(lifecycle, sorted(lifecycle))
