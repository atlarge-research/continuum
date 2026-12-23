"""Verify simultaneous stock worker groups without starting infrastructure."""

import json
import importlib
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest
import shutil
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from modules.benchmarks.image_classification import runtime
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.workload_fixtures import pinned_classification
from tests.unit.test_classification_resources import options as resource_options
from tests.unit import test_scoped_image_classification as native_fixture
from tests.unit import test_benchmark_result_bundle as bundle_fixture
from modules.benchmarks import result_bundle


def prepared_case(workers, publishers, *, split_match=None):
    """Compose cloud and endpoint groups, optionally split over two cloud clusters."""
    settings = json.loads(prepare_lock(pinned_classification()).serialized)[
        'payload']['settings']
    experiment, environment, software = _intent(settings)
    for document, kind in ((experiment, 'Experiment'), (environment, 'Environment'),
                           (software, 'Software')):
        document.update(schema_version=1, kind='Continuum' + kind)
    experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
    for cluster in experiment['infrastructure']['clusters']:
        cloud = cluster['tier'] == 'cloud'
        cluster['resources']['vms']['count'] = workers + 1 if cloud else publishers
        cluster['resources']['vms']['spec'].update(cores=4 if cloud else 1,
                                                  memory_gb=4 if cloud else 1)
    if split_match is not None:
        clusters = experiment['infrastructure']['clusters']
        first = next(cluster for cluster in clusters if cluster['tier'] == 'cloud')
        extra = deepcopy(first)
        first['resources']['vms']['count'] -= 1
        extra['id'] = 'cloud-2'
        extra['resources']['vms']['count'] = 1
        clusters.append(extra)
        software['software']['modules'][0]['assign_to'] = {'match': {'tier': 'cloud'}}
        experiment['benchmark']['assign_to'] = {'match': split_match}
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for name, value in (('experiment', experiment), ('environment', environment),
                            ('software', software)):
            (root / (name + '.yaml')).write_text(yaml.safe_dump(value))
        return prepare_lock(resolve_experiment(root / 'experiment.yaml'))


class DistributedClassificationTests(unittest.TestCase):
    """Equal contiguous groups preserve the retained publisher-to-worker contract."""

    def test_resolved_small_and_largest_selected_cloud_groups(self):
        for workers, publishers in ((1, 2), (2, 4), (10, 40)):
            with self.subTest(workers=workers, publishers=publishers):
                prepared = prepared_case(workers, publishers)
                _owner, controller, groups, declarations, _options = runtime._planned_groups(
                    prepared.experiment, prepared.plan)
                self.assertEqual(controller, 1)
                self.assertEqual(len(groups), workers)
                self.assertEqual(tuple(worker for worker, _ in groups), tuple(range(2, workers + 2)))
                self.assertEqual(tuple(vm_id for _, ids in groups for vm_id in ids),
                                 tuple(range(workers + 2, workers + publishers + 2)))
                self.assertEqual({len(ids) for _, ids in groups}, {publishers // workers})
                self.assertEqual(declarations['subscriber'].target_vm_ids,
                                 tuple(worker for worker, _ in groups))
                runtime.preflight(prepared)
                if workers == 10:
                    self.assertEqual(len(prepared.experiment.infrastructure.resources), 51)
                    self.assertEqual(sum(vm.spec.cores for vm in
                                         prepared.experiment.infrastructure.resources), 84)

    def test_cloud_selector_must_cover_workers_across_clusters(self):
        """One worker selected by a valid cluster name cannot stand in for two."""
        root = Path(__file__).resolve().parents[2]
        complete = prepared_case(2, 2, split_match={'role': 'worker'})
        load_benchmark_runtime(complete, repo_root=root)
        partial = prepared_case(2, 2, split_match={'cluster': 'cloud-1'})
        self.assertEqual(partial.experiment.benchmark.assigned_vm_ids, (1, 2))
        with self.assertRaisesRegex(ValueError, 'all workers'):
            load_benchmark_runtime(partial, repo_root=root)

    def test_unequal_empty_and_excess_groups_are_rejected_before_runtime(self):
        for workers, publishers in ((2, 3), (2, 18), (11, 22), (10, 41), (1, 9), (2, 0)):
            with self.subTest(workers=workers, publishers=publishers), self.assertRaises(ValueError):
                runtime.preflight(prepared_case(workers, publishers))

    def test_all_publishers_start_before_wait_and_every_group_cleans_after_failure(self):
        grouped = importlib.import_module(
            'modules.benchmarks.image_classification.distributed_runtime')
        events, runs = [], []
        def factory(directory, scope, deployment, forwards, token, *, artifact_prefix):
            run = Mock(scope=scope, artifacts={}, images=[], placements=[],
                       artifact_prefix=artifact_prefix)
            vm_id = scope.worker.vm_id
            for name in ('prepare', 'create_publishers', 'ready', 'start_publishers', 'collect'):
                getattr(run, name).side_effect = lambda *args, _name=name: (
                    events.append((_name, vm_id)) or [])
            def fail(_deadline):
                events.append(('wait_complete', vm_id))
                raise RuntimeError('owned workload failed')
            run.wait_complete.side_effect = fail
            def collect():
                events.append(('collect', vm_id))
                if vm_id == 2:
                    raise RuntimeError('partial native collection failed')
                return []
            def cleanup():
                events.append(('cleanup', vm_id))
                if vm_id == 2:
                    raise RuntimeError('cleanup uncertain')
                return []
            run.collect.side_effect = collect
            run.cleanup.side_effect = cleanup
            run.measurement_components.return_value = []
            runs.append(run)
            return run
        scopes = tuple(SimpleNamespace(worker=SimpleNamespace(vm_id=vm_id),
            endpoints=(SimpleNamespace(vm_id=vm_id + 2),),
            options={**resource_options(), 'duration': 30, 'frequency': 5}) for vm_id in (2, 3))
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ('a' * 32)
            directory.mkdir(mode=0o700)
            with patch.object(grouped, '_scopes', return_value=scopes), \
                 patch.object(runtime, '_Run', side_effect=factory), \
                 self.assertRaisesRegex(runtime.BenchmarkFailure, 'owned workload failed') as raised:
                grouped.run_benchmark(None, None, None, None, (), None, directory)
        first_wait = events.index(('wait_complete', 2))
        self.assertEqual([item for item in events[:first_wait] if item[0] == 'start_publishers'],
                         [('start_publishers', 2), ('start_publishers', 3)])
        self.assertLess(max(index for index, item in enumerate(events) if item[0] == 'ready'),
                        min(index for index, item in enumerate(events) if item[0] == 'start_publishers'))
        self.assertEqual([item for item in events if item[0] == 'collect'], [('collect', 2), ('collect', 3)])
        self.assertEqual([item for item in events if item[0] == 'cleanup'], [('cleanup', 2), ('cleanup', 3)])
        self.assertEqual(raised.exception.evidence.cleanup, 'failed')
        self.assertIn('cleanup uncertain', raised.exception.evidence.cleanup_detail)
        self.assertIn('partial native collection failed',
                      '\n'.join(raised.exception.__cause__.__notes__))

    def test_normal_benchmark_dispatch_selects_grouped_executor(self):
        grouped = importlib.import_module(
            'modules.benchmarks.image_classification.distributed_runtime')
        prepared = prepared_case(2, 4)
        with patch.object(grouped, 'run_benchmark', return_value='grouped') as execute:
            result = runtime.run_benchmark(prepared.experiment, prepared.plan, None, None,
                                            (), None, Path('unused'))
        self.assertEqual(result, 'grouped')
        execute.assert_called_once()

    def test_grouped_native_counts_and_measurements_survive_moving_the_bundle(self):
        """Real grouped extraction uses fake native bytes, never physical qualification."""
        grouped = importlib.import_module(
            'modules.benchmarks.image_classification.distributed_runtime')
        source_image = bundle_fixture._result()['observed_images'][0]
        image = SimpleNamespace(immutable_ref=source_image['staged_ref'], identity=SimpleNamespace(
            manifest_digest=source_image['manifest_digest'], config_digest=source_image['config_digest']))
        images = {role: (SimpleNamespace(source_ref=source_image['source_ref']), image)
                  for role in ('subscriber', 'publisher')}
        scopes = tuple(SimpleNamespace(controller=None,
            worker=SimpleNamespace(vm_id=vm_id, name=f'worker{vm_id}_user', uuid=f'uuid-{vm_id}'),
            endpoints=(SimpleNamespace(vm_id=vm_id + 2, name=f'endpoint{vm_id + 2}_user',
                                       uuid=f'endpoint-uuid-{vm_id}'),),
            options={**resource_options(), 'duration': 1, 'frequency': 2}, images=images)
            for vm_id in (2, 3))
        job_names, worker_labels = [], []
        def prepare(run):
            job_names.append(run.job['metadata']['name'])
            worker_labels.append(run.job['metadata']['labels']['continuum.io/worker-vm-id'])
            run.cri_id = f'{run.scope.worker.vm_id:064x}'
            run.observe('subscriber', run.scope.worker, source_image['config_digest'])
        def create(run):
            for publisher in run.publishers:
                publisher.container_id = f'{publisher.guest.vm_id + 100:064x}'
                publisher.verified = True
                run.observe('publisher', publisher.guest, source_image['config_digest'])
        def collect(run):
            for role in runtime._expected_roles(run.scope.endpoints):
                if role in grouped._DERIVED or role in run.artifacts:
                    continue
                if role == 'subscriber.cri':
                    raw = ''.join(line.partition(' ')[0] + ' stdout F ' + line.partition(' ')[2]
                                  + '\n' for line in native_fixture._worker_logs()).encode()
                elif role.endswith('.stdout') and role.startswith('publisher.'):
                    raw = ('\n'.join(native_fixture._publisher_logs()) + '\n').encode()
                elif role == 'kernel_resources.json':
                    raw = json.dumps(run.kernel_summary()).encode()
                else:
                    raw = b'{"synthetic_native_fixture":true}\n'
                run.save(role, raw)
            return []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / ('a' * 32)
            directory.mkdir(mode=0o700)
            with patch.object(grouped, '_scopes', return_value=scopes), \
                 patch.object(runtime._Run, 'prepare', prepare), \
                 patch.object(runtime._Run, 'create_publishers', create), \
                 patch.object(runtime._Run, 'ready'), \
                 patch.object(runtime._Run, 'start_publishers'), \
                 patch.object(runtime._Run, 'wait_complete'), \
                 patch.object(runtime._Run, 'collect', collect), \
                 patch.object(runtime._Run, 'cleanup', return_value=[]):
                completed = grouped.run_benchmark(None, None, None, None, (), None, directory)
            self.assertEqual(completed.status, 'succeeded')
            self.assertEqual(len(set(job_names)), 2)
            self.assertEqual(worker_labels, ['2', '3'])
            self.assertEqual(completed.counts['subscriber.processed'], 4)
            self.assertEqual(completed.counts['subscriber.2.processed'], 2)
            self.assertEqual(completed.counts['subscriber.3.processed'], 2)
            result = bundle_fixture._result()
            result.update(procedure_id='image_classification', resolved_inputs=completed.resolved_inputs,
                observed_images=list(completed.images), placements=list(completed.placements),
                counts=completed.counts, metrics=completed.metrics)
            bundle = directory
            lock = prepared_case(2, 2).serialized
            (bundle / 'experiment_lock.json').write_bytes(lock)
            result['lock_sha256'] = 'sha256:' + hashlib.sha256(lock).hexdigest()
            result_bundle.write_result_bundle(bundle, result=result,
                expected_artifact_roles=(*completed.expected_artifact_roles, 'experiment.lock'),
                artifact_paths={**completed.artifacts, 'experiment.lock': 'experiment_lock.json'})
            moved = root / 'moved'
            shutil.move(bundle, moved)
            from tests.unit.fast_fixtures import load_project
            analysis = load_project('fastcontinuum-2023')
            observed_result, metadata, rows = analysis.read_measurements(moved)
            self.assertEqual(set(metadata['components']), {
                'subscriber.2', 'subscriber.3', 'publisher.4', 'publisher.5'})
            self.assertEqual(sum(row['metric'] == 'service' for row in rows), 4)
            def select(current):
                raw = json.dumps(current).encode()
                (moved / 'result.json').write_bytes(raw)
                protocol = {key: current[key] for key in (
                    'resolved_inputs', 'placements', 'observed_images')}
                protocol.update(expected_component_counts=metadata['expected_component_counts'],
                                configured_demand=metadata['configured_demand'], worker_processes=2)
                evidence = {'run_id': current['run_id'], 'result_sha256': analysis.digest(raw),
                            'lock_sha256': current['lock_sha256'], 'protocol': protocol}
                evidence_raw = json.dumps(evidence).encode()
                (root / 'evidence.json').write_bytes(evidence_raw)
                selected = {'run_id': current['run_id'], 'directory': 'moved',
                    'result_sha256': analysis.digest(raw), 'producers': {},
                    'evidence': {'path': 'evidence.json', 'sha256': analysis.digest(evidence_raw)}}
                with patch.object(analysis, 'producer_binding', return_value={'synthetic': True}):
                    return analysis._run(root, selected, protocol, ['service_ms'], {
                        'target': {'frequency_hz': 2, 'publishers': 2, 'workers': 2}})
            self.assertIn('service_ms', select(observed_result)['metrics'])
            changed = deepcopy(observed_result)
            changed['counts']['subscriber.2.processed'] = 1
            with self.assertRaisesRegex(ValueError, 'per-worker completion'):
                select(changed)
            changed = deepcopy(observed_result)
            binding = changed['artifacts']['groups.json']
            group_path = moved / binding['path']
            groups = json.loads(group_path.read_bytes())
            groups['groups'][0]['publisher_vm_ids'] = [5]
            raw = json.dumps(groups).encode()
            group_path.write_bytes(raw)
            binding.update(sha256='sha256:' + hashlib.sha256(raw).hexdigest(), size=len(raw))
            with self.assertRaisesRegex(ValueError, 'group mapping'):
                select(changed)
