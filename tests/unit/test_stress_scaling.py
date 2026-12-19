"""Offline placement and isolation checks for the grouped stress Jobs."""

# pylint: disable=missing-function-docstring,protected-access
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.cpu import completion_timing
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.test_stress_runtime import ROOT, UID, node_list, pod_reply, prepared, run_fixture


class StressPlacementTests(unittest.TestCase):
    """Cover both scaling rules and the exact installed invocation and Job."""

    def test_only_supported_plans_stage_every_worker(self):
        for workers in (1, 2, 3, 4):
            for pods in (8, 16, 32):
                with self.subTest(workers=workers, pods=pods), tempfile.TemporaryDirectory() as tmp:
                    if workers == 3 or pods not in (8, workers*8):
                        with self.assertRaisesRegex(ValueError, 'stress requires'):
                            prepared(Path(tmp), workers, pods)
                        continue
                    locked = prepared(Path(tmp), workers, pods)
                    procedure = load_benchmark_runtime(locked, repo_root=ROOT)
                    self.assertEqual(procedure.procedure_id, 'stress')
                    image, = locked.plan.phases[-1].images
                    self.assertEqual(image.target_vm_ids, tuple(range(2, 2+workers)))
                    run = run_fixture(Path(tmp), workers, pods)
                    for run.warming in (True, False):
                        job = run.request['spec']
                        count = workers if run.warming else pods
                        self.assertEqual((job['parallelism'], job['completions']), (count, count))
                        spec = job['template']['spec']
                        affinity = spec['affinity']['nodeAffinity']
                        terms = affinity['requiredDuringSchedulingIgnoredDuringExecution']
                        self.assertEqual(terms['nodeSelectorTerms'], [{'matchFields': [
                            {'key': 'metadata.name', 'operator': 'In', 'values': [worker.name]}]}
                            for worker in run.workers])
                        if workers == 1:
                            self.assertNotIn('topologySpreadConstraints', spec)
                        else:
                            self.assertEqual(spec['topologySpreadConstraints'], [{
                                'maxSkew': 1, 'topologyKey': 'kubernetes.io/hostname',
                                'whenUnsatisfiable': 'DoNotSchedule',
                                'labelSelector': {'matchLabels': run.labels}}])

    def test_wrong_placement_and_changed_pod_assignments_are_rejected(self):
        for fault in ('spread', 'affinity', 'controller', 'skew', 'move', 'unschedule'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp), 2)
                run.uid = UID
                pods = [pod_reply(run, i) for i in range(8)]
                spec = pods[0]['spec']
                initial = json.dumps({'items': pods})
                if fault == 'spread':
                    spec['topologySpreadConstraints'][0]['maxSkew'] = 2
                elif fault == 'affinity':
                    del spec['affinity']
                elif fault == 'controller':
                    spec['nodeName'] = run.controller.name
                elif fault in ('move', 'unschedule'):
                    with patch.object(run, 'kube', return_value=initial):
                        run.pods()
                    if fault == 'move':
                        other = pods[1]['spec']
                        other['nodeName'], spec['nodeName'] = spec['nodeName'], other['nodeName']
                    else:
                        del spec['nodeName']
                        pods[0]['status'] = {'phase': 'Pending'}
                else:
                    spec['nodeName'] = pods[1]['spec']['nodeName']
                with patch.object(run, 'kube', return_value=json.dumps({'items': pods})), \
                        self.assertRaises(ValueError):
                    run.pods()

    def test_ready_rejects_duplicate_boot_uid_and_wrong_topology_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp), 2, 16)
            guests = {g.vm_id: g for g in (run.controller, *run.workers)}
            boots = {vm: UID[:-1]+str(vm) for vm in guests}
            document = node_list(guests, boots)
            with patch.object(run, 'kube', return_value=document):
                run.ready()
            self.assertEqual(set(run.nodes), set(guests))
            rows = json.loads(document)['items']
            for key, reason in [('boot', 'duplicate node UID or boot'),
                                ('uid', 'duplicate node UID or boot'),
                                ('label', 'node identity/readiness differs'),
                                ('slots', 'worker Pod slots too small')]:
                run.nodes.clear()
                changed = deepcopy(rows)
                last = changed[-1]
                if key == 'boot':
                    last['status']['nodeInfo'] = rows[1]['status']['nodeInfo']
                elif key == 'uid':
                    last['metadata']['uid'] = rows[1]['metadata']['uid']
                elif key == 'label':
                    last['metadata']['labels'] = rows[1]['metadata']['labels']
                else:
                    last['status']['allocatable']['pods'] = '7'
                with (self.subTest(key=key),
                      patch.object(run, 'kube', return_value=json.dumps({'items': changed})),
                      self.assertRaisesRegex(ValueError, reason)):
                    run.ready()

    def test_ready_requires_explicit_cpu_capacity_on_controller_and_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp), 2)
            guests = {g.vm_id: g for g in (run.controller, *run.workers)}
            boots = {vm: UID[:-1]+str(vm) for vm in guests}
            for node in (0, 2):
                for capacity in (None, {}, [], {'cpu': 2}, {'cpu': '4'}):
                    run.nodes.clear()
                    reply = json.loads(node_list(guests, boots))
                    status = reply['items'][node]['status']
                    if capacity is None:
                        del status['capacity']
                    else:
                        status['capacity'] = capacity
                    with (self.subTest(node=node, capacity=capacity),
                          patch.object(run, 'kube', return_value=json.dumps(reply)),
                          self.assertRaisesRegex(ValueError, 'node CPU capacity differs')):
                        run.ready()

    def test_cpu_coverage_follows_bound_worker_order_across_all_reads(self):
        # Canonical JSON sorts names independently of numeric VM order.
        workers = ('z', 'a')
        rows = [{'phase': phase, 'owner_before_ns': start, 'owner_after_ns': start+1,
                 'worker_cpu': {'a': {'owner_before_ns': tick+2, 'owner_after_ns': tick+3},
                                'z': {'owner_before_ns': tick, 'owner_after_ns': tick+2}}}
                for phase, start, tick in (('baseline', 0, 1), ('running', 9, 10),
                                           ('terminal', 23, 20))]
        times = {'submission_before_ns': 4, 'last_incomplete_before_ns': 7,
                 'terminal_before_ns': 15, 'terminal_after_ns': 20}
        bounds = completion_timing(rows, workers, **times)['worker_bounds']
        self.assertEqual(bounds['a'], {'baseline_lead_ns_max': 1, 'terminal_lag_ns_max': 3})
        self.assertEqual(bounds['z'], {'baseline_lead_ns_max': 3, 'terminal_lag_ns_max': 2})
        for order in (('a', 'z'), ('z', 'other'), ('z', 'a', 'a'), ()):
            with self.subTest(workers=order), self.assertRaises(ValueError):
                completion_timing(rows, order, **times)
        for key, value in (('submission_before_ns', 3), ('last_incomplete_before_ns', 4),
                           ('terminal_after_ns', 21)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                completion_timing(rows, workers, **{**times, key: value})
        rows[1]['worker_cpu']['a']['owner_before_ns'] = 11
        with self.assertRaises(ValueError):
            completion_timing(rows, workers, **times)
        del rows[1]['worker_cpu']['a']
        with self.assertRaisesRegex(ValueError, 'membership'):
            completion_timing(rows, workers, **times)


class StressIsolationTests(unittest.TestCase):
    """Allow simultaneous reads across guests and drain them before any cleanup."""

    def test_worker_failure_drains_sibling_and_keeps_distinct_command_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp), 2)
            run.uid = UID
            rows = [pod_reply(run, i) for i in range(2)]
            run.assigned = {pod['metadata']['uid']: pod['spec']['nodeName'] for pod in rows}
            barrier, finished = Barrier(2, timeout=5), Event()

            def capture(argv, _payload, _timeout):
                barrier.wait()
                return 0, argv[-2].encode(), b''

            def observe(pod):
                guest = run.hosts[pod['spec']['nodeName']]
                run.command(guest, ('read',))
                if guest == run.workers[0]:
                    raise RuntimeError('first worker failed')
                finished.set()

            with (patch.object(runtime.execution, 'capture', side_effect=capture),
                  patch.object(run, 'bind', side_effect=observe),
                  self.assertRaisesRegex(RuntimeError, 'first worker failed')):
                run._bind_running(rows)
            self.assertTrue(finished.is_set())
            directory = run.directory/'benchmark'
            lines = (directory/'commands.jsonl').read_text().splitlines()
            records = [json.loads(row) for row in lines]
            self.assertEqual(sorted(row['vm_id'] for row in records), [2, 3])
            self.assertEqual({row['receipt'] for row in records}, {'command-0001', 'command-0002'})
            for row in records:
                output = (directory/(row['receipt']+'.stdout')).read_text()
                self.assertTrue(output.endswith('@'+run.workers[row['vm_id']-2].ip))

    def test_cleanup_can_still_check_unbound_workers_after_primary_budgets_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp), 2)
            run.uid, run.attempted = UID, True
            run.deadline = 0
            run.serial = run.command_limit
            run.native_bytes = run.byte_limit
            seen = []
            late = {'id': 'e'*64, 'labels': run.labels}

            def capture(argv, _payload, timeout):
                self.assertGreater(timeout, 0)
                vm = argv[-2].split('@')[-1]
                seen.append(vm)
                if 'crictl pods' in argv[-1]:
                    body = {'items': [late] if len(seen) == 3 else []}
                else:
                    self.assertIn('crictl ps -a', argv[-1])
                    body = {'containers': []}
                return 0, json.dumps(body).encode(), b''

            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(runtime.execution, 'capture', side_effect=capture),
                  patch.object(runtime.time, 'sleep') as sleep):
                run.cleanup()
            sleep.assert_called_once_with(.5)
            first, second = run.workers
            self.assertEqual(seen, [first.ip]*2+[second.ip]+[first.ip]*2+[second.ip]*2)
            self.assertEqual(run.deadline, 0)
            self.assertGreater(run.serial, run.command_limit)
            self.assertGreater(run.native_bytes, run.byte_limit)
            proof = json.loads((run.directory/'benchmark/cleanup.json').read_bytes())
            self.assertEqual(proof['sandboxes'], [late['id']])
            self.assertEqual(proof['workers'], [first.name, second.name])

    def test_interrupted_cleanup_keeps_late_sandbox_ids_until_absence(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp), 2)
            run.warming, run.attempted, run.uid = True, True, UID
            late = {'id': 'e'*64, 'labels': run.labels}
            exited = {'state': 'CONTAINER_EXITED', 'id': 'f'*64, 'podSandboxId': late['id']}
            empty = [json.dumps({'items': []}), json.dumps({'containers': []})]
            residual = [empty[0], json.dumps({'containers': [exited]})]
            replies = [json.dumps({'items': [late]}), OSError('second worker unavailable')]
            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(runtime.time, 'sleep') as sleep,
                  patch.object(run, 'command', side_effect=replies+residual+empty*3) as read):
                with self.assertRaisesRegex(OSError, 'second worker unavailable'):
                    run.cleanup()
                self.assertNotIn('warmup-cleanup.json', run.artifacts)
                run.cleanup()
            sleep.assert_called_once_with(.5)
            self.assertEqual(read.call_count, 10)
            proof = json.loads((run.directory/'benchmark/warmup-cleanup.json').read_bytes())
            self.assertEqual(proof['sandboxes'], [late['id']])

    def test_capture_failure_records_worker_and_command_without_ssh_details(self):
        for error in (OSError('private key path'),
                      runtime.execution.CaptureFailure(TimeoutError('private'), b'out', b'err')):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp), 2)
                run.warming = True
                with (patch.object(runtime.execution, 'capture', side_effect=error),
                      self.assertRaises(type(error)) as caught):
                    run.command(run.workers[1], ('read', 'status'))
                self.assertIs(caught.exception, error)
                self.assertNotIn('private', runtime._failure_detail(error))
                directory = run.directory/'benchmark'
                self.assertIn('commands.jsonl', run.artifacts)
                row = json.loads((directory/'commands.jsonl').read_text())
                self.assertEqual(row, {'receipt': 'warmup-command-0001', 'vm_id': 3,
                    'argv': ['read', 'status'], 'returncode': None, 'capture_failed': True})
                if isinstance(error, runtime.execution.CaptureFailure):
                    for suffix in ('stdout', 'stderr'):
                        body = (directory/(row['receipt']+'.'+suffix)).read_bytes()
                        self.assertEqual(body, getattr(error, suffix))
