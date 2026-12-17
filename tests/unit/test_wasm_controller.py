"""R12 controller ownership, capture, completion, diagnostics and cleanup."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel
# pylint: disable=too-many-public-methods
# Loop-local native fixture peers are consumed synchronously inside each subtest.
# pylint: disable=cell-var-from-loop
import base64
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from modules.benchmarks.execution import BenchmarkFailure
from modules.benchmarks.result_bundle import load_result_bundle
from tests.unit.wasm_memory_fixtures import (
    PIN, REF, TOKEN, UID, WasmRuntimeCase, binding_fixture, job_reply, pod_reply, prepared,
    run_fixture,
)


def failed_native_replies(run, pod):
    """Exact failed attempt metadata and independently UID-bound raw CRI log bytes."""
    uid = pod['metadata']['uid']
    path = '/var/log/pods/default_'+pod['metadata']['name']+'_'+uid+'/empty/0.log'
    cid = pod['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
    inspect = {'status': {'id': cid, 'metadata': {'name': 'empty', 'attempt': 0},
        'state': 'CONTAINER_EXITED', 'imageRef': run.config_digest, 'logPath': path,
        'labels': {'io.kubernetes.pod.uid': uid, 'io.kubernetes.pod.namespace': 'default'}}}
    raw = b'2026-11-24T00:00:00Z stderr F original runtime failure\n'
    log = {'boot_id': UID, 'path': path, 'bytes': len(raw),
           'sha256': hashlib.sha256(raw).hexdigest(), 'data': base64.b64encode(raw).decode()}
    return json.dumps(inspect).encode(), json.dumps(log).encode(), raw


class WasmControllerTests(WasmRuntimeCase):
    def test_success_requires_a_guarded_delete_before_absence(self):
        for count in (10, 100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), uid=UID, count=count, attempted=True)
                with (patch.object(run, 'get_job', return_value=None),
                      patch.object(run, 'kube') as delete):
                    with self.assertRaisesRegex(ValueError, 'Job disappeared'):
                        run.cleanup(require_delete=True)
                    self.assertNotIn('cleanup.json', run.artifacts)
                    delete.assert_not_called()

    def test_first_container_id_is_stable_while_waiting_for_other_pods(self):
        for memory, count in ((False, 10), (True, 10), (True, 100)):
            with (self.subTest(memory=memory, count=count),
                  tempfile.TemporaryDirectory() as temporary):
                run = replace(run_fixture(Path(temporary)), memory=memory, uid=UID, count=count)
                running = pod_reply(run)
                pending = pod_reply(run, 1, phase='Pending')
                run.check_pods([running, pending])
                other = deepcopy(running)
                other['status']['containerStatuses'][0]['containerID'] = 'containerd://'+'f'*64
                for first in (other, pod_reply(run, phase='Pending')):
                    with self.assertRaises(ValueError):
                        run.check_pods([first, pod_reply(run, 1)])
                ran = pod_reply(run, 1, phase='Succeeded')
                ran['status']['phase'] = 'Pending'
                with self.assertRaises(ValueError):
                    run.check_pods([running, ran])
                restarted = pod_reply(run, 1)
                restarted['status']['containerStatuses'][0]['lastState'] = {'terminated': {}}
                with self.assertRaises(ValueError):
                    run.check_pods([running, restarted])
                run.check_pods([running, pod_reply(run, 1)])

    def test_job_status_rejects_invalid_counts_failed_conditions_and_early_success(self):
        for memory in (False, True):
            with tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), memory=memory)
                record = job_reply(run)
                for state in ({'succeeded': 1}, {'succeeded': 0.0}, {'failed': False},
                              {'failed': 0.0}, {'active': False}, {'active': 10.0},
                              {'conditions': [{'type': 'Failed', 'status': True}]},
                              {'conditions': [{'type': 'FailureTarget', 'status': 'True'}]},
                              {'conditions': [{'type': 'Complete', 'status': 'True'}]}):
                    record['status'] = state
                    with self.subTest(memory=memory, state=state), self.assertRaises(ValueError):
                        if memory:
                            with patch.object(run, 'get_job', return_value=record):
                                run.memory_job()
                        else:
                            run.job_completions(record)

    def test_cleanup_rejects_mismatched_deletion_even_if_job_then_disappears(self):
        for count in (10, 100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), uid=UID, count=count, attempted=True)
                bad = json.dumps({'kind': 'Job', 'metadata': {'uid': 'other'}}).encode()
                with patch.object(run, 'get_job', side_effect=[job_reply(run), None, None]), \
                        patch.object(run, 'kube', return_value=bad) as delete, \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'command', side_effect=[
                            b'{"items":[]}', b'{"containers":[]}']):
                    with self.assertRaisesRegex(ValueError, 'deletion UID'):
                        run.cleanup()
                    self.assertNotIn('cleanup.json', run.artifacts)
                    if count == 10:
                        with self.assertRaisesRegex(ValueError, 'initial binding incomplete'):
                            run.cleanup()
                        self.assertNotIn('cleanup.json', run.artifacts)
                    else:
                        run.cleanup()
                        self.assertIn('cleanup.json', run.artifacts)
                    delete.assert_called_once()

    def test_cleanup_requires_real_inventory_lists_and_no_extra_attempts(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), uid=UID)
            run.pod_uids = {f'pod-{n}': f'uid-{n}' for n in range(run.count)}
            extra = pod_reply(run)
            with self.assertRaisesRegex(ValueError, 'additional Pod'):
                run.check_pods([extra], deleting=True)
            self.assertNotIn(extra['metadata']['name'], run.pod_uids)
            for raw in (b'{"items":{}}', b'{"items":""}', b'{"items":false}', b'{"items":null}'):
                with self.subTest(raw=raw), patch.object(run, 'command', return_value=raw):
                    with self.assertRaisesRegex(ValueError, 'sandbox inventory'):
                        run._worker_sandboxes()
                    with self.assertRaisesRegex(ValueError, 'unexpected Pod'):
                        run.pods(deleting=True)
                    with patch.object(run, 'get_job', return_value=None), \
                            self.assertRaisesRegex(ValueError, 'preexisting labelled'):
                        run.execute()
                    self.assertFalse(run.attempted)

    def test_cleanup_accepts_only_consistent_ordered_live_pid_subsets(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.nodes = {2: {'boot_id': UID}}
            query = json.dumps({'action': 'gone', 'processes': [
                {'pid': pid, 'start_ticks': 100+pid} for pid in (1, 2, 2, 3)]}).encode()
            for absent, alive, expected in (
                    (True, [], True), (False, [1, 2, 2], False), (False, [2, 3], False),
                    (True, [3], None), (False, [], None), (1, [], None), (True, {}, None),
                    (False, [True], None), (False, [1.0], None), (False, [2, 2, 2], None),
                    (False, [3, 1], None), (False, [4], None)):
                reply = json.dumps({'boot_id': UID, 'absent': absent, 'alive': alive}).encode()
                with self.subTest(reply=reply), patch.object(run, 'command', return_value=reply):
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, 'process absence'):
                            run._processes_gone(query, grouped=True)
                    else:
                        self.assertIs(run._processes_gone(query), expected)

    def test_cleanup_uses_uid_precondition_and_waits_for_all_owned_sandboxes(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid, run.attempted = UID, True
            run.proof, _ = self._bind_ten('runc-python')
            run.cri = run.proof['pods']
            run.pod_uids = {f'pod-{n}': uid for n, uid in enumerate(run.cri)}
            run.nodes = {run.worker.vm_id: {'boot_id': UID}}
            seen = []
            reply = {'kind': 'Status', 'status': 'Success', 'details': {'uid': UID}}
            def command(_guest, argv, **_kwargs):
                seen.append(argv)
                if argv[2:4] == ('crictl', 'ps'):
                    return b'{"containers":[]}'
                if argv[2:4] == ('crictl', 'pods'):
                    late = {'id': 'a'*64, 'metadata': {
                        'namespace': 'default', 'name': run.name+'-other'}}
                    owned = {'id': 'a'*64, 'metadata': {'uid': next(iter(run.cri))}}
                    return json.dumps({'items': ([owned], [late], [])[len(seen)-1]}).encode()
                return json.dumps({'boot_id': UID, 'absent': True, 'alive': []}).encode()
            with patch.object(runtime._Run, 'get_job', side_effect=[job_reply(run), *[None]*3]), \
                    patch.object(runtime._Run, 'pods', return_value=[]), \
                    patch.object(runtime._Run, 'kube',
                                 return_value=json.dumps(reply).encode()) as delete, \
                    patch.object(runtime._Run, 'command', side_effect=command), \
                    patch.object(runtime.time, 'sleep'):
                run.cleanup()
            self.assertEqual(len(seen), 5)
            self.assertEqual(seen[-2][2:4], ('crictl', 'ps'))
            self.assertEqual(json.loads(delete.call_args.kwargs['payload'])['preconditions'],
                             {'uid': UID})
            self.assertIn('cleanup.json', run.artifacts)

    def test_shim_cleanup_counts_shared_sandbox_daemon_once(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.arm, run.uid, run.attempted = 'shim-wasmtime', UID, True
            run.nodes = {2: {'boot_id': UID}}
            run.proof, _ = self._bind_ten(run.arm)
            run.cri = run.proof['pods']
            run.pod_uids = {f'pod-{n}': uid for n, uid in enumerate(run.cri)}
            def command(_guest, argv, *, payload=None, **_kwargs):
                if argv[2:4] == ('crictl', 'pods'):
                    return b'{"items":[]}'
                if argv[2:4] == ('crictl', 'ps'):
                    return b'{"containers":[]}'
                request = json.loads(payload)
                self.assertEqual(request['processes'], [
                    {'pid': base+i, 'start_ticks': ticks+i}
                    for base, ticks in ((1000, 10), (2000, 20)) for i in range(10)])
                return json.dumps({'boot_id': UID, 'absent': True, 'alive': []}).encode()
            with patch.object(runtime._Run, 'get_job', return_value=None), \
                    patch.object(runtime._Run, 'pods', return_value=[]), \
                    patch.object(runtime._Run, 'command', side_effect=command):
                run.cleanup()
            self.assertIn('cleanup.json', run.artifacts)

    def test_primary_failure_and_cleanup_uncertainty_are_independent(self):
        from modules.benchmarks.wasm_memory import runtime
        timeout = subprocess.TimeoutExpired(['ssh', '-i', '/private/owner-key'], 35)
        for primary, detail in (
            (RuntimeError('lost create reply'), 'lost create reply'),
            (runtime.execution.CaptureFailure(timeout, b'', b''),
             'Scoped benchmark command timed out'),
        ):
            with self.subTest(primary=primary):
                self._unconfirmed_create(primary, detail)

    def test_interrupted_clock_write_preserves_failed_creation_and_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        primary = RuntimeError('lost create reply')
        with patch.object(runtime.startup_clock.Capture, 'save', side_effect=KeyboardInterrupt):
            self._unconfirmed_create(primary, 'lost create reply')
        self.assertIn('KeyboardInterrupt', str(getattr(primary, '__notes__', ())))

    def _unconfirmed_create(self, primary, detail):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock = prepared(root)
            run = run_fixture(root)
            (run.directory/'benchmark').rmdir()
            image = SimpleNamespace(immutable_ref=REF, identity=SimpleNamespace(
                config_digest=PIN['config_digest'],
                manifest_digest=PIN['source_ref'].split('@')[1]))
            def execute():
                run.attempted = True
                raise primary
            with patch.object(runtime.shared, '_bound_images', return_value=(
                    {1: run.controller, 2: run.worker}, {'worker': (None, image)})), \
                    patch.object(runtime, '_Run', return_value=run), \
                    patch.object(run, 'node_identities'), patch.object(run, 'snapshot'), \
                    patch.object(run, 'command', return_value=b'{"status":{"id":"native"}}'), \
                    patch.object(runtime, 'check_cri_image'), \
                    patch.object(run, 'execute', side_effect=execute), \
                    self.assertRaises(BenchmarkFailure) as caught:
                runtime.run_benchmark(lock.experiment, lock.plan, None, None,
                                      (), None, run.directory)
            self.assertIs(caught.exception.__cause__, primary)
            self.assertEqual(caught.exception.evidence.detail, detail)
            self.assertEqual(caught.exception.evidence.cleanup, 'failed')
            self.assertIn('Unconfirmed create', caught.exception.evidence.cleanup_detail)
            self.assertEqual(caught.exception.evidence.metrics, {'runtime.bound_sandboxes': 0.0})

    def test_normal_completion_publishes_portable_counts_without_timing_metrics(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock = prepared(root)
            run = run_fixture(root)
            (run.directory/'benchmark').rmdir()
            declaration = lock.plan.phases[-1].images[0]
            image = SimpleNamespace(immutable_ref=REF, identity=SimpleNamespace(
                config_digest=PIN['config_digest'],
                manifest_digest=PIN['source_ref'].partition('@')[2]))
            events = []
            def command(_guest, argv, **_kwargs):
                events.append(argv[3])
                if 'commands.jsonl' not in run.artifacts:
                    run.save('commands.jsonl', b'{}\n')
                return json.dumps({'status': {'id': PIN['config_digest'],
                                              'repoDigests': [REF]}}).encode()
            def snapshot(phase):
                events.append(phase)
                run.save(phase+'.json', b'{"synthetic":true}\n')
            def execute():
                events.append('execute')
                snapshot('loaded')
                run.completed = 10
                run.cri = {str(index): {} for index in range(10)}
                for role in ('running.json', 'runtime-proof.json', 'completed.json',
                             'submission.json'):
                    run.save(role, b'{"synthetic":true}\n')
            def cleanup(*, require_delete=False):
                self.assertTrue(require_delete)
                events.append('cleanup')
                run.save('cleanup.json', b'{"synthetic":true}\n')
            with patch.object(runtime.shared, '_bound_images', return_value=(
                    {1: run.controller, 2: run.worker}, {'worker': (declaration, image)})), \
                    patch.object(runtime, '_Run', return_value=run), \
                    patch.object(run, 'node_identities'), \
                    patch.object(run, 'snapshot', side_effect=snapshot), \
                    patch.object(run, 'command', side_effect=command), \
                    patch.object(run, 'execute', side_effect=execute), \
                    patch.object(run, 'cleanup', side_effect=cleanup):
                evidence = runtime.run_benchmark(lock.experiment, lock.plan, None, None,
                                                 (), None, run.directory)
            self.assertEqual(events,
                             ['pull', 'inspecti', 'baseline', 'execute', 'loaded', 'cleanup'])
            (run.directory/'experiment_lock.json').write_bytes(lock.serialized)
            completion = SimpleNamespace(primary_failure=None, benchmark=evidence,
                directory=run.directory, phase_completed='benchmark', cleanup='verified',
                teardown_failure=None, delete_requested=True, run_id=TOKEN,
                lock_sha256=hashlib.sha256(lock.serialized).hexdigest())
            runtime.finalize_result(completion)
            bundle = load_result_bundle(run.directory)
            result = json.loads((run.directory/'result.json').read_bytes())
            self.assertTrue(result['acceptance']['passed'])
            self.assertEqual(result['counts']['applications.completed'], 10)
            self.assertEqual(result['metrics'], {'runtime.bound_sandboxes': 10.0})
            self.assertFalse(any('seconds' in key for key in result['metrics']))
            self.assertTrue(bundle)
            self.assertIn('startup-clock.json', result['expected_artifact_roles'])
            clock = json.loads((run.directory/'benchmark/startup-clock.json').read_bytes())
            self.assertTrue(clock['errors'])
            self.assertIsNone(clock['observer'])
            qualification = json.loads((run.directory/'benchmark/qualification.json').read_bytes())
            self.assertFalse(qualification['scientific_qualified'])
            self.assertFalse(qualification['memory_window_qualified'])

    def test_fixed_native_process_exit_check_uses_start_ticks_not_pid_reuse(self):
        from modules.benchmarks.wasm_memory import runtime
        raw = Path('/proc/self/stat').read_bytes()
        ticks = int(raw[raw.rfind(b')')+2:].split()[19])
        for expected, absent in ((ticks, False), (ticks+1, True)):
            status, output, error = runtime.execution.capture(
                [sys.executable, '-I', '-B', '-c', runtime.NATIVE],
                json.dumps({'action': 'gone', 'processes': [
                    {'pid': os.getpid(), 'start_ticks': expected}]}).encode(), 5)
            self.assertEqual((status, error), (0, b''))
            self.assertEqual(json.loads(output)['absent'], absent)

    def test_running_phase_can_lag_only_an_already_bound_clean_termination(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            active = pod_reply(run)
            done = pod_reply(run, phase='Succeeded')
            transitional = deepcopy(done)
            transitional['status']['phase'] = 'Running'
            uid = active['metadata']['uid']
            run.cri[uid] = {'container_id': f'{10:064x}'}
            self.assertTrue(runtime.running_container(active))
            self.assertFalse(runtime.running_container(transitional))
            for change in ({'exitCode': 1}, {'exitCode': False},
                           {'containerID': 'containerd://'+'b'*64}):
                failed = deepcopy(transitional)
                failed['status']['containerStatuses'][0]['state']['terminated'].update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    run.check_pods([failed])
            run.check_pods([active])
            run.check_pods([transitional])
            with self.assertRaisesRegex(ValueError, 'ran again'):
                run.check_pods([active])
            run.check_pods([done])

    def test_running_requires_one_current_container_attempt_on_the_worker(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            for change in ('empty', 'node', 'scheme', 'malformed', 'stopped', 'mixed'):
                row = pod_reply(run)
                states = row['status']['containerStatuses']
                if change == 'empty':
                    states.clear()
                elif change == 'node':
                    del row['spec']['nodeName']
                elif change == 'scheme':
                    states[0]['containerID'] = 'a'*64
                elif change == 'malformed':
                    states[0]['containerID'] = 'containerd://other'
                elif change == 'stopped':
                    states[0]['state'] = {'terminated': {'exitCode': 0}}
                else:
                    states[0]['state']['waiting'] = {}
                with self.subTest(change=change), self.assertRaises(ValueError):
                    run.check_pods([row])
            self.assertFalse(run.pod_uids)

    def test_native_json_rejects_duplicate_keys_and_invalid_return_code_types(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            for status in (False, 0.0):
                with self.subTest(status=status), patch.object(runtime.execution, 'capture',
                        return_value=(status, b'body', b'')), self.assertRaises(ValueError):
                    run.command(run.worker, ('/usr/bin/true',))
            response = b'{"items":[],"items":[{"metadata":{"name":"worker"}}]}'
            with patch.object(run, 'kube', return_value=response), self.assertRaises(ValueError):
                runtime.worker_metrics(run.kube, 'worker', run.deadline, baseline=False)
        with self.assertRaises(ValueError):
            self._bind_ten('runc-python', 'duplicate-config')
        with self.assertRaises(ValueError):
            self._bind_ten('runc-python', 'id-overlap')

    def test_pod_must_have_one_current_job_controller_in_the_default_namespace(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            row = pod_reply(run, phase='Pending')
            row['metadata']['ownerReferences'].append({'kind': 'Test', 'controller': False})
            run.check_pods([row])
            for mutation in ('namespace', 'name', 'duplicate', 'second-controller'):
                bad = deepcopy(row)
                references = bad['metadata']['ownerReferences']
                if mutation == 'namespace':
                    bad['metadata']['namespace'] = 'another'
                elif mutation == 'name':
                    references[0]['name'] = 'another'
                elif mutation == 'duplicate':
                    references.append(deepcopy(references[0]))
                else:
                    references[1]['controller'] = True
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    run.check_pods([bad], deleting=True)

    def test_current_pods_refuse_replacement_restarts_and_injected_workloads(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            rows = [pod_reply(run, index) for index in range(10)]
            with patch.object(run, 'command') as native:
                run.check_pods(rows)
            native.assert_not_called()
            for mutation in ('uid', 'restart', 'bool', 'float', 'node', 'image', 'extra', 'init'):
                bad = deepcopy(rows)
                if mutation == 'uid':
                    bad[0]['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
                elif mutation in ('restart', 'bool', 'float'):
                    restarts = {'restart': 1, 'bool': False, 'float': 0.0}
                    bad[0]['status']['containerStatuses'][0]['restartCount'] = restarts[mutation]
                elif mutation == 'node':
                    bad[0]['spec']['nodeName'] = 'foreign'
                elif mutation == 'image':
                    bad[0]['spec']['containers'][0]['image'] = 'foreign:latest'
                elif mutation == 'extra':
                    bad.append(pod_reply(run, 10))
                else:
                    bad[0]['spec']['initContainers'] = [{'name': 'foreign'}]
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    run.check_pods(bad)
            self.assertEqual(len(run.pod_uids), 10)

    def test_failed_pod_diagnostics_wait_for_admission_of_the_entire_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            rows = [pod_reply(run, phase='Failed'), pod_reply(run, 1)]
            rows[1]['metadata']['ownerReferences'][0]['uid'] = 'foreign'
            with patch.object(run, 'command') as native, \
                    self.assertRaisesRegex(ValueError, 'foreign/replaced Pod UID'):
                run.check_pods(rows)
            native.assert_not_called()
            self.assertEqual(run.pod_uids, {})

    def test_owned_failed_pod_diagnostics_precede_unverified_process_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid, run.attempted = UID, True
            run.nodes = {run.worker.vm_id: {'boot_id': UID}}
            first = pod_reply(run, phase='Failed')
            rows = [pod_reply(run, 1, phase='Failed'), first]
            inspect, log, raw = failed_native_replies(run, first)
            events, limits = [], []
            original_deadline = run.deadline
            def capture(argv, _payload, timeout):
                arguments = shlex.split(argv[-1])
                if arguments[2:4] == ['crictl', 'inspect']:
                    self.assertEqual(arguments[-1], '0'*63+'a')
                    events.append('inspect')
                    limits.append(timeout)
                    return 0, inspect, b''
                if arguments[2:4] == ['crictl', 'pods']:
                    events.append('cleanup-pods')
                    return 0, b'{"items":[]}', b''
                if arguments[2:4] == ['crictl', 'ps']:
                    events.append('cleanup-containers')
                    return 0, b'{"containers":[]}', b''
                events.append('log')
                limits.append(timeout)
                return 0, log, b''
            reply = json.dumps(job_reply(run)).encode()
            with patch.object(runtime.execution, 'capture', side_effect=capture):
                with self.assertRaisesRegex(ValueError, 'R12 control: Pod failed or unknown'):
                    run.check_pods(rows)
                self.assertEqual(run.deadline, original_deadline)
                with patch.object(run, 'get_job', side_effect=[job_reply(run), None]), \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'kube', side_effect=lambda *_args, **_kwargs:
                                     events.append('delete') or reply):
                    with self.assertRaisesRegex(ValueError, 'initial binding incomplete'):
                        run.cleanup()
            self.assertEqual(events, ['inspect', 'log', 'delete', 'cleanup-pods',
                                      'cleanup-containers'])
            self.assertTrue(0 < limits[1] <= limits[0] <= 12)
            self.assertEqual((run.directory/'benchmark'/(
                first['metadata']['uid']+'.failed.application.cri')).read_bytes(), raw)
            diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                    .read_bytes())
            self.assertTrue(diagnostic['inspect']['verified'])
            self.assertTrue(diagnostic['log']['captured'])
            self.assertEqual(run.cri, {})
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_failed_diagnostics_preserve_primary_and_independent_missing_or_timeout_results(self):
        from modules.benchmarks.wasm_memory import runtime
        for fault in ('inspect-missing', 'inspect-timeout', 'log-missing'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.uid = UID
                run.nodes = {run.worker.vm_id: {'boot_id': UID}}
                pod = pod_reply(run, phase='Failed')
                inspect, log, _raw = failed_native_replies(run, pod)
                replies = [(0, inspect, b''), (0, log, b'')]
                if fault == 'inspect-missing':
                    replies[0] = (1, b'', b'container no longer exists')
                elif fault == 'inspect-timeout':
                    replies[0] = runtime.execution.CaptureFailure(
                        TimeoutError('inspect timed out'), b'partial', b'timeout diagnostic')
                else:
                    replies[1] = (1, b'', b'log missing')
                deadline = run.deadline
                with patch.object(runtime.execution, 'capture', side_effect=replies) as native, \
                        self.assertRaisesRegex(ValueError, '^R12 control: Pod failed or unknown$'):
                    run.check_pods([pod])
                self.assertEqual(native.call_count, 2)
                self.assertEqual(run.deadline, deadline)
                diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                        .read_bytes())
                self.assertEqual(diagnostic['inspect']['verified'], fault == 'log-missing')
                self.assertEqual(diagnostic['log']['captured'], fault != 'log-missing')
                self.assertIn('command-0001.stderr', run.artifacts)
                self.assertIn('command-0002.stderr', run.artifacts)

    def test_failed_inspect_identity_is_not_inferred_from_the_independent_pod_log(self):
        from modules.benchmarks.wasm_memory import runtime
        for field in ('id', 'uid', 'namespace', 'image', 'attempt', 'logPath'):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.uid = UID
                run.nodes = {run.worker.vm_id: {'boot_id': UID}}
                pod = pod_reply(run, phase='Failed')
                inspect, log, _raw = failed_native_replies(run, pod)
                record = json.loads(inspect)
                status = record['status']
                if field in ('uid', 'namespace'):
                    status['labels']['io.kubernetes.pod.'+field] = 'foreign'
                elif field == 'attempt':
                    status['metadata']['attempt'] = 1
                else:
                    status['imageRef' if field == 'image' else field] = 'foreign'
                with patch.object(runtime.execution, 'capture', side_effect=[
                    (0, json.dumps(record).encode(), b''), (0, log, b'')]), \
                        self.assertRaisesRegex(ValueError, '^R12 control: Pod failed or unknown$'):
                    run.check_pods([pod])
                diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                        .read_bytes())
                self.assertFalse(diagnostic['inspect']['verified'])
                self.assertTrue(diagnostic['log']['captured'])

    def test_failed_diagnostics_share_the_remaining_deadline_and_restore_it(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            run.deadline = 105
            now = [100]
            def expired(_argv, _payload, timeout):
                self.assertEqual(timeout, 5)
                now[0] = 105
                raise runtime.execution.CaptureFailure(TimeoutError('elapsed'), b'partial', b'')
            with patch.object(runtime.time, 'monotonic', side_effect=lambda: now[0]), \
                    patch.object(runtime.execution, 'capture', side_effect=expired) as native, \
                    self.assertRaisesRegex(ValueError, '^R12 control: Pod failed or unknown$'):
                run.check_pods([pod_reply(run, phase='Failed')])
            native.assert_called_once()
            self.assertEqual(run.deadline, 105)
            diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                    .read_bytes())
            self.assertIn('elapsed', diagnostic['inspect']['error'])
            self.assertIn('deadline expired', diagnostic['log']['error'])

    def test_create_clock_errors_preserve_ownership_for_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        for count in (10, 100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.count = count
                reply = json.dumps(job_reply(run)).encode()
                with (
                    patch.object(run, 'kube', return_value=reply) as create,
                    patch.object(runtime.time, 'clock_gettime_ns',
                                 side_effect=[OSError('before'), 1, OSError('after')]),
                ):
                    with self.assertRaisesRegex(OSError, 'before'):
                        run.create_job()
                    create.assert_not_called()
                    self.assertFalse(run.attempted)
                    with self.assertRaisesRegex(OSError, 'after'):
                        run.create_job()
                    self.assertTrue(run.attempted)
                    self.assertEqual(run.uid, UID)
                    create.assert_called_once()

    def test_create_submission_binds_exact_command_only_for_published_densities(self):
        from modules.benchmarks.wasm_memory import runtime
        for count, memory in ((10, False), (100, False), (400, False), (10, True)):
            with self.subTest(count=count, memory=memory), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.count, run.memory, run.serial = count, memory, 7
                reply = json.dumps(job_reply(run)).encode()
                with (
                    patch.object(runtime.execution, 'capture', return_value=(0, reply, b'')),
                    patch.object(runtime.time, 'clock_gettime_ns', side_effect=[3, 5]) as stamp,
                ):
                    run.create_job()
                if memory:
                    self.assertNotIn('submission.json', run.artifacts)
                    stamp.assert_not_called()
                    continue
                receipt = json.loads((run.directory/run.artifacts['submission.json']).read_bytes())
                original = (run.directory/run.artifacts['command-0008.stdin']).read_bytes()
                self.assertEqual(receipt['request_sha256'], hashlib.sha256(original).hexdigest())
                self.assertEqual(receipt['job_uid'], UID)
                self.assertEqual((receipt['owner_before_ns'], receipt['owner_after_ns']), (3, 5))
                self.assertEqual(receipt.get('command'), None if count == 100 else 'command-0008')

    def test_create_uid_is_bound_before_any_reread_and_unbound_cleanup_refuses_adoption(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            def reread():
                if not run.attempted:
                    self.assertIsNone(run.uid)
                    return None
                self.assertEqual(run.uid, UID)
                replacement = job_reply(run)
                replacement['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
                return run.check_job(replacement)
            reply = json.dumps(job_reply(run)).encode()
            with patch.object(runtime._Run, 'kube', side_effect=[b'{"items":[]}', reply]), \
                    patch.object(runtime._Run, 'get_job', side_effect=reread):
                with self.assertRaisesRegex(ValueError, 'Job UID'):
                    run.execute()
            run.uid = None
            with patch.object(runtime._Run, 'get_job') as query:
                with self.assertRaisesRegex(ValueError, 'Unconfirmed create'):
                    run.cleanup()
                query.assert_not_called()

    def test_execute_waits_for_job_accounting_after_exact_ten_pods_complete(self):
        for fault in (None, 'lagged', 'nested', 'post-logs', 'reverted', 'count', 'failed',
                      'premature', 'created', 'overlap'):
            with self.subTest(fault=fault):
                self._exercise_ten_accounting_lag(fault)

    def _exercise_ten_accounting_lag(self, fault):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            pending = [pod_reply(run, 0, phase='Pending')]
            running = [pod_reply(run, index) for index in range(10)]
            completed = [pod_reply(run, index, phase='Succeeded') for index in range(10)]
            record = job_reply(run)
            record['status'] = {'succeeded': 10.0 if fault == 'count' else 10}
            created, first, lagged = job_reply(run), job_reply(run), job_reply(run)
            if fault == 'failed':
                first['status'] = {'failed': 1}
            if fault == 'premature':
                first['status'] = {'succeeded': 1}
            if fault == 'created':
                created['status'] = {'failed': 1}
            if fault == 'overlap':
                record['status']['active'] = 1
            def pods():
                return run.check_pods(next(observations))
            def bind(rows):
                run.cri = {pod['metadata']['uid']: {'container_id':
                    pod['status']['containerStatuses'][0]['containerID'].partition('://')[2]}
                    for pod in rows}
            early, final = deepcopy(completed), deepcopy(completed)
            terminal = early[0]['status']['containerStatuses'][0]['state']['terminated']
            if fault == 'lagged':
                terminal['exitCode'] = False
            if fault == 'nested':
                del terminal['containerID']
            if fault == 'post-logs':
                final[0]['status']['containerStatuses'][0]['state']['terminated']['exitCode'] = 1
            if fault == 'reverted':
                final[0] = running[0]
            observations = iter([pending, running, running, running, early, completed, final])
            replies = [b'{"items":[]}', json.dumps(created).encode()]
            with patch.object(runtime._Run, 'kube', side_effect=replies) as api, \
                    patch.object(runtime._Run, 'get_job',
                                 side_effect=[None, first, lagged, lagged, record]), \
                    patch.object(runtime._Run, 'pods', side_effect=pods), \
                    patch.object(runtime._Run, 'bind', side_effect=bind) as bound, \
                    patch.object(runtime._Run, 'snapshot') as snapshot, \
                    patch.object(runtime._Run, 'application_log', return_value=[
                        'Hello, World!', 'Sleeping for 60 seconds', 'Goodbye, World!']), \
                    patch.object(runtime.time, 'sleep'):
                if fault:
                    with self.assertRaises(ValueError):
                        run.execute()
                    self.assertNotIn('completed.json', run.artifacts)
                    return
                run.execute()
            self.assertEqual(bound.call_count, 1)
            self.assertEqual(snapshot.call_args.args[0], 'loaded')
            self.assertEqual(run.completed, 10)
            self.assertEqual(len(run.pod_uids), 10)
            self.assertIn('completed.json', run.artifacts)
            self.assertEqual(api.call_args_list[1].args, ('create', '-f', '-', '-o', 'json'))

    def test_partial_running_set_never_becomes_a_successful_control(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.deadline = 1000
            record = job_reply(run)
            partial = [pod_reply(run, index) for index in range(9)]
            with patch.object(runtime._Run, 'kube', side_effect=[
                    b'{"items":[]}', json.dumps(record).encode()]), \
                    patch.object(runtime._Run, 'get_job', side_effect=[None, record]), \
                    patch.object(runtime._Run, 'pods', return_value=partial), \
                    patch.object(runtime._Run, 'bind') as bind, \
                    patch.object(runtime.time, 'monotonic', side_effect=[0, 0, 301]), \
                    patch.object(runtime.time, 'sleep'), self.assertRaises(TimeoutError):
                run.execute()
            bind.assert_not_called()
            self.assertEqual(run.completed, 0)
            self.assertEqual(run.uid, UID)

    def test_cleanup_refuses_replaced_job_without_sending_delete(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid, run.attempted = UID, True
            record = job_reply(run)
            record['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
            reply = json.dumps(record).encode()
            with patch.object(runtime._Run, 'kube', return_value=reply) as api:
                with self.assertRaisesRegex(ValueError, 'Job UID'):
                    run.cleanup()
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.args[:2], ('get', 'job'))

    def test_existing_job_or_labelled_pods_are_refused_before_any_create(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            with patch.object(runtime._Run, 'get_job', return_value=job_reply(run)), \
                    patch.object(runtime._Run, 'kube') as api, \
                    self.assertRaisesRegex(ValueError, 'already exists'):
                run.execute()
            api.assert_not_called()
            self.assertFalse(run.attempted)
            with patch.object(runtime._Run, 'get_job', return_value=None), \
                    patch.object(runtime._Run, 'kube', return_value=b'{"items":[{}]}') as api, \
                    self.assertRaisesRegex(ValueError, 'labelled Pods'):
                run.execute()
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.args[:2], ('get', 'pods'))
            self.assertFalse(run.attempted)
            self.assertIsNone(run.uid)

    def test_current_create_uses_existing_two_record_policy_after_zero_status(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            lines = []
            for index, (source, code) in enumerate((('kubectl.go:32', '0400'),
                                                   ('kubectl.go:38', '0402'))):
                lines.append(f'I1123 19:00:00.123456    1234 {source}] '
                    f'%!s(int64={1795460400000000000+index}) [CONTINUUM] {code}\n')
            stderr = ''.join(lines).encode()
            with patch.object(runtime.execution, 'capture', return_value=(0, b'{}', stderr)):
                self.assertEqual(run.kube('create', '-f', '-', '-o', 'json',
                    payload=json.dumps(run.request).encode()), b'{}')
            self.assertEqual((run.directory/'benchmark/command-0001.stderr').read_bytes(), stderr)
            for code, wrong in ((1, stderr), (0, stderr.replace(b'0402', b'0401 job=foreign')),
                                (0, stderr+b'warning\n')):
                result = (code, b'{}', wrong)
                with self.subTest(code=code, wrong=wrong), \
                        patch.object(runtime.execution, 'capture', return_value=result), \
                        self.assertRaises(ValueError):
                    run.kube('create', '-f', '-', '-o', 'json',
                             payload=json.dumps(run.request).encode())

    def test_create_conflict_or_lost_reply_never_adopts_a_readback_uid(self):
        from modules.benchmarks.wasm_memory import runtime
        replies = ((1, b'', b'Error from server (AlreadyExists): jobs.batch already exists\n'),
                   (0, b'invalid JSON', b''),
                   runtime.execution.CaptureFailure(RuntimeError('lost reply'), b'partial', b''))
        for reply in replies:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                with patch.object(runtime.execution, 'capture', side_effect=[
                        (0, b'', b''), (0, b'{"items":[]}', b''), reply]), \
                        self.assertRaises(Exception):
                    run.execute()
                self.assertTrue(run.attempted)
                self.assertIsNone(run.uid)
                self.assertIn('command-0003.stdout', run.artifacts)
                with patch.object(runtime._Run, 'get_job') as reread, \
                        self.assertRaisesRegex(ValueError, 'Unconfirmed create'):
                    run.cleanup()
                reread.assert_not_called()

    def test_worker_capture_timeout_keeps_the_request_and_next_cleanup_serial(self):
        from modules.benchmarks.wasm_memory import runtime

        for seconds, streams in ((35, (b'', b'')), (30, (b'partial', b'error'))):
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'shim-wasmer', 400, False)
                run.serial = 64
                run.deadline = 130+seconds
                pods = run.check_pods([pod_reply(run, index) for index in range(24)])
                timeout = subprocess.TimeoutExpired(['ssh', '-i', '/private/owner-key'], seconds)
                failure = runtime.execution.CaptureFailure(timeout, *streams)

                def fail(*_args, **_kwargs):
                    raise failure from timeout

                with (patch.object(runtime.time, 'monotonic', return_value=130),
                      patch.object(runtime.execution, 'capture', side_effect=fail) as call,
                      self.assertRaises(runtime.execution.CaptureFailure) as raised):
                    run.dense_bind(pods)
                self.assertIs(raised.exception, failure)
                self.assertIs(failure.__cause__, timeout)
                self.assertTrue(run.cleanup_rebind_incomplete)
                self.assertFalse(run.cri or run.dense_batches)
                self.assertNotIn('/private/', str(failure))
                self.assertEqual(call.call_args.args[2], seconds)
                run.dense_cleanup_started = True
                with patch.object(runtime.execution, 'capture', return_value=(0, b'', b'')):
                    run.deadline = runtime.time.monotonic()+120
                    self.assertIsNone(run.get_job())
                root = run.directory/'benchmark'
                first, second = map(json.loads, (root/'commands.jsonl').read_bytes().splitlines())
                self.assertEqual(first, {'receipt': 'command-0065', 'vm_id': 2, 'argv': [
                    'sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                    runtime._STARTUP_GROUPS[run.arm]], 'returncode': None,
                    'capture_failure': 'Scoped benchmark command timed out',
                    'timeout_seconds': seconds})
                self.assertEqual(second['receipt'], 'command-0066')
                self.assertEqual(second['returncode'], 0)
                self.assertNotIn('capture_failure', second)
                self.assertEqual((root/'command-0065.stdin').read_bytes(), call.call_args.args[1])
                self.assertEqual((root/'command-0065.stdout').read_bytes(), streams[0])
                self.assertEqual((root/'command-0065.stderr').read_bytes(), streams[1])
                self.assertEqual(run.command_ledger_bytes, (root/'commands.jsonl').stat().st_size)
                self.assertEqual(run.native_bytes,
                                 sum(file.stat().st_size for file in root.iterdir()))

    def test_failed_capture_preserves_primary_even_if_one_receipt_fails(self):
        from modules.benchmarks.wasm_memory import runtime

        for blocked in ('ledger', 'stdout', 'stderr', 'stream-cap'):
            with self.subTest(blocked=blocked), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'shim-wasmer', 400, False)
                if blocked == 'stream-cap':
                    primary = RuntimeError('Scoped benchmark command output exceeded its limit')
                    stdout = b'x'*(runtime.NATIVE_STREAM_LIMIT+1)
                else:
                    primary = TimeoutError('elapsed')
                    stdout = b'out'
                failure = runtime.execution.CaptureFailure(primary, stdout, b'err')
                save = run.save

                def store(role, raw, **options):
                    if role.endswith('.'+blocked):
                        raise OSError('write failed')
                    return save(role, raw, **options)

                if blocked == 'ledger':
                    run.command_ledger_bytes = runtime.DENSE_400_LEDGER_LIMIT
                with (patch.object(run, 'save', side_effect=store),
                      patch.object(runtime.execution, 'capture', side_effect=failure),
                      self.assertRaises(runtime.execution.CaptureFailure) as raised):
                    run.command(run.worker, ('read',))
                self.assertIs(raised.exception, failure)
                failed_key = 'stdout' if blocked == 'stream-cap' else blocked
                name = 'commands.jsonl' if blocked == 'ledger' else 'command-0001.'+failed_key
                notes = getattr(failure, '__notes__', ())
                self.assertEqual(len(notes), 1)
                self.assertTrue(notes[0].startswith(name+' unavailable: '))
                for key, name in (('ledger', 'commands.jsonl'), ('stdout', 'command-0001.stdout'),
                                  ('stderr', 'command-0001.stderr')):
                    self.assertEqual(name in run.artifacts, key != failed_key)
                self.assertLessEqual(run.command_ledger_bytes, runtime.DENSE_400_LEDGER_LIMIT)

    def test_real_capture_retains_nonzero_and_unexpected_stderr_before_refusal(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            capture = runtime.execution.capture
            for code, stderr in ((1, b''), (0, b'unknown warning\n')):
                def child(_argv, payload, timeout, code=code, stderr=stderr):
                    return capture([sys.executable, '-c',
                        'import os;os.write(1,b"native");os.write(2,'+repr(stderr)+
                        ');raise SystemExit('+str(code)+')'], payload, timeout)
                with patch.object(runtime.execution, 'capture', side_effect=child), \
                        self.assertRaises(ValueError):
                    run.command(run.worker, ('/usr/bin/true',))
                self.assertEqual((run.directory/f'benchmark/command-{run.serial:04d}.stdout')
                                 .read_bytes(), b'native')
                self.assertEqual(json.loads((run.directory/'benchmark/commands.jsonl')
                    .read_bytes().splitlines()[-1])['returncode'], code)
