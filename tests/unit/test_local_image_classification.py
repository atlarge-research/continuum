"""One endpoint-local image family and independent finite local measurements."""

from dataclasses import replace
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from application.image_classification.src import knative_protocol
from modules.benchmarks.execution import BenchmarkFailure
from modules.benchmarks.image_classification import (
    local_measurements, local_runtime, paired_runtime, runtime)
from modules.benchmarks.result_bundle import load_result_bundle
from tests.unit import test_paired_image_classification as paired_fixture
from tests.unit import test_kernel_resources


def local_logs(count=60):
    fixture = knative_protocol.load_fixture(local_measurements.fixture_path())
    lines = []
    samples = list(reversed(fixture.samples))
    for sequence in range(count):
        sample = samples[sequence % len(samples)]
        row = {'sequence': sequence, 'sample': Path(sample.context_path).name,
               'predictions': [{'index': index, 'score': 0.9 - index / 10, 'label': str(index)}
                               for index in range(5)],
               'generated_ns': sequence * 1000, 'processing_started_ns': sequence * 1000 + 10,
               'completed_ns': sequence * 1000 + 100, 'clock': 'time.time_ns',
               'scope': 'same_guest_processes'}
        lines.append('2026-11-15T00:00:00Z LOCAL_RESULT ' + json.dumps(row))
    return ('\n'.join([*lines, f'Finished, processed {count} images']) + '\n').encode()


class LocalDockerTranscript(paired_fixture.DockerTranscript):
    """Reuse native transport responses while exercising the separate local policy."""

    def __init__(self, staged, failure=None, *, count=60):
        super().__init__(staged)
        self.images['publisher'] = self.images['combined']
        self.local_failure = failure
        self.count = count

    def capture(self, argv, payload, timeout):
        args = shlex.split(argv[-1])
        operation = args[1:3]
        if operation == ['container', 'logs']:
            self.commands.append((1, args))
            return 0, local_logs(self.count), b''
        if operation == ['container', 'inspect'] and self.started:
            self.records[1]['State'].update(Status='exited', Running=False, Pid=0)
            if self.local_failure == 'exit':
                self.records[1]['State']['ExitCode'] = 7
        answer = super().capture(argv, payload, timeout)
        if operation == ['container', 'create']:
            record = self.records[1]
            record['HostConfig']['NetworkMode'] = 'none'
            record['Config'].update(Cmd=['python3', '-u', 'combined.py'],
                                    Entrypoint=None, WorkingDir='/function')
            record['State'].update(Running=False, Pid=0)
            if self.local_failure == 'command':
                record['Config']['Cmd'] = ['sh']
            elif self.local_failure == 'environment':
                record['Config']['Env'].append('DURATION=999')
        return answer


class LocalClassificationTests(unittest.TestCase):
    def test_jammy_kernel_point_reuses_real_verifier_and_preserves_mismatch(self):
        fixture = test_kernel_resources.KernelResourcesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        prepared = paired_fixture.prepared_pair(local=True)
        deployment, _staged, forwards = paired_fixture.deployment_inputs(prepared)
        deployment.guest_release = '22.04'
        container = paired_runtime._Container('combined', deployment.bindings[0], 'local', {},
                                              cid=fixture.cid)
        run = local_runtime._Run(Path('/unused'), deployment, forwards, {},
                                prepared.experiment.benchmark.config, (container,))
        raw = fixture.collect()
        raw['request'] = {'pid': 123, 'container_id': fixture.cid,
                          'runtime': 'docker', 'pod_uid': None}
        for key in ('before', 'after'):
            raw[key]['process']['cgroup'] = raw[key]['process']['cgroup'].replace(
                'cri-containerd-', 'docker-')
            for row in raw[key]['limits']:
                row['path'] = row['path'].replace('cri-containerd-', 'docker-')
            raw[key]['limits'][-1].update(cpu_max='50000 100000', memory_max='536870912')
        native = {'Id': fixture.cid, 'Name': '/local', 'Image': 'sha256:' + 'c' * 64,
                  'Config': {'Image': 'registry/combined@sha256:' + 'b' * 64, 'Labels': {}},
                  'State': {'Running': True, 'Pid': 123, 'OOMKilled': False, 'ExitCode': 0,
                            'StartedAt': '2026-11-15T00:00:00Z'}}
        with mock.patch.object(run, 'inspect', return_value=native), \
             mock.patch.object(run, 'command', return_value=json.dumps(raw).encode()):
            run.sample_kernel(container)
        self.assertEqual(run.kernel_samples['combined']['status'], 'observed')
        self.assertEqual(run.kernel_samples['combined']['proof']['memory_limit_bytes'], 536870912)
        wrong = deepcopy(raw)
        wrong['before']['limits'][-1]['cpu_max'] = '10000 100000'
        wrong['after'] = deepcopy(wrong['before'])
        with mock.patch.object(run, 'inspect', return_value=native), \
             mock.patch.object(run, 'command', return_value=json.dumps(wrong).encode()), \
             self.assertRaises(ValueError):
            run.sample_kernel(container)
        self.assertEqual(run.kernel_samples['combined']['status'], 'failed')
        self.assertIn('collector_raw', run.kernel_samples['combined'])

    def run_case(self, failure=None):
        prepared = paired_fixture.prepared_pair(local=True)
        deployment, staged, forwards = paired_fixture.deployment_inputs(prepared)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / ('b' * 32)
        directory.mkdir(mode=0o700)
        transcript = LocalDockerTranscript(staged, failure)
        with mock.patch.object(paired_runtime, 'capture', side_effect=transcript.capture):
            try:
                evidence = runtime.run_benchmark(prepared.experiment, prepared.plan, deployment,
                                                 None, staged, forwards, directory)
            except BenchmarkFailure as error:
                evidence = error.evidence
        return directory, evidence, transcript, prepared

    def test_native_local_lifecycle_and_relocated_measurements(self):
        directory, evidence, transcript, prepared = self.run_case()
        self.assertEqual(evidence.status, 'succeeded')
        self.assertEqual(evidence.counts, {'combined.requested': 60, 'combined.processed': 60})
        self.assertEqual(transcript.records, {})
        creates = [args for _vm, args in transcript.commands if args[1:3] == ['container', 'create']]
        self.assertEqual(len(creates), 1)
        self.assertIn('--network=none', creates[0])
        (directory / 'experiment_lock.json').write_bytes(prepared.serialized)
        completion = SimpleNamespace(run_id='local-1', directory=directory,
            lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
            phase_completed='benchmark', benchmark=evidence, cleanup='verified',
            primary_failure=None, teardown_failure=None)
        runtime.finalize_result(completion)
        moved = directory.parent / 'moved'
        shutil.copytree(directory, moved)
        result, metadata, rows = local_measurements.read_measurements(moved)
        self.assertTrue(result['acceptance']['passed'])
        self.assertEqual(len(rows), 60)
        self.assertEqual(metadata['processed'], 60)
        (moved / evidence.artifacts['combined.stdout']).write_bytes(b'changed')
        with self.assertRaises(ValueError):
            local_measurements.read_measurements(moved)

    def test_native_policy_failure_stops_before_start_and_cleans_owned_container(self):
        for failure in ('command', 'environment'):
            with self.subTest(failure=failure):
                _directory, evidence, transcript, _prepared = self.run_case(failure)
                self.assertNotEqual(evidence.status, 'succeeded')
                self.assertEqual(transcript.started, set())
                self.assertEqual(transcript.records, {})

    def test_unsuccessful_native_exit_is_preserved_and_cleaned(self):
        _directory, evidence, transcript, _prepared = self.run_case('exit')
        self.assertNotEqual(evidence.status, 'succeeded')
        self.assertEqual(evidence.cleanup, 'succeeded')
        self.assertEqual(transcript.records, {})

    def test_early_finalization_selects_combined_obligations_from_lock(self):
        directory, _evidence, _transcript, prepared = self.run_case()
        (directory / 'experiment_lock.json').write_bytes(prepared.serialized)
        completion = SimpleNamespace(run_id='local-before-benchmark', directory=directory,
            lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
            phase_completed='software', benchmark=None, cleanup='verified',
            primary_failure=RuntimeError('before benchmark'), teardown_failure=None)
        result = load_result_bundle(runtime.finalize_result(completion).parent)
        self.assertIn('combined.created.json', result['expected_artifact_roles'])
        self.assertNotIn('publisher.1.created.json', result['expected_artifact_roles'])

    def test_records_reject_missing_summary_changed_sequence_and_reversed_clock(self):
        fixture = knative_protocol.load_fixture(local_measurements.fixture_path())
        raw = local_logs()
        for changed in (raw.replace(b'Finished, processed 60 images', b''),
                        raw.replace(b'"sequence": 1,', b'"sequence": 0,'),
                        raw.replace(b'"completed_ns": 100,', b'"completed_ns": 0,')):
            with self.subTest(changed=changed[:100]), self.assertRaises(ValueError):
                local_measurements.extract(changed, 60, fixture, {})

    def test_public_one_endpoint_combined_plan_has_exact_image_and_normal_dispatch(self):
        prepared = paired_fixture.prepared_pair(local=True)
        self.assertEqual(len(prepared.experiment.infrastructure.resources), 1)
        self.assertEqual([(image.role, image.target_vm_ids)
                          for image in prepared.plan.phases[-1].images], [('combined', (1,))])
        runtime.preflight(prepared)

    def test_extra_guest_or_incomplete_local_assignment_fails_pure_admission(self):
        prepared = paired_fixture.prepared_pair(local=True)
        original = prepared.experiment
        variants = (
            replace(original, benchmark=replace(original.benchmark, assigned_vm_ids=())),
            replace(original, infrastructure=replace(original.infrastructure, resources=(
                *original.infrastructure.resources,
                replace(original.infrastructure.resources[0], vm_id=2, index_in_cluster=1)))),
        )
        for experiment in variants:
            with self.subTest(experiment=experiment), self.assertRaises(ValueError):
                runtime.preflight(replace(prepared, experiment=experiment))
