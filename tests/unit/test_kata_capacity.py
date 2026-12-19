"""Exact admission, bounded scheduling evidence and cleanup for the R07 control."""

import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from modules.benchmarks.kata_capacity import descriptor, runtime


class KataCapacityTests(unittest.TestCase):
    """Exercise the exact capacity route and its independent cleanup contract."""

    def test_job_uses_exact_stock_limit_attempt_without_memory_requests(self):
        """Expose the standard scheduler and leave workload resources empty."""
        request = runtime.job('owned', {'continuum.io/run': 'run'}, 'cloud2', 'pinned')
        self.assertEqual(request['spec']['parallelism'], 1000)
        self.assertEqual(request['spec']['completions'], 1000)
        self.assertEqual(request['spec']['backoffLimit'], 0)
        self.assertEqual(request['spec']['activeDeadlineSeconds'], 420)
        pod = request['spec']['template']['spec']
        self.assertNotIn('nodeName', pod)
        self.assertEqual(pod['runtimeClassName'], 'kata-qemu')
        self.assertEqual(pod['containers'][0]['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        self.assertNotIn('resources', pod['containers'][0])
        self.assertEqual(descriptor.resolve_options({**descriptor.OPTIONS,
            'image_pins': {'worker': descriptor.IMAGE_PIN}}, 'fixture', 'config')['pods'], 1000)
        with self.assertRaises(ValueError):
            descriptor.resolve_options({**descriptor.OPTIONS, 'pods': 999,
                'image_pins': {'worker': descriptor.IMAGE_PIN}}, 'fixture', 'config')

    def test_pages_preserve_opaque_token_and_one_resource_version(self):
        """Fail closed on a restarted or looping list continuation."""
        token = 'n+e=&x'
        first = {'apiVersion': 'v1', 'kind': 'PodList', 'metadata': {
            'continue': token, 'resourceVersion': '42'}, 'items': []}
        last = {**first, 'metadata': {'resourceVersion': '42'}}
        routes = []

        def fetch(uri):
            routes.append(parse_qs(urlsplit(uri).query))
            return json.dumps(first if len(routes) == 1 else last).encode()

        rows, version = runtime.list_pods(fetch, '/api/v1/namespaces/default/pods',
                                          labelSelector='continuum.io/run=run')
        self.assertEqual((rows, version), ([], '42'))
        self.assertEqual(routes[1]['continue'], [token])
        self.assertEqual(routes[0]['limit'], ['250'])
        for mutation in ({'resourceVersion': '43'}, {'continue': token, 'resourceVersion': '42'}):
            routes.clear()
            last['metadata'] = mutation
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                runtime.list_pods(fetch, '/api/v1/namespaces/default/pods')

    def test_stock_slots_include_background_and_require_the_native_reason(self):
        """Separate assigned occupancy from Running and unscheduled demand."""
        def pod(index, node, phase):
            return {'metadata': {'uid': str(UUID(int=index))}, 'spec': {'nodeName': node},
                    'status': {'phase': phase}}

        running = pod(1, 'worker', 'Running')
        starting = pod(2, 'worker', 'Pending')
        background = pod(3, 'worker', 'Running')
        pending = pod(4, None, 'Pending')
        pending['status']['conditions'] = [{'type': 'PodScheduled', 'status': 'False',
            'reason': 'Unschedulable', 'message': "0/2 nodes are available: 1 Too many pods, "
            "1 node(s) didn't match Pod's node affinity/selector."}]
        owned = [running, starting, pending]
        assigned = [running, starting, background]
        counters = runtime.pod_counters(owned, assigned, 'worker', 3)
        self.assertEqual((counters['running'], counters['background_slots']), (1, 1))
        self.assertEqual(counters['owned_slots'], 2)
        self.assertEqual((counters['pending_total'], counters['pending_assigned'],
                          counters['pending_unassigned']), (2, 1, 1))
        self.assertTrue(counters['slots_saturated'])
        self.assertFalse(runtime.pod_counters(owned, assigned[1:], 'worker', 2)['slots_saturated'])
        pending['status']['conditions'][0]['message'] = '0/2 nodes: 1 Insufficient memory'
        self.assertFalse(runtime.pod_counters(owned, assigned, 'worker', 3)['slots_saturated'])

    def test_native_cleanup_includes_sandbox_only_and_known_older_generations(self):
        """Retain related application identities after their original metadata is lost."""
        labels = {'continuum.io/run': 'owned'}
        sandboxes = [{'id': 'late-sandbox', 'labels': labels}, {'id': 'old-sandbox'},
                     {'id': 'foreign-sandbox', 'labels': {'continuum.io/run': 'foreign'}}]
        containers = [{'id': 'app', 'podSandboxId': 'old-sandbox'},
                      {'id': 'old-app'}, {'id': 'foreign-app', 'podSandboxId': 'foreign-sandbox'}]
        self.assertEqual(runtime.owned_cri(sandboxes, containers, labels, set(),
                                          {'old-sandbox'}, {'old-app'}),
                         ({'late-sandbox', 'old-sandbox'}, {'app', 'old-app'}))

    def test_changed_admission_does_not_bind_job_for_cleanup(self):
        """Reject modified policy or foreign UID as workload proof."""
        request = runtime.job('owned', {'continuum.io/run': 'run'}, 'worker', 'pinned')
        response = copy.deepcopy(request)
        uid = str(UUID(int=1))
        response['metadata']['uid'] = uid
        self.assertEqual(runtime.check_job(response, request), uid)
        with self.assertRaisesRegex(ValueError, 'Foreign capacity Job'):
            runtime.check_job(response, request, str(UUID(int=2)))
        pod = response['spec']['template']['spec']
        pod['containers'][0]['resources'] = {'requests': {'memory': '500Mi'}}
        with self.assertRaisesRegex(ValueError, 'resources'):
            runtime.check_job(response, request)

    def test_no_cleanup_delete_on_unconfirmed_create(self):
        """Avoid deleting a Job without an atomic ownership receipt."""
        directory = SimpleNamespace(name='a'*32)
        guest = SimpleNamespace(name='cloud1', vm_id=1)
        current = runtime.CapacityRun(directory, None, guest, guest, 'pinned', 'config', {}, '', '')
        current.attempted = True
        current.kube = Mock()
        with self.assertRaisesRegex(ValueError, 'unconfirmed'):
            current.cleanup()
        current.kube.assert_not_called()

    def test_create_mutation_still_cleans_confirmed_job_by_uid(self):
        """Clean the exact owned UID even when admitted policy fails checks."""
        directory = SimpleNamespace(name='a'*32)
        guest = SimpleNamespace(name='cloud1', vm_id=1)
        current = runtime.CapacityRun(directory, None, guest, guest, 'pinned', 'config', {}, '', '')
        response = copy.deepcopy(current.request)
        uid = str(UUID(int=1))
        response['metadata']['uid'] = uid
        response['spec']['template']['spec']['containers'][0]['resources'] = {
            'requests': {'memory': '500Mi'}}
        raw = json.dumps(response).encode()
        current.kube = Mock(side_effect=[b'', raw, raw, b'{}', b''])
        current.pods = Mock(return_value=([], '2'))
        current.save = Mock()
        with self.assertRaisesRegex(ValueError, 'resources'):
            current.create()
        self.assertEqual(current.job_uid, uid)
        with patch.object(runtime, 'cri_inventory', return_value=([], [])):
            self.assertEqual(current.cleanup(), 'succeeded')
        delete = current.kube.call_args_list[3]
        self.assertEqual(delete.args, ('delete', '--raw', runtime.JOB_API+current.name, '-f', '-'))
        self.assertEqual(json.loads(delete.kwargs['payload'])['preconditions'], {'uid': uid})
        self.assertTrue(json.loads(current.save.call_args.args[1])['absent'])

    def test_stock_confirmation_needs_complete_native_running_and_no_route_break(self):
        """Hold contamination or incomplete native Running coverage."""
        current = {'slots_saturated': True, 'pod_cap_events': ['ev'], 'running': 2,
                   'owned_slots': 2, 'cri_running': [{'pod_uid': '1'}, {'pod_uid': '2'}],
                   'route_failures': [], 'setup_events': []}
        self.assertTrue(runtime.qualifies([current]))
        self.assertFalse(runtime.qualifies([{**current, 'cri_running': [{'pod_uid': '1'}]}]))
        self.assertFalse(runtime.qualifies([{**current, 'owned_slots': 3}]))
        self.assertFalse(runtime.qualifies([{**current, 'pod_cap_events': []}]))
        self.assertFalse(runtime.qualifies([current, {**current,
            'setup_events': [{'reason': 'FailedCreatePodSandBox'}]}]))
        broken = {'metadata': {'uid': '1'}, 'status': {'phase': 'Pending', 'containerStatuses': [
            {'restartCount': 0, 'state': {'waiting': {'reason': 'ErrImageNeverPull'}}}]}}
        self.assertEqual(runtime.route_failures([broken]), [
            {'pod_uid': '1', 'reasons': ['ErrImageNeverPull']}])
        self.assertFalse(runtime.qualifies([{**current, 'route_failures': runtime.route_failures([
            broken])}]))



class CapacityCleanupTests(unittest.TestCase):
    """Use a deterministic clock for the Kubernetes and CRI cleanup intervals."""

    def setUp(self):
        guest = SimpleNamespace(name='cloud1', vm_id=1)
        self.run_state = runtime.CapacityRun(SimpleNamespace(name='a'*32), None,
                                             guest, guest, 'pinned', 'config', {}, '', '')
        self.run_state.attempted = True
        self.run_state.job_uid = str(UUID(int=1))
        self.run_state.save = Mock()
        self.run_state.kube = Mock()
        self.elapsed = 0

    def cleanup(self, polls, lingering_pods=()):
        """Drive sequential Job, Pod and CRI reads at the indicated elapsed times."""
        run = self.run_state
        run.get_job = Mock(side_effect=[run.job_uid, *(job for job, *_ in polls)])
        pending = iter(enumerate(polls, 1))

        def pods():
            index, (_, when, _, _, _) = next(pending)
            self.elapsed = when
            return lingering_pods, str(index)

        def inventory(current):
            self.assertIs(current, run)
            _, _, when, sandboxes, containers = polls[run.pods.call_count-1]
            self.elapsed = when
            return sandboxes, containers

        def pause(seconds):
            self.assertTrue(0 < seconds <= min(2, run.phase_deadline-self.elapsed))
            self.elapsed += seconds

        run.pods = Mock(side_effect=pods)
        clock = SimpleNamespace(monotonic=lambda: self.elapsed, sleep=pause)
        with (patch.object(runtime, 'time', clock),
              patch.object(runtime, 'cri_inventory', inventory)):
            return run.cleanup()

    def test_native_wait_after_api_absence_remembers_late_runtime_objects(self):
        """A last-minute sandbox can lose its labels before either CRI object disappears."""
        run = self.run_state
        late = {'id': 'sandbox', 'labels': run.labels}
        app = {'id': 'container', 'podSandboxId': 'sandbox'}
        result = self.cleanup([(None, 104, 105, [late], [app]),
                               (None, 147, 148, [{'id': 'sandbox'}], []),
                               (None, 151, 152, [], [{'id': 'container'}]),
                               (None, 162, 163, [], [])])
        self.assertEqual(result, 'succeeded')
        self.assertIsNone(run.phase_deadline)
        run.kube.assert_called_once()
        run.save.assert_called_once()
        self.assertEqual(json.loads(run.save.call_args.args[1]), {
            'job_uid': run.job_uid, 'pod_uids': [], 'absent': True,
            'sandbox_ids': ['sandbox'], 'container_ids': ['container'],
            'pod_list_resource_version': '4'})

    def test_job_absence_alone_cannot_start_the_runtime_wait(self):
        """Hold when Pods remain after the Job has gone."""
        run = self.run_state
        owner = {'kind': 'Job', 'apiVersion': 'batch/v1', 'controller': True,
                 'uid': run.job_uid, 'name': run.name}
        pod = {'metadata': {'uid': str(UUID(int=2)), 'labels': run.labels,
                            'ownerReferences': [owner], 'namespace': 'default'}}
        with self.assertRaises(TimeoutError):
            self.cleanup([(None, 149, 149.75, [], [])], [pod])
        self.assertEqual(self.elapsed, 150)
        self.assertEqual(run.pod_uids, {pod['metadata']['uid']})
        self.assertIsNone(run.phase_deadline)
        run.save.assert_not_called()

    def test_no_extension_for_late_api_or_repeated_absence(self):
        """Neither an expired poll nor a temporarily visible Job can restart the budget."""
        run = self.run_state
        stale = [{'id': 'sandbox', 'labels': run.labels}]
        cases = {
            'api deadline': [(None, 150, 151, [], [])],
            'job still present': [(run.job_uid, 149, 149.75, [], [])],
            'cri deadline': [(None, 100, 101, stale, []), (None, 249, 250, [], [])],
            'persistent sandbox': [(None, 100, 101, stale, []), (None, 249, 249.75, stale, [])],
            'reappearing job': [(None, 100, 101, stale, []), (run.job_uid, 140, 141, [], []),
                                (None, 230, 231, stale, []), (None, 249, 250, [], [])],
        }
        for reason, polls in cases.items():
            with self.subTest(reason=reason):
                self.elapsed = 0
                run.kube.reset_mock()
                run.sids.clear()
                with self.assertRaises(TimeoutError):
                    self.cleanup(polls)
                self.assertIsNone(run.phase_deadline)
                run.kube.assert_called_once()
                run.save.assert_not_called()


if __name__ == '__main__':
    unittest.main()
