"""Maintained translation contracts, exercised without models, containers or guests."""

# Exercise the intentionally internal lifecycle and fixture construction seams directly.
# pylint: disable=protected-access

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from input.configuration.image_requirements import expected_source_manifest_digest
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.text_translation import runtime
from modules.benchmarks.text_translation.fixture import FIXTURE, PINS
from modules.benchmarks.image_classification import runtime as mqtt
from modules.benchmarks import result_bundle
from modules.benchmarks.execution import BenchmarkFailure
from tests.unit.workload_fixtures import pinned_classification
from tests.unit import test_benchmark_result_bundle as bundle_fixture
from tests.unit import test_scoped_image_classification as lifecycle_fixture


def documents():
    """Use the real closed YAML composition and selected software/image contracts."""
    settings = json.loads(prepare_lock(pinned_classification()).serialized)[
        'payload']['settings']
    experiment, environment, software = _intent(settings)
    for document, kind in ((experiment, 'Experiment'), (environment, 'Environment'),
                           (software, 'Software')):
        document.update(kind='Continuum'+kind, schema_version=1)
    experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
    for cluster in experiment['infrastructure']['clusters']:
        if cluster['tier'] == 'endpoint':
            cluster['resources']['vms']['count'] = 1
    stage = experiment['benchmark']
    stage.update(type='text_translation', id='translate')
    stage['config'].update(frequency=10, duration=1, image_pins=deepcopy(PINS))
    return experiment, environment, software


def resolve(root, docs):
    """Resolve the same three closed YAML documents used by the CLI."""
    for name, document in zip(('experiment', 'environment', 'software'), docs):
        (root/(name+'.yaml')).write_text(yaml.safe_dump(document), encoding='utf-8')
    return prepare_lock(resolve_experiment(root/'experiment.yaml'))


class ScopedTextTranslationTests(unittest.TestCase):
    """Validate exact inputs and outputs through the maintained module boundary."""

    def test_real_yaml_dispatch_preserves_published_pair_and_divided_pacing(self):
        """Planning retains the exact published image aliases and effective frequency."""
        with tempfile.TemporaryDirectory() as temporary:
            prepared = resolve(Path(temporary), documents())
            runtime.preflight(prepared)
        self.assertEqual(prepared.experiment.benchmark.descriptor.name, 'text_translation')
        self.assertEqual(runtime.expected_count(prepared.experiment.benchmark.config), 1)
        self.assertEqual({image.local_name for image in prepared.plan.image_declarations
                          if image.owner == 'benchmark.stage:translate'}, {
                              'text_translation_publisher_en-nl-8aad73b-r1',
                              'text_translation_subscriber_en-nl-8aad73b-r1'})

    def test_fixture_binds_actual_baked_corpus_prefix_bytes(self):
        """Keep the predeclared input tied to the shipped source corpus bytes."""
        corpus = Path(__file__).resolve().parents[2]/(
            'application/text_translation/src/publisher/src/crime_and_punishment.txt')
        raw = corpus.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), FIXTURE['corpus_sha256'])
        self.assertEqual([line.strip() for line in raw.decode('utf-8').splitlines()],
                         [row['input'] for row in FIXTURE['entries']])
        self.assertEqual(len(FIXTURE['entries']), 53)

    def test_full_corpus_yaml_preserves_published_pacing_and_refuses_overflow(self):
        """The selected 530-second case covers all 53 corpus entries once."""
        with tempfile.TemporaryDirectory() as temporary:
            docs = documents()
            docs[0]['benchmark']['config'].update(frequency=1, duration=530)
            prepared = resolve(Path(temporary), docs)
            runtime.preflight(prepared)
            self.assertEqual(runtime.expected_count(prepared.experiment.benchmark.config), 53)

    def test_reference_provenance_binds_recipe_runtime_and_packaged_model_lock(self):
        """Keep the offline reference bound to executable source and locked model assets."""
        root = Path(__file__).resolve().parents[2]
        reference = FIXTURE['reference']
        recipe_root = root/'modules/benchmarks/text_translation'
        for name, digest in reference['recipes_sha256'].items():
            with self.subTest(recipe=name):
                self.assertEqual(hashlib.sha256((recipe_root/name).read_bytes()).hexdigest(),
                                 digest)
        subscriber = root/'application/text_translation/src/subscriber'
        self.assertEqual(hashlib.sha256((subscriber/'src/translation_runtime.py').read_bytes())
                         .hexdigest(), reference['runtime_sha256'])
        lock_path = subscriber/'model.lock.json'
        lock = json.loads(lock_path.read_bytes())
        self.assertEqual(lock['model']['repository'], FIXTURE['model'])
        self.assertEqual(lock['model']['revision'], FIXTURE['model_revision'])
        expected = {row['filename']: row['sha256'] for row in lock['artifacts']}
        expected['model.lock.json'] = hashlib.sha256(lock_path.read_bytes()).hexdigest()
        self.assertEqual(reference['reference_observations']['model_files'], expected)

    def test_portable_image_pins_keep_index_leaf_and_config_distinct(self):
        """Only the existing trusted mapping admits an index paired with another digest."""
        for role, pin in PINS.items():
            leaf = expected_source_manifest_digest(pin['source_ref'])
            image = {'role': role, 'vm_id': 3, **pin,
                     'manifest_digest': leaf, 'staged_ref': '127.0.0.1:15300/image@'+leaf,
                     'observed_image_id': pin['config_digest']}
            result_bundle._check_image(image)
            variants = (
                {**image, 'config_digest': 'sha256:'+'f'*64},
                {**image, 'manifest_digest': pin['source_ref'].partition('@')[2]},
                {**image, 'source_ref': pin['source_ref'].replace('redplanet00/', 'foreign/')},
            )
            for changed in variants:
                with self.subTest(role=role, changed=changed), self.assertRaises(ValueError):
                    result_bundle._check_image(changed)
        digest = 'sha256:'+'a'*64
        for ref in ('127.0.0.1:15300/source@'+digest, 'oci-archive:/tmp/source.tar@'+digest):
            self.assertEqual(expected_source_manifest_digest(ref), digest)
        self.assertIsNone(expected_source_manifest_digest('example/image:tag'))

    def test_index_pins_bind_the_runnable_leaf_and_reject_the_index_as_a_leaf(self):
        """Actual staged leaf/config identities must agree with the immutable index pin."""
        with tempfile.TemporaryDirectory() as temporary:
            prepared = resolve(Path(temporary), documents())
        owner, controller, worker, endpoints, declarations, _options = runtime.planned_scope(
            prepared.experiment, prepared.plan)
        guests = tuple(SimpleNamespace(vm_id=vm.vm_id, name=f'vm{vm.vm_id}_user',
                                       ip=f'192.0.2.{vm.vm_id}')
                       for vm in prepared.experiment.infrastructure.resources)
        deployment = SimpleNamespace(bindings=guests)
        forwards = SimpleNamespace(registry=SimpleNamespace(
            guest_authority='127.0.0.1:15300', destination=lambda image: image.local_name),
                                   guests=tuple(g for g in guests if g.vm_id != controller))
        staged = tuple(SimpleNamespace(
            local_name=d.local_name, bindings=((owner, role),),
            immutable_ref=f'127.0.0.1:15300/{d.local_name}@{d.source_manifest_digest}',
            identity=SimpleNamespace(manifest_digest=d.source_manifest_digest,
                                     config_digest=d.expected_config_digest,
                                     platform='linux/amd64')) for role, d in declarations.items())
        scope = runtime._scope(prepared.experiment, prepared.plan, deployment, staged, forwards)
        self.assertEqual(scope.worker, guests[worker-1])
        self.assertEqual(tuple(g.vm_id for g in scope.endpoints), endpoints)
        staged[0].identity.manifest_digest = declarations['publisher'].source_digest
        with self.assertRaises(ValueError):
            runtime._scope(prepared.experiment, prepared.plan, deployment, staged, forwards)

    def test_one_child_metadata_names_and_readiness_failure_preserve_translation_identity(self):
        """Translation keeps its identity even when model preparation fails."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)/('a'*32)
            directory.mkdir()
            options = documents()[0]['benchmark']['config']
            options['application_worker_cpu'] = 3.5
            scope = SimpleNamespace(options=options, endpoints=(SimpleNamespace(vm_id=3),),
                                    worker=SimpleNamespace(name='cloud2_user'),
                                    images={'subscriber': (
                                        None, SimpleNamespace(immutable_ref='pin'))})
            run = runtime._Run(directory, scope, None, None, directory.name)
            self.assertEqual(run.cpu_threads, 1)
            self.assertEqual(run.job['spec']['template']['spec']['containers'][0]['env'][2],
                             {'name': 'CPU_THREADS', 'value': '1'})
            self.assertEqual(run.labels['continuum.io/benchmark'], 'text-translation')
            self.assertEqual(run.measurement_demand()['frequency_hz_per_publisher'], 1)
            with (patch.object(runtime, '_scope', return_value=scope),
                  patch.object(runtime._Run, 'prepare', side_effect=TimeoutError('model')),
                  patch.object(runtime._Run, 'collect', return_value=[]),
                  patch.object(runtime._Run, 'measurements', return_value={}),
                  patch.object(runtime._Run, 'cleanup', return_value=[]),
                  self.assertRaises(BenchmarkFailure) as raised):
                runtime.run_benchmark(None, None, None, None, (), None, directory)
            self.assertEqual(raised.exception.evidence.procedure_id, 'text_translation')
            self.assertIn('corpus.fixture.json', raised.exception.evidence.expected_artifact_roles)

    def test_unknown_pins_extra_endpoints_and_unqualified_prefix_refuse(self):
        """Unqualified shapes, workload identities and prefix sizes stop before effects."""
        for mutation in ('pin', 'extra_endpoint', 'prefix'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                docs = documents()
                experiment = docs[0]
                if mutation == 'pin':
                    experiment['benchmark']['config']['image_pins']['publisher'][
                        'source_ref'] = 'example.invalid/foreign@sha256:'+'a'*64
                elif mutation == 'extra_endpoint':
                    next(c for c in experiment['infrastructure']['clusters']
                         if c['tier'] == 'endpoint')['resources']['vms']['count'] = 2
                else:
                    experiment['benchmark']['config']['duration'] = 54
                with self.assertRaises(ValueError):
                    runtime.preflight(resolve(Path(temporary), docs))

    def test_existing_lifecycle_collects_text_success_and_preserves_cleanup_on_failure(self):
        """Exercise the actual translation factory and shared completion/measurement tail."""
        row = FIXTURE['entries'][0]
        worker = ['[ForkPoolWorker-1] Latency (ns): 1000',
                  '[ForkPoolWorker-1] Translated text: '+row['output'],
                  '[ForkPoolWorker-1] Processing (ns): 2000',
                  'Finished, processed texts: 1']
        publisher = ['Sending text: '+row['input'], 'Sending data (bytes): 100',
                     'Preparation and preprocessing (ns): 1000',
                     repr(row['output'].encode()+b'00001700000000000000'),
                     'Latency (ns): 3000', 'Finished, sent 1 texts',
                     'All 1 texts have been received back']
        stamp = '2026-11-16T00:00:00.000001Z '
        for fail in (False, True):
            directory, evidence, run, error = lifecycle_fixture.measurement_run(
                self, procedure=runtime, options={'frequency': 10, 'duration': 1}, fail=fail,
                worker_lines=[stamp+line for line in worker],
                publisher_lines=[stamp+line for line in publisher])
            self.assertIsInstance(run, runtime._Run)
            self.assertEqual(evidence.procedure_id, 'text_translation')
            self.assertEqual(evidence.cleanup, 'succeeded')
            self.assertEqual(json.loads((directory/'benchmark/measurement.json').read_bytes())[
                'procedure'], 'text_translation')
            if fail:
                self.assertIsNotNone(error)
                self.assertEqual(evidence.status, 'execution_failed')
            else:
                self.assertIsNone(error)
                self.assertEqual(evidence.status, 'succeeded')
                self.assertEqual(evidence.counts['publisher.3.received'], 1)
                self.assertEqual(json.loads((directory/'benchmark/outputs.json').read_bytes())[
                    'observed_outputs'], [row['output']])

    def test_fixture_is_saved_before_model_preparation(self):
        """The expected output is frozen before the first native preparation operation."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'benchmark').mkdir()
            run = runtime._Run(root, None, None, None, 'a'*32)
            with patch.object(mqtt._Run, 'prepare') as parent:
                run.prepare()
                parent.assert_called_once_with()
            self.assertEqual((root/'benchmark/corpus.fixture.json').read_bytes(),
                             canonical_json(FIXTURE))

    def test_inherited_prepare_and_execute_keep_the_submitted_job_deadline(self):
        """Translation saves its fixture and uses the actual shared single-worker deadline."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, submitted = lifecycle_fixture.completion_deadline_run(root, runtime._Run)
            self.assertEqual((root/'benchmark/corpus.fixture.json').read_bytes(),
                             canonical_json(FIXTURE))
            self.assertEqual(run.completion_deadline,
                             100+submitted['spec']['activeDeadlineSeconds'])
            with patch.object(mqtt.time, 'monotonic', return_value=500), \
                    patch.object(run, 'start_publishers') as start, \
                    patch.object(run, 'wait_complete') as wait:
                run.execute()
            start.assert_called_once_with()
            wait.assert_called_once_with(880)
            with patch.object(mqtt.time, 'monotonic', return_value=881), \
                    patch.object(run, 'start_publishers') as start, \
                    self.assertRaises(TimeoutError):
                run.execute()
            start.assert_not_called()

    def test_moved_bundle_reextracts_text_and_raw_timing_and_rejects_corruption(self):
        """Portable replay checks archived bytes, not the original runtime directory."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            (root/'benchmark').mkdir()
            prepared = resolve(root, documents())
            declaration = {image.role: image for image in prepared.plan.image_declarations
                           if image.owner == 'benchmark.stage:translate'}
            image_rows = [{
                'role': role, 'vm_id': vm_id, 'source_ref': PINS[role]['source_ref'],
                'staged_ref': f'127.0.0.1:15300/{declaration[role].local_name}'
                              f'@{declaration[role].source_manifest_digest}',
                'manifest_digest': declaration[role].source_manifest_digest,
                'config_digest': PINS[role]['config_digest'],
                'observed_image_id': PINS[role]['config_digest'],
            } for role, vm_id in (('subscriber', 2), ('publisher', 3))]
            row = FIXTURE['entries'][0]
            worker = ['[ForkPoolWorker-1] Latency (ns): 1000',
                      '[ForkPoolWorker-1] Translated text: '+row['output'],
                      '[ForkPoolWorker-1] Processing (ns): 2000',
                      'Finished, processed texts: 1']
            publisher = ['Sending text: '+row['input'], 'Sending data (bytes): 100',
                         'Preparation and preprocessing (ns): 1000',
                         repr(row['output'].encode()+b'00001700000000000000'),
                         'Latency (ns): 3000', 'Finished, sent 1 texts',
                         'All 1 texts have been received back']
            stamp = '2026-11-16T00:00:00.000001Z '
            cri = ''.join(stamp+'stdout F '+line+'\n' for line in worker).encode()
            docker = ''.join(stamp+line+'\n' for line in publisher).encode()
            counts, metrics, outputs = runtime.text_metrics(worker, {3: publisher}, 1)
            components = [{
                'role': image['role'], 'vm_id': image['vm_id'], 'container_id': 'a'*64,
                'image': image, 'artifact': 'benchmark/'+role, 'format': kind, 'raw': raw,
            } for image, role, kind, raw in (
                (image_rows[0], 'subscriber.cri', 'cri', cri),
                (image_rows[1], 'publisher.3.stdout', 'docker', docker))]
            samples, metadata, _optional = mqtt.extract_measurements(
                components, {'subscriber': 1, 'publisher.3': 1},
                configured_demand={'configured_frequency': 10,
                                   'frequency_hz_per_publisher': 1.0,
                                   'duration_seconds': 1, 'publisher_count': 1,
                                   'kind': 'configured_nominal_demand_not_observed_offer_rate'},
                procedure_id='text_translation')
            paths = {role: 'benchmark/'+role
                     for role in runtime.expected_roles((SimpleNamespace(vm_id=3),))}
            payloads = {'subscriber.cri': cri, 'publisher.3.stdout': docker,
                        'corpus.fixture.json': canonical_json(FIXTURE),
                        'outputs.json': canonical_json(outputs), 'samples.csv': samples,
                        'measurement.json': canonical_json(metadata)}
            for role, path in paths.items():
                (root/path).write_bytes(payloads.get(role, b'{}'))
            result = bundle_fixture._result()
            result.update(procedure_id='text_translation', observed_images=image_rows,
                          resolved_inputs=prepared.experiment.benchmark.config,
                          counts=counts, metrics=metrics,
                          placements=[{'role': row['role'], 'vm_id': row['vm_id'],
                                       'guest_name': f"vm{row['vm_id']}_user",
                                       'runtime_node': f"vm{row['vm_id']}user"}
                                      for row in image_rows])
            result['resolved_inputs'] = dict(result['resolved_inputs'])
            result['resolved_inputs'].pop('image_pins')
            result_bundle.write_result_bundle(root, result=result,
                                               expected_artifact_roles=tuple(paths),
                                               artifact_paths=paths)
            moved = Path(temporary)/'moved'
            root.rename(moved)
            replayed = runtime.reextract_result(moved)
            self.assertEqual(replayed['counts'], counts)
            self.assertEqual(replayed['outputs']['observed_outputs'], [row['output']])
            self.assertEqual(metadata['procedure'], 'text_translation')
            self.assertFalse(metadata['direct_queue_complete'])
            original_manifest = (moved/'result.json').read_bytes()
            original_measurement = (moved/'benchmark/measurement.json').read_bytes()
            for changed in ('demand', 'image'):
                altered = deepcopy(metadata)
                if changed == 'demand':
                    altered['configured_demand']['frequency_hz_per_publisher'] = 99
                else:
                    first = next(iter(altered['components'].values()))
                    first['image']['source_ref'] = 'example.invalid/changed@sha256:'+'e'*64
                raw = canonical_json(altered)
                (moved/'benchmark/measurement.json').write_bytes(raw)
                manifest = json.loads(original_manifest)
                manifest['artifacts']['measurement.json'].update(
                    size=len(raw), sha256='sha256:'+hashlib.sha256(raw).hexdigest())
                (moved/'result.json').write_bytes(canonical_json(manifest))
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    runtime.reextract_result(moved)
                (moved/'result.json').write_bytes(original_manifest)
                (moved/'benchmark/measurement.json').write_bytes(original_measurement)
            (moved/'benchmark/publisher.3.stdout').write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                runtime.reextract_result(moved)

    def test_exact_text_and_reply_bytes_match_the_predeclared_first_line(self):
        """Wrong, missing or extra outputs and malformed timing/replies cannot pass."""
        row = FIXTURE['entries'][0]
        worker = ['[ForkPoolWorker-1] Latency (ns): 1000',
                  '[ForkPoolWorker-1] Translated text: '+row['output'],
                  '[ForkPoolWorker-1] Processing (ns): 2000',
                  'Finished, processed texts: 1']
        reply = row['output'].encode('utf-8')+b'00001700000000000000'
        publisher = ['Sending text: '+row['input'], 'Sending data (bytes): 100',
                     'Preparation and preprocessing (ns): 1000', repr(reply),
                     'Latency (ns): 3000', 'Finished, sent 1 texts',
                     'All 1 texts have been received back']
        counts, metrics, outputs = runtime.text_metrics(worker, {3: publisher}, 1)
        self.assertEqual(counts['subscriber.processed'], 1)
        self.assertEqual(counts['publisher.3.received'], 1)
        self.assertEqual(outputs['observed_outputs'], [row['output']])
        self.assertEqual(metrics['subscriber.raw_processing_mean_ms'], .002)
        for replacement in ([], worker+[worker[1]], worker[1:], worker[:-1],
                            [worker[0].replace('1000', 'bad'), *worker[1:]],
                            [*worker[:-1], 'Finished, processed texts: 2'],
                            [line.replace(row['output'], 'wrong') for line in worker],
                            [line.replace('2000', '2000 garbage') for line in worker],
                            [line.replace('2000', '2000 3000') for line in worker]):
            with self.subTest(worker=replacement), self.assertRaises(ValueError):
                runtime.text_metrics(replacement, {3: publisher}, 1)
        for replacement in (publisher+[repr(reply)],
                            [line.replace('3000', 'nan') for line in publisher],
                            [line.replace('3000', '3000 ignored') for line in publisher],
                            [repr(reply[:-1]) if line == repr(reply) else line
                             for line in publisher]):
            with self.subTest(publisher=replacement), self.assertRaises(ValueError):
                runtime.text_metrics(worker, {3: replacement}, 1)

    def test_full_corpus_metrics_require_every_ordered_input_output_and_reply(self):
        """Reject reordered or omitted native outputs even when counts still agree."""
        self.assertEqual(len(FIXTURE['entries']), 53)
        worker, publisher = [], []
        for row in FIXTURE['entries']:
            worker.extend(['[ForkPoolWorker-1] Latency (ns): 1000',
                           '[ForkPoolWorker-1] Translated text: '+row['output'],
                           '[ForkPoolWorker-1] Processing (ns): 2000'])
            reply = row['output'].encode('utf-8')+b'00001700000000000000'
            publisher.extend(['Sending text: '+row['input'], 'Sending data (bytes): 100',
                              'Preparation and preprocessing (ns): 1000', repr(reply),
                              'Latency (ns): 3000'])
        worker.append('Finished, processed texts: 53')
        publisher.extend(['Finished, sent 53 texts', 'All 53 texts have been received back'])
        counts, _, outputs = runtime.text_metrics(worker, {3: publisher}, 53)
        self.assertEqual(counts['publisher.3.received'], 53)
        self.assertEqual(outputs['observed_outputs'],
                         [row['output'] for row in FIXTURE['entries']])
        reordered = list(worker)
        reordered[1], reordered[4] = reordered[4], reordered[1]
        for changed in (reordered, worker[:1]+worker[2:], worker+[worker[1]]):
            with self.subTest(worker=changed), self.assertRaises(ValueError):
                runtime.text_metrics(changed, {3: publisher}, 53)
        for changed in (publisher[:3]+publisher[4:], publisher+[publisher[3]],
                        ['Sending text: wrong']+publisher[1:]):
            with self.subTest(publisher=changed), self.assertRaises(ValueError):
                runtime.text_metrics(worker, {3: changed}, 53)
