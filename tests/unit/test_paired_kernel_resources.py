"""The shared Docker observer checks both Mist allocations with the real verifier."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from modules.benchmarks.image_classification import paired_runtime as paired
from tests.unit import test_kernel_resources
from tests.unit import test_paired_image_classification as paired_fixture


class PairedKernelResourcesTests(unittest.TestCase):
    """Use synthetic kernel files but the actual process/cgroup policy verifier."""

    def setUp(self):
        self.fixture = test_kernel_resources.KernelResourcesTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        prepared = paired_fixture.prepared_pair()
        deployment, _staged, forwards = paired_fixture.deployment_inputs(prepared)
        deployment.guest_release = '22.04'
        self.containers = tuple(paired._Container(role, deployment.bindings[index], role, {},
            cid=self.fixture.cid) for role, index in (('subscriber', 1), ('publisher', 0)))
        self.run = paired._Run(Path('/unused'), deployment, forwards, {},
                               prepared.experiment.benchmark.config, self.containers)
        self.native = {'Id': self.fixture.cid, 'Name': '/owned', 'Image': 'sha256:' + 'c' * 64,
                      'Config': {'Image': 'registry/owned@sha256:' + 'b' * 64, 'Labels': {}},
                      'State': {'Running': True, 'Status': 'running', 'Pid': 123,
                                'OOMKilled': False, 'ExitCode': 0}}

    def raw(self, container):
        """Encode this role's actual Docker cgroup and exact declared leaf limits."""
        raw = self.fixture.collect()
        raw['request'] = {'pid': 123, 'container_id': container.cid,
                          'runtime': 'docker', 'pod_uid': None}
        allocation = self.run.allocation(container)
        for key in ('before', 'after'):
            raw[key]['process']['cgroup'] = raw[key]['process']['cgroup'].replace(
                'cri-containerd-', 'docker-')
            for row in raw[key]['limits']:
                row['path'] = row['path'].replace('cri-containerd-', 'docker-')
            raw[key]['limits'][-1].update(cpu_max='50000 100000',
                                          memory_max=str(allocation['memory_bytes']))
        return raw

    def test_both_roles_verify_their_own_limits_and_mismatch_keeps_raw_failure(self):
        """A passing subscriber cannot qualify a publisher with a different allocation."""
        for container in self.containers:
            with patch.object(self.run, 'inspect', return_value=self.native), patch.object(
                    self.run, 'command', return_value=json.dumps(self.raw(container)).encode()):
                self.run.sample_kernel(container)
            sample = self.run.kernel_samples[container.prefix]
            self.assertEqual(sample['status'], 'observed')
            self.assertEqual(sample['proof']['memory_limit_bytes'],
                             self.run.allocation(container)['memory_bytes'])
        self.assertEqual(self.run.kernel_summary()['status'], 'complete')
        publisher = self.containers[1]
        wrong = self.raw(publisher)
        wrong['before']['limits'][-1]['cpu_max'] = '10000 100000'
        wrong['after'] = deepcopy(wrong['before'])
        with patch.object(self.run, 'inspect', return_value=self.native), patch.object(
                self.run, 'command', return_value=json.dumps(wrong).encode()), \
                self.assertRaises(ValueError):
            self.run.sample_kernel(publisher)
        self.assertEqual(self.run.kernel_summary()['status'], 'incomplete')
        self.assertIn('collector_raw', self.run.kernel_samples[publisher.prefix])

    def test_finite_exit_and_disappearance_remain_unobserved(self):
        """Neither a vanished process nor a clean finite exit establishes a kernel point."""
        container = self.containers[0]
        exited = deepcopy(self.native)
        exited['State'].update(Running=False, Status='exited', Pid=0)
        with patch.object(self.run, 'inspect', return_value=exited), \
             patch.object(self.run, 'command') as command:
            self.run.sample_kernel(container)
        command.assert_not_called()
        self.assertEqual(self.run.kernel_samples[container.prefix]['status'], 'unobserved')
        with patch.object(self.run, 'inspect', side_effect=[self.native, exited]), patch.object(
                self.run, 'command', return_value=json.dumps(self.raw(container)).encode()):
            self.run.sample_kernel(container)
        self.assertEqual(self.run.kernel_samples[container.prefix]['status'], 'unobserved')
        raw = self.raw(container)
        failure = {'kind': 'ContinuumGuestKernelResourceFailure', 'request': raw['request'],
                   'category': 'process_disappeared', 'detail': 'process files disappeared'}
        with patch.object(self.run, 'inspect', return_value=self.native), patch.object(
                self.run, 'command', return_value=json.dumps(failure).encode()):
            self.run.sample_kernel(container)
        self.assertEqual(self.run.kernel_samples[container.prefix]['status'], 'unobserved')
        self.assertIn('collector_raw', self.run.kernel_samples[container.prefix])

    def test_focal_reports_unsupported_without_kernel_commands(self):
        """The supported functional Focal procedure gains no unsupported resource verdict."""
        self.run.deployment.guest_release = '20.04'
        with patch.object(self.run, 'inspect') as inspect, patch.object(self.run, 'command') as command:
            for container in self.containers:
                self.run.sample_kernel(container)
        inspect.assert_not_called()
        command.assert_not_called()
        self.assertEqual({row['status'] for row in self.run.kernel_summary()['samples'].values()},
                         {'unsupported_cohort'})
