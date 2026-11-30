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
    def wave_scope(self, *, remaining=1024, seconds=4):
        program = runtime.DENSE_STARTUP_400_NATIVE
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
        self.assertIn("q['arm']=='runc-python'", native)
        compile(native,'<python-startup400>','exec')
        for count, memory, wanted in ((400,False,native), (100,False,runtime.DENSE_NATIVE),
                                      (400,True,runtime.DENSE_NATIVE)):
            with self.subTest(count=count,memory=memory), tempfile.TemporaryDirectory() as tmp:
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
                    run.dense_capture([pod_reply(run)], 'bind')
