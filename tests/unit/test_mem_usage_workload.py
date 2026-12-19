"""Run the sleep cache lifecycle against bounded Kubernetes and CRI replies."""

import base64
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import kube_sleep
from modules.benchmarks.analysis import sha
from modules.benchmarks.mem_usage import bindings
from modules.benchmarks.mem_usage.workload import MemoryRun
from tests.unit.test_kata_capacity import admitted_job

JOB, POD = str(UUID(int=1)), str(UUID(int=2))
CID, SID = 'a'*64, 'b'*64
START, END = '2026-01-01T10:00:00Z', '2026-01-01T10:00:30Z'
LOG = b'2026-01-01T10:00:00Z stdout F Start the application\n' \
      b'2026-01-01T10:00:30Z stdout F End the application\n'


class Cache:
    """One owned initial Pod with a transient uncounted Job success."""

    def __init__(self, run=None, *, pause='pause'):
        if run is None:
            guest = SimpleNamespace(vm_id=2, name='cloud2', ip='192.0.2.2')
            run = MemoryRun(SimpleNamespace(name='a'*32), None, None, guest,
                            'ref', 'digest', {}, '', '', runtime='runc', boot='boot')
        self.run = run
        run.pause = pause
        self.clock = Mock(return_value=10)
        self.run._now = self.clock
        self.run._pause = Mock()
        self.run.save = Mock()
        self.job = admitted_job(self.run.request, JOB)
        self.waiting = {'active': 1}
        self.delayed = {'uncountedTerminatedPods': {'succeeded': [POD]}}
        self.done = {'succeeded': 1, 'conditions': [{'type': 'Complete', 'status': 'True'}]}
        meta = {'uid': POD, 'name': self.run.name+'-abcde', 'namespace': 'default'}
        self.pod = deepcopy(self.job['spec']['template'])
        self.pod['metadata'].update(meta, ownerReferences=[{'controller': True, 'uid': JOB,
            'name': self.run.name, 'kind': 'Job', 'apiVersion': 'batch/v1'}])
        self.pod['spec']['nodeName'] = self.run.worker_name
        status = {'name': 'empty', 'restartCount': 0, 'containerID': 'containerd://'+CID,
                  'state': {'running': {'startedAt': START}}, 'ready': True,
                  'imageID': run.reference, 'image': run.config_digest}
        self.pod['status'] = {'phase': 'Running', 'hostIP': run.worker.ip, 'qosClass': 'BestEffort',
            'conditions': [{'type': 'Ready', 'status': 'True'}], 'containerStatuses': [status]}
        self.ended = deepcopy(self.pod)
        self.ended['status'].update(phase='Succeeded', conditions=[])
        self.exit = {'containerID': 'containerd://'+CID, 'exitCode': 0, 'reason': 'Completed',
                     'startedAt': START, 'finishedAt': END}
        self.ended['status']['containerStatuses'][0].update(
            state={'terminated': self.exit}, ready=False)
        self.path = '/var/log/pods/default_'+meta['name']+'_'+POD+'/empty/0.log'
        handler = '' if run.runtime == 'runc' else run.runtime
        info = {'runtimeType': f'io.containerd.{run.runtime}.v2', 'snapshotter': run.snapshotter,
                'runtimeOptions': None if handler else {'systemd_cgroup': True}}
        process = {'args': bindings.COMMAND.copy(), 'env': ['SLEEP_TIME=30']}
        self.application = {'info': {**info, 'sandboxID': SID, 'snapshotKey': CID,
            'config': {'envs': [{'key': 'SLEEP_TIME', 'value': '30'}]},
            'runtimeSpec': {'process': process}}, 'status': {'id': CID,
            'metadata': {'name': 'empty', 'attempt': 0}, 'logPath': self.path,
            'labels': {'io.kubernetes.pod.uid': POD}, 'state': 'CONTAINER_RUNNING',
            'imageRef': run.reference, 'image': {'image': run.config_digest},
            'startedAt': START}}
        self.sandbox = {'info': {**info, 'snapshotKey': SID, 'runtimeHandler': handler,
                                 'image': pause},
                        'status': {'id': SID, 'state': 'SANDBOX_READY', 'runtimeHandler': handler,
                                   'metadata': {**meta, 'attempt': 0}}}
        self.cleanup_pods = []
        self.deleted = deepcopy({**self.job, 'status': self.done})
        self.deleted['metadata'].update(deletionTimestamp=END, finalizers=['foregroundDeletion'])

    def prepare(self, log):
        """Stage a finite sequence of native replies."""
        run = self.run
        replies = [self.job, *({**self.job, 'status': state}
                               for state in (self.waiting, self.delayed, self.done, self.done))]
        empty = [b'']*(1+len(self.cleanup_pods))
        run.kube = Mock(side_effect=[b'', *map(canonical_json, replies),
                                     canonical_json(self.deleted), *empty])
        transition = deepcopy(self.ended)
        transition['status']['phase'] = 'Running'
        lists = [[], [self.pod], [transition], [self.ended], *self.cleanup_pods, []]
        run.pods = Mock(side_effect=[(v, str(i)) for i, v in enumerate(lists)])
        record = {'boot_id': run.boot, 'path': self.path, 'sha256': sha(log), 'bytes': len(log),
                  'data': base64.b64encode(log).decode()}
        run.command = Mock(side_effect=list(map(canonical_json, [
            self.application, self.sandbox, record,
            *([{'items': []}, {'containers': []}]*len(empty))])))

    def warm(self, log=LOG):
        """Use the real create, polling, UID deletion and inventory logic."""
        self.prepare(log)
        self.run.warmup()


class MemoryWarmupTests(unittest.TestCase):
    """Keep preparation independent from measurement and reject missing evidence."""

    def test_scoped_cleanup_precedes_the_full_request(self):
        """Keep both receipts and release the old selector only after native absence."""
        cache = Cache()
        run = cache.run
        name = run.name
        self.assertFalse(kube_sleep.candidate_labels(run, {}, 'default'))
        request = run.request['spec']
        self.assertEqual(request['parallelism'], 1)
        self.assertNotIn('runtimeClassName', request['template']['spec'])
        self.assertEqual(request['template']['spec']['containers'][0]['env'][0]['value'], '30')
        cache.warm()
        delete = run.kube.call_args_list[-2]
        self.assertEqual(delete.args[:3], ('delete', '--raw', kube_sleep.JOB_API+name))
        self.assertEqual(decode_json(delete.kwargs['payload'])['preconditions'], {'uid': JOB})
        proof, cleanup = run.save.call_args_list
        self.assertEqual([proof.args[0], cleanup.args[0]], ['warmup.json', 'warmup-cleanup.json'])
        self.assertEqual(decode_json(cleanup.args[1])['sandbox_ids'], [SID])
        self.assertEqual(run.cache.pairs, {POD: (CID, SID)})
        self.assertIsNone(run.job_uid)
        self.assertFalse(run.attempted)
        self.assertNotEqual(run.name, name)
        self.assertEqual(run.cleanup_role, 'cleanup.json')
        measured = run.request['spec']
        self.assertEqual(measured['parallelism'], 100)
        container, = measured['template']['spec']['containers']
        self.assertEqual(container['env'][0]['value'], '6000')
        self.assertNotIn('resources', container)
        with self.assertRaisesRegex(ValueError, 'Repeated'):
            run.warmup()

    def test_runtime_or_workload_change_stops_before_measurement(self):
        """Check attempts, placement, image, terminal status and intermediate failures."""
        for changed in (
                ('job', 'spec', 'template', 'spec', 'runtimeClassName', 'other'),
                ('pod', 'metadata', 'ownerReferences', 0, 'uid', POD),
                ('pod', 'status', 'containerStatuses', 0, 'ready', False),
                ('pod', 'status', 'containerStatuses', 0, 'restartCount', 1),
                ('application', 'info', 'snapshotter', 'devmapper'),
                ('application', 'status', 'imageRef', 'other'),
                ('application', 'status', 'metadata', 'attempt', False),
                ('application', 'info', 'runtimeSpec', 'process', 'env', ['SLEEP_TIME=0']),
                ('sandbox', 'info', 'image', 'other'),
                ('sandbox', 'info', 'runtimeOptions', {'systemd_cgroup': 1}),
                ('sandbox', 'status', 'metadata', 'attempt', 0.0),
                ('sandbox', 'status', 'runtimeHandler', 'runc'),
                ('sandbox', 'status', 'metadata', 'attempt', 1),
                ('exit', 'exitCode', 1), ('exit', 'finishedAt', '2026-01-01T10:00:29Z'),
                ('exit', 'containerID', 'containerd://'+SID),
                ('delayed', 'uncountedTerminatedPods', 'failed', [POD]),
                ('delayed', 'uncountedTerminatedPods', 'succeeded', [JOB]),
                ('done', 'conditions', 0, 'type', 'Failed'), ('done', 'succeeded', True)):
            with self.subTest(field=changed):
                cache = Cache()
                target = getattr(cache, changed[0])
                for key in changed[1:-2]:
                    target = target[key]
                target[changed[-2]] = changed[-1]
                with self.assertRaises(ValueError):
                    cache.warm()
                self.assertIsNone(cache.run.cache)
                self.assertIsNone(cache.run.phase_deadline)
                self.assertEqual(cache.run.labels['continuum.io/phase'], 'warmup')

    def test_unordered_incomplete_or_stderr_log(self):
        """A rehashed log must still prove an ordered pair on stdout."""
        for body in (LOG.replace(b'stdout', b'stderr'), LOG.splitlines(keepends=True)[0],
                     LOG.replace(b'00:30Z', b'00:00Z'), LOG+LOG):
            with self.subTest(log=body), self.assertRaises(ValueError):
                Cache().warm(body)

    def test_marker_time_must_match_the_observed_lifetime(self):
        """Bound CRI wall time against whole-second Pod times with one second of slack."""
        fractional = LOG.replace(b'00:00Z', b'00:00.333Z').replace(b'00:30Z', b'00:30.500Z')
        Cache().warm(fractional)
        for log in (LOG.replace(b'2026-', b'2023-'), LOG.replace(b'00:30Z', b'00:01Z'),
                    LOG.replace(b'00:00Z', b'00:02Z'), LOG.replace(b'00:30Z', b'00:33Z')):
            with self.subTest(log=log), self.assertRaises(ValueError):
                Cache().warm(log)
        cache = Cache()
        status = cache.pod['status']['containerStatuses'][0]
        status['state']['running']['startedAt'] = END
        with self.assertRaises(ValueError):
            cache.warm()

    def test_success_cannot_precede_termination_or_regress(self):
        """A termination may precede the final Succeeded phase and Complete condition."""
        for earlier in ({'succeeded': 1}, {'uncountedTerminatedPods': {'succeeded': [POD]}}):
            with self.subTest(earlier=earlier), self.assertRaises(ValueError):
                cache = Cache()
                cache.waiting = earlier
                cache.warm()
        cache = Cache()
        cache.prepare(LOG)
        api = list(cache.run.kube.side_effect)
        counted = canonical_json({**cache.job, 'status': {'succeeded': 1}})
        cache.run.kube.side_effect = [*api[:3], counted, *api[3:]]
        pods = list(cache.run.pods.side_effect)
        cache.run.pods.side_effect = [*pods[:2], pods[2], *pods[2:]]
        with self.assertRaises(ValueError):
            cache.run.warmup()

    def test_present_and_confirmed_foreground_deletion_required(self):
        """API absence without the original deletion cannot authorize handoff."""
        for mutation in (None, {'uid': POD}, {'finalizers': []}, {'deletionTimestamp': True}):
            with self.subTest(change=mutation):
                cache = Cache()
                if mutation:
                    cache.deleted['metadata'].update(mutation)
                cache.prepare(LOG)
                if mutation is None:
                    replies = list(cache.run.kube.side_effect)
                    cache.run.kube.side_effect = [*replies[:5], b'', b'']
                with self.assertRaises(ValueError):
                    cache.run.warmup()
                self.assertIsNone(cache.run.cache)
                self.assertTrue(cache.run.attempted)

    def test_reappearing_cache_generations_prevent_measured_create(self):
        """Even a container-only reference to a prior sandbox prevents a new workload."""
        other = str(UUID(int=4))
        for uid, cid, sid in ((POD, 'c'*64, 'd'*64), (other, CID, 'd'*64), (other, 'c'*64, SID)):
            with self.subTest(uid=uid, cid=cid, sid=sid):
                cache = Cache()
                cache.warm()
                container = {'id': cid, 'podSandboxId': sid, 'labels': {
                    'io.kubernetes.pod.uid': uid, 'io.kubernetes.pod.namespace': 'default',
                    'io.kubernetes.pod.name': 'sleep'}}
                cache.run.command = Mock(side_effect=[
                    canonical_json({'items': []}), canonical_json({'containers': [container]})])
                cache.run.kube = Mock(side_effect=[b'', canonical_json(
                    admitted_job(cache.run.request, str(UUID(int=5))))])
                cache.run.pods = Mock(return_value=([], '8'))
                with self.assertRaises(ValueError):
                    cache.run.create()
                cache.run.kube.assert_not_called()

    def test_regressed_completion_still_deletes_by_uid_and_checks_absence(self):
        """Deletion must proceed even if the authorized Job lost its completed status."""
        for index in (5, 6):
            for problem in ('failed', 'suspended'):
                cache = Cache()
                cache.prepare(LOG)
                replies = list(cache.run.kube.side_effect)
                job = decode_json(replies[index])
                if problem == 'failed':
                    job['status']['failed'] = 1
                else:
                    job['spec']['suspend'] = True
                replies[index] = canonical_json(job)
                cache.run.kube.side_effect = replies
                with self.subTest(index=index, problem=problem), self.assertRaises(ValueError):
                    cache.run.warmup()
                deletion = cache.run.kube.call_args_list[6]
                self.assertEqual(deletion.args[0], 'delete')
                options = decode_json(deletion.kwargs['payload'])
                self.assertEqual(options['preconditions']['uid'], JOB)
                self.assertEqual(cache.run.save.call_args.args[0], 'warmup-cleanup.json')
                self.assertIsNone(cache.run.cache)

    def test_terminating_warmup_pod_keeps_its_verified_exit(self):
        """A foreground deletion timestamp can coexist with the original successful exit."""
        for change in (None, 'phase', 'exit'):
            cache = Cache()
            last = deepcopy(cache.ended)
            last['metadata']['deletionTimestamp'] = END
            if change == 'phase':
                last['status']['phase'] = 'Failed'
            elif change == 'exit':
                app, = last['status']['containerStatuses']
                app['state']['terminated']['exitCode'] = 1
            cache.cleanup_pods.append([last])
            if change:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    cache.warm()
                self.assertIsNone(cache.run.cache)
            else:
                cache.warm()
                self.assertEqual(cache.run.cache.job_uid, JOB)

    def test_warmup_placement_remains_bound_until_deletion(self):
        """The last Pod read cannot replace or remove the known worker or address."""
        for node, ip in (('other', '192.0.2.2'), ('', ''), ('cloud2', ''), ('cloud2', '192.0.2.3')):
            with self.subTest(node=node, ip=ip):
                cache = Cache()
                last = deepcopy(cache.ended)
                last['spec']['nodeName'] = node
                last['status']['hostIP'] = ip
                cache.cleanup_pods.append([last])
                with self.assertRaisesRegex(ValueError, 'placement'):
                    cache.warm()
                self.assertIsNone(cache.run.cache)

    def test_late_replacement_seen_only_during_cleanup(self):
        """An additional Pod rules out even a cleanly removed warmup."""
        cache = Cache()
        other = deepcopy(cache.pod)
        other['metadata'].update(uid=str(UUID(int=3)), name='later-pod')
        cache.cleanup_pods.append([other])
        with self.assertRaisesRegex(ValueError, 'identity or cleanup'):
            cache.warm()
        self.assertIsNone(cache.run.cache)
        self.assertEqual(len(cache.run.pod_names), 2)

    def test_new_container_first_seen_during_deletion_prevents_handoff(self):
        """Track an extra container ID even if the late Pod UID stays the same."""
        cache = Cache()
        other = deepcopy(cache.pod)
        other['status']['containerStatuses'][0]['containerID'] = 'containerd://'+'d'*64
        cache.cleanup_pods.append([other])
        with self.assertRaisesRegex(ValueError, 'identity or cleanup'):
            cache.warm()
        self.assertEqual(cache.run.cids, {CID, 'd'*64})
        self.assertIsNone(cache.run.cache)

    def test_timeout_keeps_current_job_for_scoped_cleanup(self):
        """Even a stalled operation retains the original UID and clears its deadline."""
        cache = Cache()
        cache.clock.side_effect = [0, 151]
        with self.assertRaisesRegex(TimeoutError, 'Warmup'):
            cache.warm()
        self.assertTrue(cache.run.attempted)
        self.assertEqual(cache.run.job_uid, JOB)
        self.assertIsNone(cache.run.phase_deadline)

    def test_no_handoff_after_failed_cleanup_receipt(self):
        """Losing the receipt must not reset the set of known native IDs."""
        cache = Cache()
        cache.run.save.side_effect = [None, OSError('full')]
        with self.assertRaises(OSError):
            cache.warm()
        self.assertTrue(cache.run.attempted)
        self.assertIsNone(cache.run.cache)
        self.assertEqual(cache.run.sids, {SID})
        self.assertEqual(cache.run.cids, {CID})
        with self.assertRaises(ValueError):
            cache.run.create()

    def test_no_cleanup_delete_for_a_different_job_uid(self):
        """A replacement Job has no authority from the warmup."""
        cache = Cache()
        cache.application['status']['imageRef'] = 'wrong'
        with self.assertRaises(ValueError):
            cache.warm()
        self.assertTrue(cache.run.attempted)
        self.assertIsNone(cache.run.cache)
        cache.run.kube = Mock(return_value=canonical_json(admitted_job(cache.run.request, POD)))
        with self.assertRaisesRegex(ValueError, 'Foreign'):
            cache.run.cleanup()
        self.assertEqual(cache.run.kube.call_count, 1)
