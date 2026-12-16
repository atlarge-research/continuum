"""Verify the foreground R12 Wasmer binding transport with inert local children."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.wasm_memory import runtime, startup_session as session
from modules.benchmarks.wasm_memory.runtime import _CACHED_BIND, _STARTUP_GROUPS
from modules.benchmarks.wasm_memory.startup_session import _exchange
from tests.unit.test_wasm_memory_runtime import UID, binding_fixture, job_reply, pod_reply

ARM = 'shim-wasmer'
PREFIX = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c')
PROGRAMS = (_CACHED_BIND[ARM], _STARTUP_GROUPS[ARM])


def request(width):
    """Use unique names, UIDs and full container IDs on the wire."""
    return canonical_json({'action': 'bind', 'arm': ARM, 'pods': [
        {'pod_uid': f'{index:08x}'+UID[8:], 'pod_name': f'r12-{index}',
         'container_id': f'{index:064x}'} for index in range(width)]})


class WasmerSessionTests(unittest.TestCase):
    """Ensure scoped sessions cannot silently revert to another SSH login."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.run_state = binding_fixture(Path(root), ARM, 400, False)

    def test_missing_session_never_opens_another_login(self):
        """A lost channel must fail before another worker login can start."""
        run = self.run_state
        for width in (1, 24):
            with (self.subTest(width=width),
                  patch.object(runtime.execution, 'capture', return_value=(0, b'{}', b'')) as ssh,
                  self.assertRaisesRegex(ValueError, 'binding session')):
                run.command(run.worker, (*PREFIX, PROGRAMS[width > 8]), payload=request(width))
            ssh.assert_not_called()

    def local_driver(self, programs):
        """Swap only the boot file and sudo prefix for an isolated Python subprocess."""
        source = session.driver(programs)
        declaration = 'prefix = '+repr(PREFIX)
        self.assertTrue(source.startswith(declaration+'\n'))
        local = (sys.executable, '-I', '-B', '-c')
        return (f'import io\nopen = lambda *_a, **_kw: io.StringIO({UID!r})\n'
                f'prefix = {local!r}'+source[len(declaration):])

    def serve(self, programs, callback):
        """Run the driver protocol locally without reaching SSH, sudo or the real observers."""
        run = self.run_state
        launch = subprocess.Popen

        def local(argv, **kwargs):
            self.assertEqual(argv, run.ssh_argv(run.worker,
                (*session.PYTHON, session.driver(programs))))
            self.assertEqual(kwargs['env'], {})
            return launch([sys.executable, '-I', '-B', '-c',
                           self.local_driver(programs)], **kwargs)

        with (patch.object(subprocess, 'Popen', side_effect=local) as ssh,
              patch.object(runtime, 'WASMER_BINDINGS', programs),
              patch.object(run, 'execute', side_effect=callback),
              patch.object(runtime.execution, 'capture', side_effect=AssertionError)):
            session.execute(run, programs)
        ssh.assert_called_once()
        self.assertIsNone(run.binding_session)

    def receipt(self):
        """Read the separately charged physical session evidence."""
        path = self.run_state.directory/'benchmark'/session.ROLE
        return json.loads(path.read_bytes())

    def test_pinned_ssh_fits_one_argument_and_embeds_only_fixed_observers(self):
        """Check the actual shell quoting and Linux single-argument ceiling."""
        run = self.run_state
        source = session.driver(PROGRAMS)
        compile(source, '<binding driver>', 'exec')
        argv = run.ssh_argv(run.worker, (*session.PYTHON, source))
        self.assertEqual(argv[:-1], ['/usr/bin/ssh',
            *runtime.scoped_ssh_options(run.deployment.known_hosts), '-T', '-i',
            str(run.deployment.ssh_key), '--', runtime.guest_login_name('worker')+'@192.0.2.2'])
        self.assertEqual(shlex.split(argv[-1]), [*session.PYTHON, source])
        self.assertLess(len(argv[-1].encode()), 131072)
        self.assertEqual(runtime.WASMER_BINDINGS, PROGRAMS)

    def test_one_session_charges_exact_short_and_grouped_commands(self):
        """Account for every request, reply, status and byte across both observer sizes."""
        programs = tuple('import sys; sys.stdout.buffer.write('+repr(tag)+
                         '+sys.stdin.buffer.read())' for tag in (b'short', b'grouped'))
        run = self.run_state
        widths = [1, 8, 9]+[24]*15+[22]

        def execute():
            observer = run.binding_session
            observer.start()
            for width in widths:
                i = width > 8
                out = run.command(run.worker, (*PREFIX, programs[i]), payload=request(width))
                self.assertEqual(out, (b'grouped' if i else b'short')+request(width))
            observer.finish()
            self.assertEqual(observer.child.poll(), 0)
            with self.assertRaises(ValueError):
                observer.capture((*PREFIX, programs[0]), request(1), 1, stream_limit=1024)

        self.serve(programs, execute)
        record = self.receipt()
        self.assertEqual(record['driver_sha256'],
                         hashlib.sha256(session.driver(programs).encode()).hexdigest())
        self.assertTrue(record['ready'] and record['closed'])
        self.assertEqual(record['ssh_returncode'], 0)
        self.assertEqual((record['worker_vm_id'], record['boot_id']), (2, UID))
        root = run.directory/'benchmark'
        self.assertEqual(run.native_bytes, sum(p.stat().st_size for p in root.iterdir()))
        ledger = map(json.loads, (root/'commands.jsonl').read_bytes().splitlines())
        for width, row, command in zip(widths, record['commands'], ledger, strict=True):
            name = command['receipt']
            self.assertEqual(command['returncode'], 0)
            self.assertEqual(command['argv'], [*PREFIX, programs[width > 8]])
            self.assertEqual((root/(name+'.stdin')).read_bytes(), request(width))
            self.assertEqual(row, {'receipt': name, 'returncode': 0,
                'binding_sha256': hashlib.sha256(
                    command['argv'][-1].encode()+b'\0'+request(width)).hexdigest(),
                'stdout_sha256': hashlib.sha256((root/(name+'.stdout')).read_bytes()).hexdigest(),
                'stderr_sha256': hashlib.sha256(b'').hexdigest()})

    def test_driver_rejects_unknown_oversized_and_noncanonical_requests_before_child(self):
        """The guest independently enforces the request envelope before invoking sudo."""
        programs = ("print('unwanted')",)*2
        driver = self.local_driver(programs)
        valid = request(1)
        for data in (request(0), request(25), valid.replace(b'bind', b'logs'),
                     valid.replace(b'shim-wasmer', b'shim-wasmtime'),
                     b'{"argv":[],'+valid[1:], b'{"arm":"shim-wasmer",'+valid[1:],
                     b' '*16384+valid, b'not-json'):
            with self.subTest(data=data[:30]):
                result = subprocess.run([sys.executable, '-I', '-B', '-c', driver],
                    input=data+b'\n', capture_output=True, check=False, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, f'\0{UID} 0 0 ready 0\n'.encode())

    def test_owner_refuses_mismatched_program_and_incomplete_close(self):
        """Do not send a command for the wrong width or accept a short census."""
        observer = session.Session(self.run_state, PROGRAMS)
        observer.record['ready'] = True
        for program, query in ((PROGRAMS[0], request(9)), (PROGRAMS[1], request(8)),
                               ('unapproved', request(1)), (PROGRAMS[1], request(25)),
                               (PROGRAMS[0], request(1)+b'\n'+request(1))):
            with self.assertRaises(ValueError):
                observer.capture((*PREFIX, program), query, 1, stream_limit=1024)
        self.assertFalse(observer.record['commands'])
        with self.assertRaisesRegex(ValueError, 'incomplete binding'):
            observer.finish()

    def test_typed_child_status_and_stderr_are_retained_before_failure(self):
        """A complete exchange can still represent a failed native command."""
        run = self.run_state
        for code in (0, 3):
            program = f"import sys; print('warning', file=sys.stderr); sys.exit({code})"

            def execute(program=program):
                run.binding_session.start()
                run.command(run.worker, (*PREFIX, program), payload=request(1))

            with self.assertRaisesRegex(ValueError, 'native command failed|unexpected native'):
                self.serve((program, program), execute)
            self.assertEqual(self.receipt()['commands'][0]['returncode'], code)
            self.assertFalse(self.receipt()['closed'])
            root = run.directory/'benchmark'
            self.assertEqual((root/f'command-{run.serial:04d}.stderr').read_bytes(), b'warning\n')
            run.artifacts.pop(session.ROLE)

    def exchange(self, script, *, final=False, size=32, request_bytes=b'', seconds=3):
        """Keep the channels open unless this test exercises EOF."""
        source = "import os, sys, time\nos.write(1, b'!')\n"+script
        if not final:
            source += "\nsys.stdin.buffer.read()"
        with subprocess.Popen([sys.executable, '-I', '-B', '-c', source],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0) as child:
            try:
                self.assertEqual(os.read(child.stdout.fileno(), 1), b'!')
                os.set_blocking(child.stdin.fileno(), False)
                return _exchange(child, time.monotonic()+seconds, 'pin',
                                 request=request_bytes, limits=(size, 10), final=final)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_fragmented_markers_and_output_caps(self):
        """Exact-cap outputs pass, and oversized streams retain at most the allowed prefix."""
        for size in (runtime.NATIVE_STREAM_LIMIT, runtime.DENSE_400_LIST_LIMIT):
            with self.subTest(size=size):
                code, out, err = self.exchange(f"os.write(1, b'x'*{size}+b'\\0pi')\n"
                    "os.write(2, b'y'*10+b'\\0pin 0\\n')\nos.write(1, b'n 0\\n')", size=size)
                self.assertEqual((code, len(out), err), (0, size, b'y'*10))
        for fd, limit in ((1, 32), (2, 10)):
            with self.assertRaises(runtime.execution.CaptureFailure) as raised:
                self.exchange(f"os.write({fd}, b'x'*{limit+1})")
            error = raised.exception
            self.assertEqual(error.stdout if fd == 1 else error.stderr, b'x'*limit)

    def test_corrupt_mismatched_trailing_or_missing_footers(self):
        """Require exact, paired stream boundaries and a canonical integer exit status."""
        valid = b'\0pin 0\n'
        for tail in (b'\0stale 0\n', valid+valid, b'\0pin false\n', b'\0pin 1\n',
                     b'\0pin 00\n', b'\0'+b'x'*160+b'\n', valid+b'trailing', b''):
            with (self.subTest(tail=tail),
                  self.assertRaises(runtime.execution.CaptureFailure) as raised):
                self.exchange(f"os.write(1, b'partial'+{tail!r})\nos.write(2, {valid!r})",
                              final=True)
            self.assertEqual(raised.exception.stdout, b'partial')

    def test_timeout_preserves_partial_streams_and_blocked_writes_expire(self):
        """One absolute deadline includes both sending the request and receiving replies."""
        for request_bytes in (b'', b'x'*(1024*1024)):
            script = 'time.sleep(10)' if request_bytes else (
                r"os.write(1, b'partial\0pi'); os.write(2, b'error'); time.sleep(10)")
            with self.assertRaises(runtime.execution.CaptureFailure) as raised:
                self.exchange(script, request_bytes=request_bytes, seconds=.15)
            self.assertIsInstance(raised.exception.__cause__, TimeoutError)
            if not request_bytes:
                self.assertEqual(raised.exception.stdout, b'partial')
                self.assertEqual(raised.exception.stderr, b'error')

    def test_final_acknowledgement_does_not_replace_ssh_exit(self):
        """An acknowledged stop still needs a clean physical exit."""
        run = self.run_state
        child = Mock()
        child.wait.return_value = 5
        observer = session.Session(run, PROGRAMS)
        observer.child = child
        observer.record['ready'] = True
        observer.total = 400
        with (patch.object(session, '_exchange', return_value=(0, b'', b'')) as receive,
              self.assertRaisesRegex(ValueError, 'SSH exited unsuccessfully')):
            observer.finish()
        child.stdin.close.assert_called_once()
        self.assertTrue(receive.call_args.kwargs['final'])
        self.assertFalse(observer.record['closed'])
        self.assertEqual(observer.record['ssh_returncode'], 5)

    def test_interruption_while_opening_reaps_child_and_preserves_primary(self):
        """Opening precedes Job creation and must have its own cleanup path."""
        run = self.run_state
        primary = KeyboardInterrupt('cancel')
        child = Mock()
        child.poll.return_value = None
        child.wait.return_value = -9

        def open_before_submission():
            run.binding_session.start()

        with (patch.object(run, 'execute', side_effect=open_before_submission),
              patch.object(subprocess, 'Popen', return_value=child),
              patch.object(os, 'set_blocking'),
              patch.object(session, '_exchange', side_effect=primary),
              patch.object(run, 'save', side_effect=OSError('full')),
              self.assertRaises(KeyboardInterrupt) as raised):
            session.execute(run, PROGRAMS)
        self.assertIs(raised.exception, primary)
        self.assertEqual(getattr(primary, '__notes__', []), ['binding session finalizer: OSError'])
        self.assertIsNone(run.binding_session)
        child.kill.assert_called_once()
        child.wait.assert_called_once_with(timeout=5)
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close.assert_called_once()

    def test_only_selected_case_requires_a_session_even_when_admission_fails(self):
        """Evidence requirements depend on the resolved case even if no process starts."""
        for count, arm, mode in ((400, ARM, 'startup'), (100, ARM, 'startup'),
                                 (400, ARM, 'memory'), (400, 'crun-wasmer', 'startup')):
            experiment = Mock()
            experiment.benchmark.config = {
                **runtime.OPTIONS, 'arm': arm, 'pods': count, 'pass': mode}
            with (self.subTest(arm=arm, count=count, mode=mode),
                  patch.object(runtime, 'planned_scope', side_effect=ValueError),
                  patch.object(session, 'execute') as start,
                  self.assertRaises(runtime.execution.BenchmarkFailure) as held):
                runtime.run_benchmark(experiment, None, None, None, (), None,
                                      self.run_state.directory)
            start.assert_not_called()
            roles = held.exception.evidence.expected_artifact_roles
            self.assertEqual(session.ROLE in roles, (count, arm, mode) == (400, ARM, 'startup'))

    def test_session_opens_before_submission_closes_before_terminal_read(self):
        """Verify the observer lifetime against the actual API polling loop."""
        run = self.run_state
        run.binding_session = Mock()
        created = job_reply(run)
        rows = [pod_reply(run, index) for index in range(400)]
        for row in rows:
            state = row['status']['containerStatuses'][0]['state']['running']
            state['startedAt'] = '2026-01-02T03:04:05Z'
        steps = []

        def kube(*args, **_kwargs):
            if args[0] == 'get':
                return b'{"items":[]}'
            run.binding_session.start.assert_called_once()
            steps.append('submit')
            return canonical_json(created)

        def bind(batch):
            for row in batch:
                run.cri[row['metadata']['uid']] = {}

        def snapshot():
            if not run.cri:
                return rows
            run.binding_session.finish.assert_called_once()
            steps.append('terminal')
            raise ValueError('end at terminal')

        with (patch.object(run, 'dense_capacity'),
              patch.object(run, 'get_job', side_effect=[
                  None, created, {**created, 'status': {'succeeded': 400}}]),
              patch.object(run, 'kube', side_effect=kube),
              patch.object(run, 'pods', side_effect=snapshot),
              patch.object(run, 'dense_bind', side_effect=bind),
              patch.object(runtime.time, 'sleep'),
              self.assertRaisesRegex(ValueError, 'end at terminal')):
            run.execute()
        self.assertEqual(steps, ['submit', 'terminal'])
        self.assertEqual(len(run.cri), 400)

    def test_interrupted_binding_retains_raw_prefixes_and_ledger(self):
        """Transport interruption leaves the original failure and both bounded prefixes."""
        run = self.run_state
        run.binding_session = observer = session.Session(run, PROGRAMS)
        observer.record['ready'] = True
        observer.child = Mock()
        signal = KeyboardInterrupt()
        raw = request(1)
        events = [(Mock(data=i, fd=i), 0) for i in (2, 1, 0, 1)]
        with (patch.object(session.selectors, 'DefaultSelector') as selector,
              patch.object(os, 'write', return_value=len(raw)+1),
              patch.object(os, 'read', side_effect=[b'problem', b'bytes', signal]),
              self.assertRaises(KeyboardInterrupt) as raised):
            selector.return_value.__enter__.return_value.select.side_effect = [[], events]
            run.command(run.worker, (*PREFIX, PROGRAMS[0]), payload=raw, timeout=20)
        self.assertIs(raised.exception, signal)
        root = run.directory/'benchmark'
        row = json.loads((root/'commands.jsonl').read_bytes())
        self.assertIsNone(row['returncode'])
        self.assertEqual(row['capture_failure'], 'KeyboardInterrupt')
        self.assertEqual(row['timeout_seconds'], 20)
        self.assertEqual((root/'command-0001.stdout').read_bytes(), b'bytes')
        self.assertEqual((root/'command-0001.stderr').read_bytes(), b'problem')

    def test_failed_signal_reap_and_close_do_not_skip_sibling_cleanup(self):
        """All finalizers get a chance even when several independent operations fail."""
        run = self.run_state
        child = Mock()
        child.poll.return_value = None
        child.kill.side_effect = OSError('kill')
        order = []

        def fail_close():
            order.append('stdin')
            raise OSError('close')

        child.stdin.close.side_effect = fail_close

        def wait(timeout):
            order.append('wait')
            raise subprocess.TimeoutExpired(['/private/ssh'], timeout)

        child.wait.side_effect = wait
        child.stderr.close.side_effect = lambda: order.append('close')
        primary = ValueError('primary')

        def fail():
            run.binding_session.child = child
            raise primary

        with (patch.object(run, 'execute', side_effect=fail),
              self.assertRaises(ValueError) as raised):
            session.execute(run, PROGRAMS)
        self.assertIs(raised.exception, primary)
        self.assertFalse(self.receipt()['closed'])
        self.assertEqual(order, ['stdin', 'close', 'wait'])
        child.wait.assert_called_once_with(timeout=5)
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close.assert_called_once()
