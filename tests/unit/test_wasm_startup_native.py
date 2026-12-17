"""Bounded read-only observations for dense startup."""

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
from unittest.mock import Mock, patch

from modules.benchmarks.wasm_memory import runtime
from modules.benchmarks.wasm_memory.runtime import (
    _CACHED_BIND, _SHIM_CENSUS, _SHIM_GROUP_CENSUS, _STARTUP_GROUPS, _python_route_commands,
)
from tests.unit.test_wasm_memory_runtime import pod_reply, run_fixture


def _run_observer(program, request, *, watchdog=None, **scope):
    """Run an isolated observer against the supplied test inputs."""
    stdout = io.StringIO()
    # Keep worker timers isolated from any timeout already owned by the test runner.
    with (patch.dict(sys.modules, faulthandler=watchdog or Mock()),
          patch.object(sys, 'stdin', io.StringIO(json.dumps(request))),
          contextlib.redirect_stdout(stdout)):
        exec(program, scope)
    return json.loads(stdout.getvalue())


class WasmStartupNativeTests(unittest.TestCase):
    def wave_scope(self, *, remaining=1024, seconds=4, program=None):
        program = program or runtime.DENSE_STARTUP_400_NATIVE
        start = program.index('def retain(')
        stop = program.index('\ntry:', program.index('def observe(', start))
        scope = {'base64': base64, 'contextlib': contextlib, 'io': io,
                 'json': json, 'os': os, 'selectors': selectors, 'sys': sys,
                 'subprocess': subprocess, 'time': time, 'remaining': remaining,
                 'deadline': time.monotonic()+seconds, 'out': {'records': []}}
        self._execute(program[start:stop], scope)
        return scope

    @staticmethod
    def _execute(program, scope):
        exec(compile(program, '<startup-observer>', 'exec'), scope)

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
                    document = _run_observer(program, {**request, 'action': action})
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

    def test_grouped_python_keeps_every_timed_wave_and_final_census(self):
        """Stamp up to six waves, preserving the existing small-batch programs."""
        for observer, expected in (
                (runtime.DENSE_STARTUP_400_TIMED_NATIVE,
                 'ca9841a3f57c5de2fd56c98795c17504230bba2cc394eaa36c73226d77cfc4db'),
                (runtime.DENSE_STARTUP_400_WASMTIME_GROUP,
                 '2d12161e3e7a3b5e3eb319e25983eca69700c0321a6901e764e27721e0421c9c')):
            self.assertEqual(hashlib.sha256(observer.encode()).hexdigest(), expected)
        observer = runtime.DENSE_STARTUP_400_PYTHON_GROUP
        self.assertIn(repr(runtime.DENSE_GROUP_CENSUS), observer)
        self.assertIn("deadline=time.monotonic()+30;remaining=3*1024*1024", observer)
        stub = """
def external_wave(calls):
    assert 1 <= len(calls) <= 4
    out['records'].extend(calls)
    return [{'info': {'sandboxID': args[-1], 'pid': int(args[-1], 16)}} for args in calls]
def external(args):
    out['records'].append(args)
def observe(program, request):
    assert program == (RUNTIME if request['action']=='runtime' else READER)
    out['records'].append(request)
    if request.get('pid')==expired:
        raise FileNotFoundError('held task')
"""
        tail = observer.index('\ntry:', observer.index('def observe('))
        program = compile(observer[:tail]+stub+observer[tail:], '<timed-group>', 'exec')

        def observe(width, *, action='bind', arm='runc-python', expired=-1):
            request = {'action': action, 'arm': arm, 'pods': [
                {'pod_uid': f'a0000000-0000-0000-0000-{i:012d}', 'pod_name': f'pod-{i}',
                 'container_id': f'{i:064x}'} for i in range(1, width+1)]}
            return _run_observer(program, request, expired=expired)

        for width in (9, 24):
            result = observe(width)
            self.assertNotIn('error_type', result)
            rows = result['records']
            self.assertEqual(len(rows), 7*width+3)
            self.assertEqual(rows[-2][-2:], ['tasks', 'list'])
            self.assertEqual(rows[-1]['task_pids'], list(range(1, width+1)))
            stamps = result['worker_monotonic_ns']
            waves = [f'{phase}-{index}' for index in range((width+3)//4)
                     for phase in ('native', 'inline')]
            self.assertEqual([name for name, _ in stamps],
                             ['entry', 'cri-info', *waves, 'tasks', 'runtime', 'pre-serialize'])
            self.assertEqual([ns for _, ns in stamps], sorted(ns for _, ns in stamps))
        failed = observe(24, expired=21)
        self.assertEqual(failed['error_type'], 'FileNotFoundError')
        self.assertEqual([p for p, _ in failed['worker_monotonic_ns'][-2:]],
                         ['native-5', 'pre-serialize'])
        for options in ({'width': 8}, {'width': 25}, {'width': 9, 'action': 'logs'},
                        {'width': 9, 'arm': 'crun-wasmtime'}):
            with self.subTest(options=options), self.assertRaises(AssertionError):
                observe(**options)

    def _digests(self):
        scope = {'deadline': time.monotonic()+10, 'time': time, 'os': os,
                 'contextlib': contextlib}
        self._execute(runtime.DENSE_GROUP_DIGESTS, scope)
        self.addCleanup(scope['descriptors'].close)
        return scope

    def test_group_reuses_only_a_pinned_inode_and_hashes_from_zero_twice(self):
        """Hold actual stream identities, even across closed readers and alias paths."""
        scope = self._digests()
        data = b'12345678'*10001
        expected = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'binary'
            path.write_bytes(data)
            alias = Path(tmp)/'alias'
            alias.hardlink_to(path)
            twin = Path(tmp)/'same-size'
            twin.write_bytes(b'0'*len(data))
            with patch.object(os, 'pread', wraps=os.pread) as reads:
                with path.open('rb') as stream:
                    stream.seek(42)
                    self.assertEqual(scope['group_digest'](stream), expected)
                    self.assertEqual(stream.tell(), 42)
                first = reads.call_count
                self.assertGreater(first, 0)
                with alias.open('rb') as stream:
                    self.assertEqual(scope['group_digest'](stream), expected)
                self.assertEqual(reads.call_count, first)
                with twin.open('rb') as stream:
                    twin_digest = scope['group_digest'](stream)
                    self.assertNotEqual(twin_digest, expected)
                self.assertEqual(reads.call_count, 2*first)
                self.assertEqual(scope['verify_group'](), 3)
                self.assertEqual(reads.call_count, 4*first)
                pinned = {call.args[0] for call in reads.call_args_list}
                self.assertEqual(len(pinned), 2)
                scope['descriptors'].close()
                for fd in pinned:
                    with self.assertRaises(OSError):
                        os.fstat(fd)

    def test_group_rejects_changed_files_partial_reads_and_expiry(self):
        """A missing byte, stale stamp, differing final hash or late read fails the group."""
        for fault in ('changed', 'short', 'rehash', 'expired', 'mode'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                scope = self._digests()
                path = Path(tmp)/'file'
                path.write_bytes(b'example')
                with path.open('rb') as stream:
                    if fault == 'short':
                        with patch.object(os, 'pread', return_value=b''), self.assertRaises(
                                AssertionError):
                            scope['group_digest'](stream)
                        continue
                    scope['group_digest'](stream)
                    if fault == 'rehash':
                        with (patch.object(os, 'pread', side_effect=[b'changed', b'']),
                              self.assertRaisesRegex(AssertionError, 'digest changed')):
                            scope['verify_group']()
                    else:
                        if fault == 'expired':
                            scope['deadline'] = 0
                        elif fault == 'mode':
                            path.chmod(0o400)
                        else:
                            original = path.stat()
                            path.write_bytes(b'changed')
                            os.utime(path, ns=(original.st_atime_ns,
                                               original.st_mtime_ns-1_000_000_000))
                        with self.assertRaises(AssertionError):
                            scope['group_digest'](stream)
                        with self.assertRaises(AssertionError):
                            scope['verify_group']()

    def test_group_holds_at_most_four_files(self):
        """A fifth distinct inode cannot grow the descriptor allowance."""
        scope = self._digests()
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(5):
                path = Path(tmp)/str(index)
                path.write_bytes(b'content')
                with path.open('rb') as stream:
                    if index < 4:
                        scope['group_digest'](stream)
                    else:
                        with self.assertRaises(AssertionError):
                            scope['group_digest'](stream)

    def test_grouped_crun_binds_wave_maps_before_final_census(self):
        """Check exact group admission, wave operands, timing bounds and failure retention."""
        self.assertEqual(hashlib.sha256(
            runtime.DENSE_STARTUP_400_WASMTIME_NATIVE.encode()).hexdigest(),
            'eb34f66eda45fb03ad30bfa83481539c1488cf04bce666c5f0b5aaec209e5664')
        for arm, small, group, executable, mapping in (
                ('crun-wamr', None, runtime.DENSE_STARTUP_400_WAMR_GROUP,
                 runtime.DENSE_GROUP_WAMR_EXECUTABLE, runtime.DENSE_GROUP_WAMR_PROCESS),
                ('crun-wasmtime', None, runtime.DENSE_STARTUP_400_WASMTIME_GROUP,
                 runtime.DENSE_GROUP_EXECUTABLE, runtime.DENSE_GROUP_WASMTIME_PROCESS),
                ('crun-wasmer', runtime.DENSE_WASMER_BIND_NATIVE,
                 runtime.DENSE_STARTUP_400_WASMER_GROUP, runtime.DENSE_GROUP_WASMER_EXECUTABLE,
                 runtime.DENSE_GROUP_WASMER_PROCESS),
                ('crun-wasmedge', runtime.DENSE_WASMEDGE_BIND_NATIVE,
                 runtime.DENSE_STARTUP_400_WASMEDGE_GROUP, runtime.DENSE_GROUP_WASMEDGE_EXECUTABLE,
                 runtime.DENSE_GROUP_WASMEDGE_PROCESS)):
            with self.subTest(arm=arm):
                self._check_mapped_group(arm, group, executable, mapping)
                if small:
                    self._check_mapped_group(arm, small, executable, mapping, short=True)

    def _check_mapped_group(self, arm, observer, executable, mapping, *, short=False):
        widths = (1, 4, 5, 8) if short else (9, 24)
        census = runtime.DENSE_CACHED_CENSUS if short else runtime.DENSE_GROUP_CENSUS
        for inline in (census, executable, mapping):
            self.assertIn(repr(inline), observer)
            self.assertIn("group_digest(", inline)
            compile(inline, '<grouped-reader>', 'exec')
        if arm == 'crun-wamr':
            self.assertIn("0<info.st_size<=8*1024*1024", mapping)
            self.assertIn(runtime.wamr.PREFIX+'/lib/libiwasm.so', mapping)
            self.assertIn(runtime.wamr.PREFIX+'/bin/crun', executable)
        if arm in ('crun-wasmer', 'crun-wasmedge'):
            size = 42564312 if arm == 'crun-wasmer' else 85256016
            spec = runtime.wamr.check_runtime.crun_spec(arm)
            self.assertIn(f'info.st_size=={size}', mapping)
            self.assertIn(spec['prefix']+'/lib/'+spec['library'], mapping)
            self.assertIn(spec['prefix']+'/bin/crun', executable)
        self.assertEqual(census.count("digest=h.hexdigest()"), 1)
        self.assertNotIn("group_digest", runtime.DENSE_GROUP_RUNTIME)
        budget = "+15;remaining=1024*1024" if short else "+30;remaining=3*1024*1024"
        self.assertIn("deadline=time.monotonic()"+budget, observer)
        self.assertIn("len(q['sandboxes'])<=24", runtime.DENSE_GROUP_RUNTIME)
        self.assertIn("len(q['processes'])<=72", runtime.DENSE_GROUP_RUNTIME)
        stub = """
def external_wave(calls):
    assert 1 <= len(calls) <= 4
    out['records'].extend(calls)
    return [{'info': {'sandboxID': args[-1], 'pid': int(args[-1], 16)}} for args in calls]
def external(args):
    out['records'].append(args)
def observe(program, request):
    kind = {WASMTIME_EXEC: 'exe', WASMTIME_MAP: 'map', READER: 'read', RUNTIME: 'runtime'}
    out['records'].append([kind[program], request])
    if program == WASMTIME_EXEC:
        group_digest(stream)
        if request['pid'] == expired:
            raise FileNotFoundError('expired')
        return {'start_ticks': request['pid']+10}
"""
        tail = observer.index('\ntry:', observer.index('def observe('))
        stub = stub.replace('WASMTIME', arm.removeprefix('crun-').upper())
        program = compile(observer[:tail]+stub+observer[tail:], '<crun-group>', 'exec')

        def observe(width, *, action='bind', route=arm, expired=None, fail_close=False):
            request = {'action': action, 'arm': route, 'pods': [
                {'pod_uid': f'a0000000-0000-0000-0000-{i:012d}', 'pod_name': f'pod-{i}',
                 'container_id': f'{i:064x}'} for i in range(1, width+1)]}
            with tempfile.TemporaryFile() as stream:
                stream.write(b'live executable')
                stream.flush()
                closed = []
                real_close = os.close

                def close(fd):
                    real_close(fd)
                    closed.append(fd)
                    if fail_close:
                        raise OSError('injected close error')

                with patch.object(os, 'close', side_effect=close):
                    result = _run_observer(program, request, expired=expired, stream=stream)
                self.assertEqual(len(closed), 1)
                with self.assertRaises(OSError):
                    os.fstat(closed[0])
                return result

        for width in widths:
            result = observe(width)
            self.assertNotIn('error_type', result)
            self.assertEqual(result['digest_reads'], width)
            rows = result['records']
            self.assertEqual(len(rows), 7*width+3+(width+3)//4)
            self.assertEqual(rows[0], ['crictl', 'info'])
            self.assertEqual(rows[-2][-2:], ['tasks', 'list'])
            self.assertEqual(rows[-1][0], 'runtime')
            self.assertEqual(rows[-1][1]['task_pids'], list(range(1, width+1)))
            for i, first in enumerate(range(1, width+1, 4)):
                end = min(first+4, width+1)
                self.assertEqual(rows[7*(end-1)+1+i], ['map', {'processes': {
                    f'{pid:064x}': {'pid': pid, 'start_ticks': pid+10}
                    for pid in range(first, end)}}])
        failed = observe(widths[0], fail_close=True)
        self.assertEqual(failed['error_type'], 'OSError')
        self.assertNotIn('digest_reads', failed)
        failed = observe(widths[-1], expired=5)
        self.assertNotIn('digest_reads', failed)
        self.assertEqual(failed['error_type'], 'FileNotFoundError')
        self.assertEqual(failed['records'][-1], ['exe', {'action': 'process', 'pid': 5}])
        other = 'crun-wasmtime' if arm == 'crun-wamr' else 'crun-wamr'
        for options in ({'width': widths[0]-1}, {'width': widths[-1]+1},
                        {'width': widths[0], 'action': 'logs'},
                        {'width': widths[0], 'route': other}):
            with self.subTest(options=options), self.assertRaises(AssertionError):
                observe(**options)

    def test_python_route_checks_pins_before_running_the_wrapper_as_the_login_user(self):
        """Keep exact, ordered, bounded probe results even when a step fails."""
        for fault, count in ((None, 4), ('wrapper', 1), ('binary', 2), ('version', 3),
                             ('invalid-utf8', 3), ('stderr', 1), ('nonzero', 1), ('large', 1),
                             ('root', 0), ('extra', 0), ('digest', 0), ('deadline', 0)):
            with self.subTest(fault=fault):
                self._check_python_route(fault, count)

    def _check_python_route(self, fault, count):
        crun = runtime.wamr.check_runtime.crun_spec('crun-python')
        commands = _python_route_commands(crun)
        outputs = (runtime.wamr.check_runtime.WRAPPER_BYTES.replace(
                       runtime.wamr.PREFIX.encode(), crun['prefix'].encode()),
                   (crun['sha256']+'  '+commands[1][-1]+'\n').encode(),
                   ('crun version '+crun['version']+'\ncommit: '+crun['commit']+
                    '\n+WASM:wamr\n').encode(), b'library')
        popen = subprocess.Popen
        calls = []
        request = {'bind_sha256': 'x' * 64 if fault == 'digest' else '1' * 64}
        if fault == 'extra':
            request['commands'] = [['other']]

        def probe(args, **options):
            index = len(calls)
            calls.append(args)
            output = outputs[index]
            if index == {'wrapper': 0, 'binary': 1, 'version': 2}.get(fault):
                output = b'wrong'
            if index == 2 and fault == 'invalid-utf8':
                output += b'\xff'
            code = f'import sys; sys.stdout.buffer.write({output!r})'
            if fault == 'stderr':
                code += '; sys.stderr.write("warning")'
            elif fault == 'nonzero':
                code += '; sys.exit(9)'
            elif fault == 'large':
                code += '; sys.stdout.buffer.write(b"x"*65537)'
            return popen(self.process_args(code), **options)

        program = runtime.CRUN_PYTHON_ROUTE
        if fault == 'deadline':
            program = program.replace('time.monotonic()+15', 'time.monotonic()-1')
        with (patch.object(subprocess, 'Popen', side_effect=probe),
              patch.object(os, 'getuid', return_value=1000),
              patch.object(os, 'geteuid', return_value=0 if fault == 'root' else 1000)):
            response = _run_observer(program, request)
        self.assertEqual(calls, list(commands[:count]))
        records = response['records']
        self.assertEqual([row['argv'] for row in records], [list(cmd) for cmd in calls])
        self.assertEqual('error_type' in response, fault is not None)
        if not fault:
            self.assertEqual(response['bind_sha256'], request['bind_sha256'])
            for row, output in zip(records, outputs, strict=True):
                self.assertEqual(base64.b64decode(row['stdout']), output)
                self.assertEqual((row['stderr'], row['returncode']), ('', 0))
        elif fault == 'large':
            self.assertTrue(records[0]['output_truncated'])
            self.assertEqual(len(base64.b64decode(records[0]['stdout'])),
                             64*1024)
        elif fault == 'stderr':
            self.assertEqual(base64.b64decode(records[0]['stderr']), b'warning')
        elif fault == 'nonzero':
            self.assertEqual(records[0]['returncode'], 9)

    def test_shim_and_crun_python_waves_bind_all_live_generations(self):
        """Check short and grouped observers with exact task, census and log order."""
        for arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge', 'crun-python'):
            for grouped in (False, True):
                with self.subTest(arm=arm, grouped=grouped):
                    self._check_startup_waves(arm, grouped)

    def _check_startup_waves(self, arm, grouped):
        python = arm == 'crun-python'
        if python:
            observer = (_STARTUP_GROUPS[arm] if grouped else runtime.DENSE_CRUN_PYTHON_BIND_NATIVE)
        else:
            observer = (_STARTUP_GROUPS if grouped else _CACHED_BIND)[arm]
            census = (_SHIM_GROUP_CENSUS if grouped else _SHIM_CENSUS)[arm]
            for inline in (census, runtime.DENSE_SHIM_READER):
                compile(inline, '<shim-reader>', 'exec')
                self.assertIn(repr(inline), observer)
                self.assertIn('group_digest(', inline)
        budget = "+30;remaining=3*1024*1024" if grouped else "+15;remaining=1024*1024"
        self.assertIn("deadline=time.monotonic()"+budget, observer)
        stub = """
def external_wave(calls):
    assert 1 <= len(calls) <= 4
    out['records'].extend(calls)
    return [{'info': {'sandboxID': args[-1], 'pid': int(args[-1], 16)+
                      (100 if 'inspectp' in args else 0)}} for args in calls]
def external(args):
    assert not sys.modules['faulthandler'].mock_calls
    out['records'].append(args)
def observe(program, request):
    if request['action']=='log' and q['arm']=='shim-wasmer':
        assert program == START_LOG
    else:
        assert program == (RUNTIME if request['action']=='runtime' else READER)
    out['records'].append(request)
    if request.get('pid') == expired:
        raise FileNotFoundError('expired')
"""
        tail = observer.index('\ntry:', observer.index('def observe('))
        program = compile(observer[:tail]+stub+observer[tail:], '<startup-waves>', 'exec')
        pods = [{'pod_uid': f'a0000000-0000-0000-0000-{i:012d}', 'pod_name': f'pod-{i}',
                 'container_id': f'{i:064x}'} for i in range(1, 26)]
        for width in ((9, 17, 24) if grouped else (1, 4, 5, 8)):
            request = {'action': 'bind', 'arm': arm, 'pods': pods[:width]}
            rows = _run_observer(program, request, expired=-1)['records']
            self.assertEqual(len(rows), 7*width+3)
            before_logs = 0 if python else width
            self.assertEqual(rows[-before_logs-2][-2:], ['tasks', 'list'])
            census = rows[-before_logs-1]
            self.assertEqual(census['arm'], arm)
            self.assertEqual(census['shim_path'], '' if python else
                             runtime.wamr.check_runtime.shim_spec(arm)['path'])
            self.assertEqual(census['task_pids'], list(range(1, width+1)))
            self.assertEqual(census['sandboxes'], [row['container_id'] for row in pods[:width]])
            self.assertEqual([r['pid'] for r in rows if isinstance(r, dict) and 'pid' in r],
                             [pid for i in range(1, width+1) for pid in (i, i+100)])
            actions = [r['action'] for r in rows if isinstance(r, dict)]
            if python:
                self.assertEqual(actions, ['process', 'process', 'log']*width+['runtime'])
            else:
                self.assertEqual(actions, ['process']*(2*width)+['runtime']+['log']*width)
        timer = Mock()
        failed = _run_observer(program, request, expired=5, watchdog=timer)
        self.assertEqual(timer.mock_calls, [])
        self.assertEqual(failed['error_type'], 'FileNotFoundError')
        self.assertNotIn('digest_reads', failed)
        limit = 24 if grouped else 8
        other = 'shim-wasmtime' if arm != 'shim-wasmtime' else 'shim-wasmer'
        for change in ({'action': 'logs'}, {'arm': other}, {'pods': pods[:limit+1]},
                       {'pods': pods[:8] if grouped else []}):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                _run_observer(program, {**request, **change}, expired=-1)

    def test_wasmedge100_limits_digest_sharing_to_bindings(self):
        """Retain the eight-Pod limit and a separate terminal reader for each route."""
        for arm, live, terminal, reads in (
                ('crun-wasmedge', runtime.DENSE_WASMEDGE_BIND_NATIVE,
                 runtime.DENSE_WASMEDGE_NATIVE, 33),
                ('shim-wasmedge', _CACHED_BIND['shim-wasmedge'],
                 runtime.DENSE_SHIM_WASMEDGE_NATIVE, 25)):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.arm, run.count, run.serial = arm, 100, 1
                rows = [pod_reply(run, i) for i in range(9)]
                reply = run.save('command-0001.stdout', b'{"records":[{}]}')
                with patch.object(run, 'command', return_value=reply) as command:
                    run.dense_capture(rows[:8], 'logs')
                    self.assertEqual(command.call_args.args[1][-1], terminal)
                    for digest_reads in (None, float(reads), reads+1):
                        command.return_value = json.dumps({
                            'records': [{}], 'digest_reads': digest_reads}).encode()
                        with self.assertRaisesRegex(ValueError, 'digest'):
                            run.dense_capture(rows[:8], 'bind')
                    command.return_value = json.dumps({
                        'records': [{}], 'digest_reads': reads}).encode()
                    run.dense_capture(rows[:8], 'bind')
                    self.assertEqual(command.call_args.args[1][-1], live)
                    self.assertEqual(command.call_args.kwargs['timeout'], 20)
                    with self.assertRaisesRegex(ValueError, 'outside selected scope'):
                        run.dense_capture(rows, 'bind')

    def test_large_stdout_is_exclusive_to_the_grouped_startup_worker(self):
        """Only the exact grouped worker command gets the larger stdout allowance."""
        group = runtime.DENSE_STARTUP_400_WASMTIME_GROUP
        original = runtime.DENSE_STARTUP_400_WASMTIME_NATIVE
        wamr = runtime.DENSE_STARTUP_400_WAMR_GROUP
        wasmer = runtime.DENSE_STARTUP_400_WASMER_GROUP
        edge = runtime.DENSE_STARTUP_400_WASMEDGE_GROUP
        for count, memory, arm, worker, program, allowed in (
                *((400, False, arm, True, _STARTUP_GROUPS[arm], True)
                  for arm in ('crun-python', 'shim-wasmtime', 'shim-wasmer', 'shim-wasmedge')),
                (400, False, 'shim-wasmer', True, _STARTUP_GROUPS['shim-wasmtime'], False),
                (400, False, 'crun-python', True, runtime.DENSE_CRUN_PYTHON_BIND_NATIVE, False),
                (400, False, 'crun-wasmer', True, wasmer, True),
                (400, False, 'crun-wasmedge', True, edge, True),
                (400, False, 'crun-wasmer', True, edge, False),
                (400, False, 'crun-wasmedge', False, edge, False),
                (400, False, 'crun-wasmedge', True, runtime.DENSE_WASMEDGE_BIND_NATIVE, False),
                (100, False, 'crun-wasmer', True, wasmer, False),
                (400, False, 'crun-wamr', True, wamr, True),
                (400, False, 'crun-wamr', False, wamr, False),
                (400, False, 'crun-wamr', True, runtime.DENSE_STARTUP_400_WAMR_NATIVE, False),
                (400, False, 'crun-wasmtime', True, wamr, False),
                (400, True, 'crun-wamr', True, wamr, False),
                (100, False, 'crun-wamr', True, wamr, False),
                (400, False, 'crun-wasmtime', True, group, True),
                (400, False, 'crun-wasmtime', False, group, False),
                (400, False, 'crun-wasmtime', True, original, False),
                (400, False, 'crun-wamr', True, group, False),
                (400, False, 'runc-python', True, group, False),
                (400, False, 'crun-wasmtime', True, runtime.DENSE_STARTUP_400_PYTHON_GROUP, False),
                (400, True, 'crun-wasmtime', True, group, False),
                (100, False, 'crun-wasmtime', True, group, False)):
            with self.subTest(count=count, memory=memory, arm=arm, worker=worker,
                              group=program in (group, wamr)), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.count, run.memory, run.arm = count, memory, arm
                argv = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', program)
                raw = b'x'*(runtime.NATIVE_STREAM_LIMIT+1) if allowed else b'{}'
                run.binding_session = Mock()
                run.binding_session.capture.return_value = (0, raw, b'')
                with patch.object(runtime.execution, 'capture', return_value=(0, raw, b'')) as ssh:
                    self.assertEqual(run.command(run.worker if worker else run.controller, argv),
                                     raw)
                call = ssh
                if arm == 'shim-wasmer' and allowed:
                    ssh.assert_not_called()
                    call = run.binding_session.capture
                else:
                    run.binding_session.capture.assert_not_called()
                self.assertEqual(call.call_args.kwargs.get('stdout_limit'),
                                 runtime.DENSE_400_LIST_LIMIT if allowed else None)
                if allowed:
                    self.assertEqual(call.call_args.kwargs['stream_limit'],
                                     runtime.NATIVE_STREAM_LIMIT)
                    self.assertGreater(run.native_bytes, len(raw))

    def test_grouped_startup_owner_keeps_terminal_and_memory_bounds(self):
        """Limit the larger envelope to the live startup action."""
        for arm, small, group, terminal in (
                ('crun-wamr', runtime.DENSE_STARTUP_400_WAMR_NATIVE,
                 runtime.DENSE_STARTUP_400_WAMR_GROUP, runtime.DENSE_STARTUP_400_WAMR_NATIVE),
                ('crun-wasmtime', runtime.DENSE_STARTUP_400_WASMTIME_NATIVE,
                 runtime.DENSE_STARTUP_400_WASMTIME_GROUP,
                 runtime.DENSE_STARTUP_400_WASMTIME_NATIVE),
                ('crun-wasmer', runtime.DENSE_WASMER_BIND_NATIVE,
                 runtime.DENSE_STARTUP_400_WASMER_GROUP, runtime.DENSE_WASMER_NATIVE),
                ('crun-wasmedge', runtime.DENSE_WASMEDGE_BIND_NATIVE,
                 runtime.DENSE_STARTUP_400_WASMEDGE_GROUP, runtime.DENSE_WASMEDGE_NATIVE),
                ('crun-python', runtime.DENSE_CRUN_PYTHON_BIND_NATIVE,
                 _STARTUP_GROUPS['crun-python'], runtime.DENSE_CRUN_PYTHON_NATIVE),
                *((arm, _CACHED_BIND[arm], _STARTUP_GROUPS[arm], terminal)
                  for arm, terminal in (('shim-wasmtime', runtime.DENSE_SHIM_WASMTIME_NATIVE),
                                        ('shim-wasmer', runtime.DENSE_SHIM_WASMER_NATIVE),
                                        ('shim-wasmedge', runtime.DENSE_SHIM_WASMEDGE_NATIVE)))):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.arm, run.count = arm, 400
                self._check_group_bounds(run, small, group, terminal)

    def _check_group_bounds(self, run, small, group, terminal):
        rows = [pod_reply(run, index) for index in range(25)]
        run.serial = 1
        reply = run.save('command-0001.stdout', b'{"records":[{}]}')
        with patch.object(run, 'command', return_value=reply) as command:
            for width in (8, 9, 24):
                per_pod = 3 if run.arm.startswith('shim-') else 1 if run.arm == 'crun-python' else 4
                if width > 8 or (small != terminal and run.arm != 'crun-python'):
                    with self.assertRaisesRegex(ValueError, 'digest'):
                        run.dense_capture(rows[:width], 'bind')
                    command.return_value = json.dumps({
                        'records': [{}], 'digest_reads': per_pod*width+1}).encode()
                run.dense_capture(rows[:width], 'bind')
                self.assertEqual(command.call_args.args[1][-1], group if width > 8 else small)
                self.assertEqual(command.call_args.kwargs['timeout'], 35 if width > 8 else 20)
            command.return_value = reply
            run.dense_capture(rows[:8], 'logs')
            self.assertEqual(command.call_args.args[1][-1], terminal)
            command.return_value = json.dumps({'records': [{}]*193}).encode()
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                run.dense_capture(rows[:24], 'bind')
            for width, action, memory in ((25, 'bind', False), (9, 'logs', False),
                                          (9, 'bind', True)):
                run.memory = memory
                with self.assertRaisesRegex(ValueError, 'outside selected scope'):
                    run.dense_capture(rows[:width], action)

    def test_owner_preserves_timed_transport_attempt_with_partial_stdout(self):
        """Keep both timed observers' brackets, raw bytes and transport failure status."""
        for width in (1, 24):
            for failed in (False, True):
                with self.subTest(width=width, failed=failed), tempfile.TemporaryDirectory() as tmp:
                    self._check_owner_capture(run_fixture(Path(tmp)), width, failed)

    def _check_owner_capture(self, run, width, failed):
        run.count = 400
        raw = b'partial' if failed else b'complete'
        expected = {'stream_limit': runtime.NATIVE_STREAM_LIMIT}
        observer = runtime.DENSE_STARTUP_400_TIMED_NATIVE
        if width > 8:
            raw += b'x'*runtime.NATIVE_STREAM_LIMIT
            expected['stdout_limit'] = runtime.DENSE_400_LIST_LIMIT
            observer = runtime.DENSE_STARTUP_400_PYTHON_GROUP
        reply = (runtime.execution.CaptureFailure(TimeoutError('elapsed'), raw, b'')
                 if failed else (0, raw, b''))

        def bind(_rows):
            argv = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', observer)
            run.command(run.worker, argv, payload=b'{}', timeout=35 if width > 8 else 20)

        with (patch.object(run, 'dense_bind', side_effect=bind),
              patch.object(runtime.execution, 'capture', side_effect=[reply]) as capture):
            rows = [pod_reply(run, i) for i in range(width)]
            if failed:
                with self.assertRaises(runtime.execution.CaptureFailure):
                    run.timed_startup_bind(rows, 'command-0032')
            else:
                run.timed_startup_bind(rows, 'command-0032')
        self.assertEqual(capture.call_args.kwargs, expected)
        self.assertEqual(len(run.startup_400_timings), 1)
        timing = run.startup_400_timings[0]
        self.assertEqual(timing['preceding_pod_list'], 'command-0032')
        self.assertEqual(timing['receipt'], 'command-0001')
        self.assertEqual(timing['capture_failure'], failed)
        self.assertEqual(timing['pods'], width)
        entry = json.loads((run.directory/run.artifacts['commands.jsonl']).read_bytes())
        self.assertEqual(entry['receipt'], timing['receipt'])
        self.assertEqual(entry['argv'][-1], observer)
        if failed:
            self.assertIsNone(entry['returncode'])
            self.assertEqual(entry['capture_failure'], 'elapsed')
            self.assertEqual(entry['timeout_seconds'], 35 if width > 8 else 20)
        else:
            self.assertEqual(entry['returncode'], 0)
            self.assertNotIn('capture_failure', entry)
        self.assertEqual((run.directory/run.artifacts['command-0001.stdout']).read_bytes(), raw)
        lifecycle = [timing[key] for key in ('bind_begin_ns', 'capture_begin_ns',
            'capture_end_ns', 'post_capture_receipts_end_ns', 'bind_end_ns')]
        self.assertEqual(lifecycle, sorted(lifecycle))


class WasmerStartupLogTests(unittest.TestCase):
    """Read the real log file with a simulated task census and worker clock."""

    def test_wasmer_deadline_reports_only_a_late_inline_observer(self):
        """Use a real timer in a separate interpreter with inert guest operations."""
        observer = _CACHED_BIND['shim-wasmer']
        tail = observer.index('\ntry:', observer.index('def observe('))
        stub = """
def external_wave(calls):
    return [{'info': {'sandboxID': args[-1], 'pid': 1}} for args in calls]
def external(args):
    global deadline
    if args[-2:] == ['tasks', 'list']:
        deadline = time.monotonic() + 0.3
def observe(program, request):
    if request['action'] == 'runtime' and sys.argv[1] == 'late':
        time.sleep(0.7)
"""
        program = observer[:tail]+stub+observer[tail:]+'\ntime.sleep(0.5)\n'
        request = {'action': 'bind', 'arm': 'shim-wasmer', 'pods': [{
            'pod_uid': 'a0000000-0000-0000-0000-000000000001',
            'pod_name': 'pod-1', 'container_id': 'a'*64,
        }]}
        for mode in ('ok', 'late'):
            with self.subTest(mode=mode):
                child = subprocess.run(
                    [sys.executable, '-I', '-B', '-c', program, mode],
                    input=json.dumps(request).encode(), capture_output=True, check=True, timeout=5,
                )
                result = json.loads(child.stdout)
                if mode == 'ok':
                    self.assertEqual(child.stderr, b'')
                    self.assertNotIn('error_type', result)
                else:
                    self.assertEqual(child.stderr.count(b'Timeout'), 1)
                    self.assertIn(b'in observe', child.stderr)
                    self.assertNotIn(b'\0', child.stderr)
                    self.assertEqual(result['error_type'], 'AssertionError')

    def _wasmer_log_batch(self, width, initial, changes, *, timer=None):
        """Use actual native log reads with a fake clock and inert task census."""
        arm = 'shim-wasmer'
        observer = (_CACHED_BIND if width <= 8 else _STARTUP_GROUPS)[arm]
        tail = observer.index('\ntry:', observer.index('def observe('))
        stub = """
def external_wave(calls):
    return [{'info': {'sandboxID': args[-1], 'pid': int(args[-1], 16)}} for args in calls]
def external(args):
    pass
native = observe
def observe(program, request):
    if request['action'] == 'log':
        native(program, request)
"""
        pods = [{'pod_uid': f'a0000000-0000-0000-0000-{i:012d}', 'pod_name': f'pod-{i}',
                 'container_id': f'{i:064x}'} for i in range(1, width+1)]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            program = observer[:tail]+stub+observer[tail:]
            program = program.replace('/var/log/pods/', str(base)+'/')
            for pod in pods:
                log = base/('default_'+pod['pod_name']+'_'+pod['pod_uid'])/'empty/0.log'
                log.parent.mkdir(parents=True)
                log.write_bytes(initial)
            now = 0
            updates = iter(changes)
            if changes == 'append':
                original = os.pread
                def append(fd, size, offset):
                    current = original(fd, size, offset)
                    log.write_bytes(current+b'late\n')
                    return current
                self.enterContext(patch.object(os, 'pread', side_effect=append))
            def advance(delay):
                nonlocal now
                self.assertGreater(delay, 0)
                now += delay
                self.assertLessEqual(now, 14 if width <= 8 else 29)
                for path in base.glob('*/empty/0.log'):
                    change = next(updates, None)
                    if change == 'rotate':
                        (path.parent/'1.log').touch()
                    elif change == 'replace':
                        path.unlink()
                        path.write_bytes(initial)
                    elif change is not None:
                        path.write_bytes(change)
            with (patch.object(time, 'monotonic', side_effect=lambda: now),
                  patch.object(time, 'time_ns', side_effect=lambda: int(now*1e9)),
                  patch.object(time, 'sleep', side_effect=advance)):
                timer = timer or Mock()
                result = _run_observer(program, {'action': 'bind', 'arm': arm, 'pods': pods},
                                       watchdog=timer)
                self.assertEqual(timer.mock_calls, [
                    unittest.mock.call.dump_traceback_later(15 if width <= 8 else 30, file=2),
                    unittest.mock.call.cancel_dump_traceback_later(),
                ])
        return now, result

    def test_wasmer_watchdog_failure_cannot_qualify_the_binding(self):
        """Retain the scheduling error and skip the dependent reads."""
        timer = Mock()
        timer.dump_traceback_later.side_effect = RuntimeError('timer unavailable')
        elapsed, result = self._wasmer_log_batch(4, b'', [], timer=timer)
        self.assertEqual(elapsed, 0)
        self.assertEqual(result['error_type'], 'RuntimeError')
        self.assertEqual(result['detail'], 'timer unavailable')
        self.assertNotIn('digest_reads', result)

    def test_wasmer_waits_for_two_start_frames_with_one_shared_deadline(self):
        """The census can precede both frames, even in a 21-Pod group."""
        first = b'2026-12-16T21:06:29Z stdout F Hello, World!\n'
        start = first+b'2026-12-16T21:06:29Z stdout F Sleeping for 60 seconds\n'
        for width in (2, 21):
            cutoff = 14 if width <= 8 else 29
            for expected, changes, delay in ((start, [start]*width, .05),
                                             (start, [first]*width+[start]*width, .1),
                                             (first, [first]*width, cutoff), (b'', [], cutoff)):
                with self.subTest(width=width, delay=delay, size=len(expected)):
                    elapsed, result = self._wasmer_log_batch(width, b'', changes)
                    self.assertNotIn('error_type', result)
                    self.assertEqual(len(result['records']), width)
                    self.assertEqual(elapsed, delay)
                    for row in result['records']:
                        self.assertEqual(row['returncode'], 0)
                        log = json.loads(base64.b64decode(row['stdout'], validate=True))
                        self.assertEqual(base64.b64decode(log['data'], validate=True), expected)
                        self.assertEqual(log['wall_ns'], int(delay*1e9))

    def test_wasmer_rechecks_file_after_reading_both_frames(self):
        """Do not accept an obsolete prefix when the final stat already sees growth."""
        start = (b'2026-12-16T21:06:29Z stdout F Hello, World!\n'
                 b'2026-12-16T21:06:29Z stdout F Sleeping for 60 seconds\n')
        _, result = self._wasmer_log_batch(1, start, 'append')
        self.assertEqual(result['error_type'], 'AssertionError')

    def test_wasmer_never_replaces_invalid_or_changed_start_frames(self):
        """A missing start can wait. A broken or exchanged file cannot."""
        first = b'2026-12-16T21:06:29Z stdout F Hello, World!\n'
        for change in ('rotate', 'replace', b'', b'x'*len(first), b'x'*65537):
            with self.subTest(change=str(change)[:24]):
                elapsed, result = self._wasmer_log_batch(1, first, [change])
                self.assertEqual(elapsed, .05)
                self.assertEqual(result['error_type'], 'AssertionError')
        for bad in (first[:-1], first.replace(b' F ', b' P '),
                    first.replace(b'stdout', b'stderr'), first.replace(b'Hello', b'Wrong')):
            elapsed, result = self._wasmer_log_batch(1, bad, [first])
            self.assertEqual(elapsed, 0)
            log = json.loads(base64.b64decode(result['records'][0]['stdout'], validate=True))
            self.assertEqual(base64.b64decode(log['data'], validate=True), bad)
