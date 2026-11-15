"""Bind MQTT kernel points to admitted native processes without runtime effects."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.benchmarks.image_classification import runtime
from tests.unit.test_classification_resources import options
from tests.unit import test_kernel_resources


class ClassificationKernelObservationsTests(unittest.TestCase):
    """Real kernel verification consumes lightweight synthetic proc/cgroup observations."""

    def setUp(self):
        self.fixture = test_kernel_resources.KernelResourcesTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'benchmark').mkdir()
        self.guest = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2', uuid='guest-uuid')
        self.scope = SimpleNamespace(kernel_cohort=True, worker=self.guest, endpoints=(),
                                     options=options(1, 1))
        self.run = runtime._Run(self.root, self.scope, None, None, 'a' * 32)
        self.native = {'status': {'id': self.fixture.cid, 'metadata': {'name': 'subscriber'},
            'labels': {'io.kubernetes.pod.uid': self.fixture.pod},
            'imageRef': 'sha256:' + 'b' * 64, 'logPath': '/owned/log'}, 'info': {'pid': 123}}

    def sample(self, *, record=None, after=None):
        raw = self.fixture.collect() if record is None else record
        native = self.native if after is None else after
        with patch.object(self.run, 'command', side_effect=[
                json.dumps(raw).encode(), json.dumps(native).encode()]) as command:
            self.run.sample_kernel('subscriber', self.guest, self.fixture.cid,
                                   json.dumps(self.native).encode(), pod_uid=self.fixture.pod)
        return command

    def test_subscriber_has_one_real_verified_point_with_raw_binding(self):
        command = self.sample()
        observed = self.run.kernel_samples['subscriber']
        self.assertEqual(observed['status'], 'observed')
        self.assertEqual(observed['vm_id'], 2)
        self.assertEqual(observed['proof']['cpu_quota_us'], 100000)
        self.assertEqual(observed['proof']['memory_limit_bytes'], 2**30)
        self.assertEqual(json.loads(observed['collector_raw'])['request'], self.fixture.request)
        self.assertEqual(json.loads(observed['after_raw']), self.native)
        self.assertEqual(command.call_count, 2)
        with patch.object(self.run, 'command') as again:
            self.run.sample_kernel('subscriber', self.guest, self.fixture.cid,
                                   json.dumps(self.native).encode(), pod_uid=self.fixture.pod)
        again.assert_not_called()

    def test_wrong_policy_or_replaced_pid_is_fatal_with_partial_evidence(self):
        wrong = self.fixture.collect()
        wrong['before']['limits'][-1]['cpu_max'] = '50000 100000'
        wrong['after'] = deepcopy(wrong['before'])
        with self.assertRaisesRegex(ValueError, 'limits'):
            self.sample(record=wrong)
        self.assertEqual(self.run.kernel_samples['subscriber']['status'], 'failed')
        self.assertIn('collector_raw', self.run.kernel_samples['subscriber'])
        self.run.kernel_samples.clear()
        changed = deepcopy(self.native)
        changed['info']['pid'] = 124
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.sample(after=changed)
        self.assertIn('after_raw', self.run.kernel_samples['subscriber'])

    def test_disappeared_process_is_unobserved_and_invalid_collector_is_fatal(self):
        failure = {'kind': 'ContinuumGuestKernelResourceFailure',
                   'request': self.fixture.request, 'category': 'process_disappeared',
                   'detail': 'native process files disappeared'}
        self.sample(record=failure)
        self.assertEqual(self.run.kernel_samples['subscriber']['status'], 'unobserved')
        self.run.kernel_samples.clear()
        failure['category'] = 'invalid_observation'
        with self.assertRaisesRegex(ValueError, 'validation failed'):
            self.sample(record=failure)
        self.assertEqual(self.run.kernel_samples['subscriber']['status'], 'failed')

    def test_unqualified_cohort_never_runs_the_collector(self):
        self.scope.kernel_cohort = False
        with patch.object(self.run, 'command') as command:
            self.run.sample_kernel('subscriber', self.guest, self.fixture.cid,
                                   json.dumps(self.native).encode(), pod_uid=self.fixture.pod)
        command.assert_not_called()
        summary = self.run.kernel_summary()
        self.assertEqual(summary['status'], 'incomplete')
        self.assertEqual(summary['samples']['subscriber']['status'], 'unsupported_cohort')

    def test_running_publisher_reuses_real_verification_and_exited_one_is_unobserved(self):
        cid, ref = self.fixture.cid, 'registry.example/publisher@sha256:' + 'b' * 64
        image = SimpleNamespace(immutable_ref=ref)
        self.scope.images = {'publisher': (None, image)}
        self.scope.endpoints = (self.guest,)
        publisher = runtime._Publisher(self.guest, 'owned-publisher', 'sha256:' + 'c' * 64,
                                       cid, attempted=True)
        before = {'Id': cid, 'Name': '/owned-publisher', 'Image': publisher.image_id,
            'Config': {'Image': ref, 'Labels': self.run.publisher_labels(publisher)},
            'HostConfig': {'Memory': 2**30, 'NanoCpus': 10**9, 'CpuQuota': 0, 'CpuPeriod': 0},
            'State': {'Running': True, 'Pid': 123, 'OOMKilled': False, 'ExitCode': 0}}
        raw = self.fixture.collect()
        raw['request'] = {'pid': 123, 'container_id': cid, 'runtime': 'docker', 'pod_uid': None}
        for key in ('before', 'after'):
            raw[key]['process']['cgroup'] = raw[key]['process']['cgroup'].replace(
                'cri-containerd-', 'docker-')
            for row in raw[key]['limits']:
                row['path'] = row['path'].replace('cri-containerd-', 'docker-')
        with patch.object(self.run, 'docker', return_value=json.dumps([before]).encode()), \
             patch.object(self.run, 'command', side_effect=[
                 json.dumps(raw).encode(), json.dumps([before]).encode()]):
            self.run.inspect_publisher(publisher, policy=True)
        sample = self.run.kernel_samples['publisher.2']
        self.assertEqual(sample['status'], 'observed')
        self.assertEqual(sample['request']['runtime'], 'docker')
        self.assertEqual(sample['proof']['memory_limit_bytes'], 2**30)
        self.run.kernel_samples.clear()
        after = deepcopy(before)
        after['State'].update(Running=False, Status='exited', Pid=0)
        with patch.object(self.run, 'docker', return_value=json.dumps([before]).encode()), \
             patch.object(self.run, 'command', side_effect=[
                 json.dumps(raw).encode(), json.dumps([after]).encode()]):
            self.run.inspect_publisher(publisher, policy=True)
        self.assertEqual(self.run.kernel_samples['publisher.2']['status'], 'unobserved')
        self.run.kernel_samples.clear()
        for change in ({'OOMKilled': True}, {'ExitCode': 1},
                       {'OOMKilled': True, 'Running': True, 'Status': 'running', 'Pid': 123}):
            failed = deepcopy(after)
            failed['State'].update(change)
            with self.subTest(change=change), \
                 patch.object(self.run, 'docker', return_value=json.dumps([before]).encode()), \
                 patch.object(self.run, 'command', side_effect=[
                     json.dumps(raw).encode(), json.dumps([failed]).encode()]):
                with self.assertRaisesRegex(ValueError, 'OOM|unsuccessful'):
                    self.run.inspect_publisher(publisher, policy=True)
            self.assertEqual(self.run.kernel_samples['publisher.2']['status'], 'failed')
            self.assertIn('after_raw', self.run.kernel_samples['publisher.2'])
            self.run.kernel_samples.clear()
        before['State'].update(Running=False, Pid=0)
        with patch.object(self.run, 'docker', return_value=json.dumps([before]).encode()), \
             patch.object(self.run, 'command') as command:
            self.run.inspect_publisher(publisher, policy=True)
        command.assert_not_called()
        self.assertEqual(self.run.kernel_summary()['samples']['publisher.2']['status'], 'unobserved')

    def test_oom_and_partial_collection_keep_raw_failure_without_claiming_coverage(self):
        raw = self.fixture.collect()
        raw['usage']['memory_events'] = 'oom_kill 1\n'
        with self.assertRaisesRegex(ValueError, 'OOM'):
            self.sample(record=raw)
        self.assertEqual(self.run.collect(), [])
        receipt = json.loads((self.root / 'benchmark/kernel_resources.json').read_bytes())
        self.assertEqual(receipt['status'], 'incomplete')
        self.assertEqual(receipt['samples']['subscriber']['status'], 'failed')
        self.assertIn('collector_raw', receipt['samples']['subscriber'])

    def test_missing_native_pid_preserves_raw_identity_before_any_guest_command(self):
        del self.native['info']['pid']
        with patch.object(self.run, 'command') as command, self.assertRaises(KeyError):
            self.run.sample_kernel('subscriber', self.guest, self.fixture.cid,
                                   json.dumps(self.native).encode(), pod_uid=self.fixture.pod)
        command.assert_not_called()
        self.assertEqual(self.run.kernel_samples['subscriber']['status'], 'failed')
        self.assertIn('before_raw', self.run.kernel_samples['subscriber'])
