"""Verify the cache lifecycle and bound the first complete Running observation."""

# pylint: disable=missing-function-docstring,protected-access
from base64 import b64encode
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import trace as kata
from modules.benchmarks.kube_startup import timing, workload
from tests.unit.test_kube_startup_workload import CAPACITY, DIGEST, burstable
from tests.unit.test_mem_usage_bindings import Worker
from tests.unit.test_mem_usage_membership import Group
from tests.unit.test_mem_usage_workload import Cache, CID, JOB, LOG, POD
from tests.unit.test_stress_runtime import TOKEN, UID


class StartupCache(Cache):
    """Exercise all cache operations with real native binding responses."""

    def __init__(self):
        worker = SimpleNamespace(vm_id=2, name='cloud2', ip='192.0.2.2')
        run = workload.StartupRun(SimpleNamespace(name=TOKEN), None, None, worker,
                                  'pinned', DIGEST, {}, '', '', runtime='runc', boot=UID)
        super().__init__(run)
        run.node_identities = {2: {'memory_bytes': CAPACITY}}
        for pod in (self.pod, self.ended):
            pod['status']['qosClass'] = 'Burstable'
        self.native = Worker(run, [self.pod], run.pause)
        self.row = self.native.rows[CID]
        burstable(*self.row[:2], warmup=True)
        self.prepare(LOG)
        run.command = self.command

    def command(self, guest, args, *, payload=None, timeout=30, **_kwargs):
        if args[-1] == trace.NATIVE:
            assert decode_json(payload) == {'action': 'log', 'path': self.path}
            return canonical_json({'boot_id': UID, 'path': self.path, 'sha256': sha(LOG),
                                   'bytes': len(LOG), 'data': b64encode(LOG).decode()})
        if args[-1] == kata.RUNC_BINDINGS:
            return self.native.command(guest, args, payload=payload, timeout=timeout)
        if args[3] in ('pods', 'ps'):
            return canonical_json({'items': [], 'containers': []})
        raise AssertionError(args)


class StartupCacheTests(unittest.TestCase):
    """The cleanup guard retains identities even when a native check fails."""

    def test_confirmed_cache_is_retired_before_measured_selection(self):
        cache = StartupCache()
        run = cache.run
        run.warmup()
        self.assertEqual(run.cache.job_uid, JOB)
        self.assertEqual(run.cache.pairs, {POD: (CID, cache.row[1]['status']['id'])})
        self.assertEqual(run.labels['continuum.io/phase'], 'measured')
        self.assertEqual([args[0][0] for args in run.save.call_args_list],
                         ['warmup.json', 'warmup-cleanup.json'])
        self.assertFalse(run.attempted)
        self.assertIsNone(run.job_uid)

    def test_cache_requires_live_initial_pair_and_exact_staged_image(self):
        for key in ('reference', 'created', 'finished', 'application', 'sandbox'):
            cache = StartupCache()
            app, sandbox = cache.row[:2]
            status = app['status']
            if key == 'reference':
                status['imageRef'] = DIGEST
            elif key == 'created':
                sandbox['status']['createdAt'] = '2026-01-01T10:00:15Z'
            elif key == 'finished':
                status['finishedAt'] = status['startedAt']
            else:
                native = app if key == 'application' else sandbox
                annotations = native['info']['runtimeSpec']['annotations']
                annotations['io.kubernetes.cri.container-type'] = 'foreign'
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    cache.run.warmup()
                self.assertEqual(cache.run.cids, {CID})
                self.assertEqual(cache.run.sids, {sandbox['status']['id']})
                self.assertIsNone(cache.run.cache)

    def test_confirmed_cache_pair_remains_bound_until_its_last_inventory(self):
        cache = StartupCache()
        meta = cache.pod['metadata']
        labels = {'io.kubernetes.pod.'+k: meta[k] for k in ('uid', 'name', 'namespace')}
        remaining = [{'id': CID, 'podSandboxId': cache.row[1]['status']['id'],
                      'metadata': {'name': 'empty', 'attempt': 1}, 'state': 'CONTAINER_EXITED',
                      'labels': {**labels, 'io.kubernetes.container.name': 'empty'},
                      'imageRef': DIGEST, 'image': {'image': DIGEST}}]

        def delayed(guest, args, **kwargs):
            if args[3] == 'ps' and remaining:
                return canonical_json({'containers': [remaining.pop()]})
            return cache.command(guest, args, **kwargs)

        cache.cleanup_pods = [[]]
        cache.prepare(LOG)
        cache.run.command = delayed
        with self.assertRaisesRegex(ValueError, 'attempt'):
            cache.run.warmup()
        self.assertFalse(remaining)
        self.assertIsNone(cache.run.cache)
        self.assertEqual(cache.run.job_uid, JOB)

    def test_altered_native_cache_fails_with_owned_ids_available(self):
        for index, key, value in [(0, 'args', ['sh', '-c', 'sleep 30']),
                                  (1, 'args', ['/bin/false']), (1, 'image', 'other'),
                                  (2, 'options', {}), (3, 'options', None),
                                  (6, 'Name', 'other'), (7, 'Kind', 'Committed')]:
            cache = StartupCache()
            native = cache.row[index]
            if key == 'args':
                native['info']['runtimeSpec']['process']['args'] = value
            elif key == 'options':
                native['Runtime']['Options'] = value
            elif key == 'image':
                native['info']['image'] = cache.row[2]['Image'] = value
            else:
                native[key] = value
            with self.subTest(index=index, field=key), self.assertRaises(ValueError):
                cache.run.warmup()
            self.assertTrue(cache.run.attempted)
            self.assertEqual(cache.run.job_uid, JOB)
            self.assertEqual(cache.run.sids, {cache.row[1]['status']['id']})
            self.assertEqual(cache.run.cids, {CID})
            self.assertIsNone(cache.run.cache)


class StartupGroup(Group):
    """Use a real selected Job, controller UID and distinct worker containers."""

    def __init__(self, run):
        super().__init__(run)
        del self.job['status']
        for pod in self.pods:
            pod['status']['qosClass'] = 'Burstable'


class Trial:
    """Supply one retired cache and an ordered series of measured Pod lists and timestamps."""

    def __init__(self):
        run = StartupCache().run
        run.warmup()
        self.run = run
        group = StartupGroup(run)
        self.rows = group.pods
        self.job = group.job
        self.polls = []
        self.remaining = []
        self.versions = ['11', '13']
        self.version = None
        self.broken_page = False
        self.saved = {}
        self.readings = [100, 200, 300, 400, 500000401, 500000502]
        run.serial = 6
        run.save = lambda role, raw: self.saved.update({role: decode_json(raw)})
        run.kube = self.kube
        del run.pods  # Restore SleepRun's paged API reads after the cache fixture.
        run.raw = self.raw
        run.stamp = lambda: self.readings.pop(0)
        run._pause = Mock()

    def kube(self, *args, **kwargs):
        self.run.serial += 1
        if args[0] == 'get':
            return b''
        assert args == ('create', '-f', '-', '-o', 'json')
        assert decode_json(kwargs['payload']) == self.run.request
        return canonical_json(self.job)

    def raw(self, route):
        self.run.serial += 1
        query = parse_qs(urlsplit(route).query)
        assert query['labelSelector'] == ['continuum.io/run='+TOKEN]
        if not self.run.attempted:
            rows, meta = [], {'resourceVersion': '1'}
        elif 'continue' in query:
            assert query['continue'] == ['next/page=2']
            rows = self.remaining
            meta = {'resourceVersion': 'other' if self.broken_page else self.version}
        else:
            current = self.polls.pop(0)
            rows, self.remaining = current[:50], current[50:]
            self.version = self.versions.pop(0)
            meta = {'resourceVersion': self.version, 'continue': 'next/page=2'}
        return canonical_json({'apiVersion': 'v1', 'kind': 'PodList',
                               'metadata': meta, 'items': rows})

    def measure(self, *polls):
        self.polls = list(polls)
        return timing.measure(self.run)


class StartupTimingTests(unittest.TestCase):
    """Count only the same initial Running applications in one API snapshot."""

    def test_observe_first_all_running_before_ready_and_retain_uncertainty(self):
        trial = Trial()
        early = deepcopy(trial.rows)
        early[-1]['metadata']['resourceVersion'] = 'waiting'
        pending = early[-1]['status']
        pending.update(phase='Pending', conditions=[], containerStatuses=[])
        del early[-1]['spec']['nodeName'], pending['hostIP']
        last = trial.rows[-1]['status']
        last['containerStatuses'][0]['ready'] = False
        last['conditions'][0]['status'] = 'False'
        data = trial.measure(early, trial.rows[::-1])
        self.assertEqual(data['observed_ns'], 500000402)
        self.assertEqual(data['poll_width_ns'], 500000202)
        self.assertEqual([p['running'] for p in data['polls']], [99, 100])
        self.assertEqual([p['version'] for p in data['polls']], ['11', '13'])
        self.assertEqual(data['job_uid'], trial.run.job_uid)
        for i, row in enumerate(trial.rows):
            point = data['pods'][row['metadata']['uid']]
            self.assertEqual(point['first_running_poll'], 1 if i < 99 else 2)
            self.assertEqual(point['container_id'], f'{i:064x}')
            self.assertEqual(point['worker'], trial.run.worker_name)
        clock = trial.saved['owner-clock.json']
        self.assertEqual(clock['clock'], 'CLOCK_MONOTONIC')
        self.assertEqual([(b['first_command'], b['last_command']) for b in clock['intervals']],
                         [(9, 9), (10, 11), (12, 13)])
        self.assertEqual([c.args for c in trial.run._pause.call_args_list], [(10,), (0.5,)])
        self.assertIsNone(trial.run.phase_deadline)

    def test_first_poll_complete_uses_submission_for_the_lower_bound(self):
        trial = Trial()
        data = trial.measure(trial.rows)
        self.assertEqual(data['observed_ns'], 300)
        self.assertEqual(data['poll_width_ns'], data['observed_ns'])
        self.assertEqual(len(data['polls']), 1)

    def test_early_exit_wrong_placement_retries_and_changed_ids_never_count(self):
        duplicate = Trial().rows[0]['metadata']['name']
        for keys, value in [
                (('status', 'phase'), 'Succeeded'), (('status', 'qosClass'), 'BestEffort'),
                (('spec', 'nodeName'), ''), (('status', 'hostIP'), '192.0.2.3'),
                (('metadata', 'deletionTimestamp'), '2026-01-02T00:00:00Z'),
                (('metadata', 'uid'), POD),
                (('metadata', 'name'), duplicate),
                (('metadata', 'ownerReferences', 0, 'uid'), JOB),
                (('app', 'restartCount'), False), (('app', 'restartCount'), 1),
                (('app', 'lastState'), {'waiting': {}}), (('app', 'image'), 'pinned'),
                (('app', 'imageID'), DIGEST), (('app', 'containerID'), 'containerd://'+CID),
                (('app', 'containerID'), 'containerd://'+'0'*64),
                (('app', 'state'), {'terminated': {}}),
                (('app', 'state', 'running', 'startedAt'), 'not-a-time')]:
            with self.subTest(field=keys, value=value):
                trial = Trial()
                row = deepcopy(trial.rows[-1])
                target = {'app': row['status']['containerStatuses'][0], **row}
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
                with self.assertRaises(ValueError):
                    trial.measure([row, *trial.rows[:-1]])
                self.assertIn(trial.rows[0]['metadata']['uid'], trial.run.pod_names)
                self.assertEqual(len(trial.saved['owner-clock.json']['intervals']), 2)
                self.assertTrue(trial.run.attempted)

    def test_incomplete_poll_must_keep_every_identity(self):
        for field in ('vanish', 'revert', 'renamed', 'restart', 'retimed', 'unassigned'):
            trial = Trial()
            before = deepcopy(trial.rows[:-1])
            row = before[0]
            row['metadata']['resourceVersion'] = 'early'
            app = row['status']['containerStatuses'][0]
            if field == 'vanish':
                row['metadata']['uid'] = UID
            elif field == 'revert':
                trial.rows[0]['status'].update(phase='Pending', containerStatuses=[])
            elif field == 'renamed':
                row['metadata']['name'] += 'x'
            elif field == 'restart':
                app['containerID'] = 'containerd://'+'e'*64
            elif field == 'retimed':
                app['state']['running']['startedAt'] = '2026-01-01T10:00:01Z'
            else:
                row['status'].update(phase='Pending', containerStatuses=[])
                trial.rows[0]['status'].update(phase='Pending', containerStatuses=[])
                del trial.rows[0]['spec']['nodeName']
            with self.subTest(field=field), self.assertRaises(ValueError):
                trial.measure(before, trial.rows)

    def test_malformed_pending_node_is_not_an_unassigned_pod(self):
        for value in (False, 0, []):
            trial = Trial()
            pod = deepcopy(trial.rows[0])
            pod['metadata']['resourceVersion'] = 'pending'
            pod['spec']['nodeName'] = value
            pod['status'] = {'phase': 'Pending', 'qosClass': 'Burstable'}
            with self.subTest(value=value), self.assertRaises(ValueError):
                trial.measure([pod], trial.rows)

    def test_first_report_may_contain_unassigned_and_waiting_pods(self):
        trial = Trial()
        partial = deepcopy(trial.rows[:2])
        for pod in partial:
            pod['metadata']['resourceVersion'] = 'pending'
            pod['status'].update(phase='Pending', conditions=[], containerStatuses=[])
        del partial[0]['spec']['nodeName'], partial[0]['status']['hostIP']
        partial[1]['status']['containerStatuses'].append({
            'name': 'empty', 'restartCount': 0,
            'state': {'waiting': {'reason': 'ContainerCreating'}},
            'lastState': {}, 'image': 'pinned', 'imageID': '', 'ready': False, 'started': False})
        data = trial.measure(partial, trial.rows)
        self.assertEqual(data['polls'][0], {'version': '11', 'observed': 2, 'running': 0})
        self.assertEqual({row['first_running_poll'] for row in data['pods'].values()}, {2})

    def test_lost_create_reply_never_supplies_a_uid_to_cleanup(self):
        trial = Trial()
        trial.run.kube = Mock(side_effect=[b'', TimeoutError('no acknowledgement')])
        with self.assertRaisesRegex(TimeoutError, 'no acknowledgement'):
            trial.measure([])
        self.assertTrue(trial.run.attempted)
        self.assertIsNone(trial.run.job_uid)
        with self.assertRaisesRegex(ValueError, 'unconfirmed'):
            trial.run.cleanup()
        self.assertEqual(trial.run.kube.call_count, 2)

    def test_deadline_and_clock_failures_keep_the_confirmed_job_and_raw_times(self):
        for stamps in ([False, 200], [0, 200], [200, 200],
                       [100, 200, 199, 300], [100, 200, 300, 300],
                       [100, 180000000100], [100, 200, 300, 180000000100]):
            trial = Trial()
            trial.readings = list(stamps)
            with self.subTest(stamps=stamps), self.assertRaises((ValueError, TimeoutError)):
                trial.measure(trial.rows)
            self.assertEqual(trial.run.job_uid, trial.job['metadata']['uid'])
            self.assertTrue(trial.run.attempted)
            self.assertIsNone(trial.run.phase_deadline)
            intervals = trial.saved['owner-clock.json']['intervals']
            raw = [t[k] for t in intervals for k in ('before_ns', 'after_ns')]
            self.assertEqual(raw, stamps)
            if len(stamps) > 2:
                self.assertEqual(len(trial.run.cids), 100)

    def test_poll_count_and_minimum_interval_are_independent_bounds(self):
        for stamps in ([1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 500000005, 500000006]):
            trial = Trial()
            trial.readings = list(stamps)
            with (patch.object(timing, 'MAX_POLLS', 2),
                  self.assertRaises((ValueError, TimeoutError))):
                trial.measure([], [], trial.rows)
            self.assertEqual(len(trial.polls), 1)

    def test_clock_failure_at_end_of_list_keeps_all_owned_identities(self):
        trial = Trial()
        trial.run.stamp = Mock(side_effect=[100, 200, 300, OSError('clock unavailable')])
        with self.assertRaisesRegex(OSError, 'clock unavailable'):
            trial.measure(trial.rows)
        self.assertEqual(len(trial.run.pod_names), 100)
        self.assertEqual(len(trial.run.cids), 100)

    def test_inconsistent_second_page_is_never_complete(self):
        trial = Trial()
        trial.broken_page = True
        with self.assertRaisesRegex(ValueError, 'resourceVersion'):
            trial.measure(trial.rows)
        self.assertEqual(trial.run.job_uid, trial.job['metadata']['uid'])

    def test_repeated_revisions_must_describe_the_same_list_and_pod_content(self):
        trial = Trial()
        trial.versions = ['a', 'a', 'b']
        trial.readings.extend([1000000503, 1000000504])
        data = trial.measure(trial.rows[:-1], trial.rows[:-1][::-1], trial.rows)
        self.assertEqual([p['running'] for p in data['polls']], [99, 99, 100])
        trial = Trial()
        trial.versions = ['a', 'a']
        with self.assertRaisesRegex(ValueError, 'resourceVersion'):
            trial.measure(trial.rows[:-1], trial.rows)
        trial = Trial()
        early = deepcopy(trial.rows[:-1])
        early[0]['status'].update(phase='Pending', containerStatuses=[])
        with self.assertRaisesRegex(ValueError, 'resourceVersion'):
            trial.measure(early, trial.rows)

    def test_clock_read_failure_after_submit_keeps_confirmed_ownership(self):
        trial = Trial()
        trial.run.stamp = Mock(side_effect=[100, OSError('clock unavailable')])
        with self.assertRaisesRegex(OSError, 'clock unavailable'):
            trial.measure(trial.rows)
        self.assertEqual(trial.run.job_uid, trial.job['metadata']['uid'])
        self.assertEqual(trial.saved['owner-clock.json']['intervals'],
                         [{'first_command': 9, 'last_command': 9, 'before_ns': 100}])

    def test_clock_write_failure_cannot_mask_an_existing_failure(self):
        for late in (False, True):
            trial = Trial()
            trial.run.save = Mock(side_effect=OSError('no space'))
            if late:
                trial.readings[3] = 180000000100
            with self.assertRaises(TimeoutError if late else OSError) as caught:
                trial.measure(trial.rows)
            if late:
                self.assertIn('OSError', caught.exception.__notes__[0])
            self.assertEqual(trial.run.job_uid, trial.job['metadata']['uid'])
