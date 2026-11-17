"""Worked R14 comparison tests use synthetic logs, never model or native evidence."""

from copy import deepcopy
from contextlib import redirect_stderr
from dataclasses import replace
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from input.configuration.image_requirements import expected_source_manifest_digest
from input.configuration.resolve_experiment import resolve_documents, resolve_experiment
from input.configuration.resolved_experiment import SourceIdentity
from input.configuration.resolved_lock import load_lock, prepare_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import result_bundle
from modules.benchmarks.image_classification import runtime as mqtt
from modules.benchmarks.text_translation import runtime
from modules.benchmarks.text_translation.fixture import FIXTURE, PINS
from tests.unit.test_benchmark_result_bundle import _result


ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / 'projects/cellular-network'


def synthetic_bundle(root, run_id, resources=b'{}', *, lock=None, source_commit=None):
    """Write a genuine portable 53-message bundle from explicit fake native lines."""
    directory = root / 'native-result'
    directory.mkdir(mode=0o700, parents=True)
    (directory / 'benchmark').mkdir()
    worker, publisher = [], []
    stamp = '2026-11-17T00:00:00.000001Z '
    for row in FIXTURE['entries']:
        worker.extend(['[ForkPoolWorker-1] Latency (ns): 1000',
                       '[ForkPoolWorker-1] Translated text: ' + row['output'],
                       '[ForkPoolWorker-1] Processing (ns): 2000'])
        publisher.extend(['Sending text: ' + row['input'], 'Sending data (bytes): 100',
                          'Preparation and preprocessing (ns): 1000',
                          repr(row['output'].encode() + b'00001700000000000000'),
                          'Latency (ns): 3000'])
    worker.append('Finished, processed texts: 53')
    publisher.extend(['Finished, sent 53 texts', 'All 53 texts have been received back'])
    cri = ''.join(stamp + 'stdout F ' + line + '\n' for line in worker).encode()
    docker = ''.join(stamp + line + '\n' for line in publisher).encode()
    images = [{'role': role, 'vm_id': vm_id, **PINS[role],
               'manifest_digest': expected_source_manifest_digest(PINS[role]['source_ref']),
               'staged_ref': '127.0.0.1:15300/image@' +
                             expected_source_manifest_digest(PINS[role]['source_ref']),
               'observed_image_id': PINS[role]['config_digest']}
              for role, vm_id in (('subscriber', 2), ('publisher', 3))]
    components = [{'role': image['role'], 'vm_id': image['vm_id'], 'container_id': 'a' * 64,
                   'image': image, 'artifact': 'benchmark/' + role, 'format': kind, 'raw': raw}
                  for image, role, kind, raw in (
                      (images[0], 'subscriber.cri', 'cri', cri),
                      (images[1], 'publisher.3.stdout', 'docker', docker))]
    options = {'frequency': 1, 'duration': 530}
    if lock is not None:
        options = json.loads(lock)['payload']['settings']['benchmark']['config']
        options.pop('image_pins')
    samples, metadata, _ = mqtt.extract_measurements(
        components, {'subscriber': 53, 'publisher.3': 53},
        configured_demand={'configured_frequency': 1, 'duration_seconds': 530,
                           'frequency_hz_per_publisher': .1, 'publisher_count': 1,
                           'kind': 'configured_nominal_demand_not_observed_offer_rate'},
        procedure_id='text_translation')
    counts, metrics, outputs = runtime.text_metrics(worker, {3: publisher}, 53)
    paths = {role: 'benchmark/' + role for role in
             runtime.expected_roles((SimpleNamespace(vm_id=3),))}
    payloads = {'subscriber.cri': cri, 'publisher.3.stdout': docker,
                'corpus.fixture.json': canonical_json(FIXTURE),
                'outputs.json': canonical_json(outputs), 'samples.csv': samples,
                'measurement.json': canonical_json(metadata), 'resources.requested.json': resources}
    for role, path in paths.items():
        (directory / path).write_bytes(payloads.get(role, b'{}'))
    result = _result()
    result.update(run_id=run_id, procedure_id='text_translation', resolved_inputs=options,
                  observed_images=images, counts=counts, metrics=metrics,
                  placements=[{'role': image['role'], 'vm_id': image['vm_id'],
                               'guest_name': 'fixture', 'runtime_node': 'fixture'}
                              for image in images])
    if lock is not None:
        paths['experiment.lock'] = 'experiment_lock.json'
        (directory / 'experiment_lock.json').write_bytes(lock)
        result['lock_sha256'] = 'sha256:' + hashlib.sha256(lock).hexdigest()
    result_bundle.write_result_bundle(directory, result=result,
                                     expected_artifact_roles=tuple(paths), artifact_paths=paths)
    replayed = runtime.reextract_result(directory)
    (root / 'portable-reextract.json').write_bytes(canonical_json(replayed))
    if source_commit is None:
        (root / 'source.tar').write_bytes(b'explicit synthetic source identity')
    else:
        with tarfile.open(root / 'source.tar', 'w', format=tarfile.PAX_FORMAT,
                          pax_headers={'comment': source_commit}) as archive:
            member = tarfile.TarInfo('synthetic-source')
            member.size = 1
            archive.addfile(member, io.BytesIO(b'x'))
    files = ('native-result/result.json', 'portable-reextract.json', 'source.tar') + (
        ('native-result/experiment_lock.json',) if lock is not None else ())
    preserved = {name: {'bytes': (root / name).stat().st_size,
                        'sha256': hashlib.sha256((root / name).read_bytes()).hexdigest()}
                 for name in files}
    (root / 'inventory.json').write_bytes(canonical_json(preserved))
    return {'run_id': run_id, 'source_commit': source_commit or 'a' * 40,
            'lock_sha256': result['lock_sha256'].removeprefix('sha256:'),
            'preservation_file': 'inventory.json',
            'files': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                      for name in (*files, 'inventory.json')}}


class CellularNetworkAnalysisTests(unittest.TestCase):
    """Check real re-extraction, preservation admission and portable case definitions."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('cellular_analysis', PROJECT / 'analysis.py')
        self.analysis = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.analysis)

    def candidate(self, root):
        """Use public composition and real portable bundles for two fresh candidate identities."""
        catalog = self.analysis.load_catalog()
        software = yaml.safe_load((PROJECT / 'software.yaml').read_bytes())
        roots = []
        for index, case in enumerate(catalog['cases']):
            directory = root / str(index)
            experiment = yaml.safe_load((PROJECT / case['configuration']).read_bytes())
            environment = {'provider': {'name': 'qemu', 'config': {
                'base_path': str(root / ('runtime-' + str(index))),
                'cpu_pin': True, 'netperf': False, 'delete_on_exit': True,
                'guest_release': '20.04', 'external_physical_machines': []}}}
            sources = tuple(SourceIdentity(directory / (role + '.yaml'),
                            hashlib.sha256(canonical_json(document)).hexdigest())
                            for role, document in (('experiment', experiment),
                                                   ('environment', environment),
                                                   ('software', software)))
            lock = prepare_lock(resolve_documents(experiment, environment, software, sources))
            case['accepted'] = synthetic_bundle(directory,
                f'00000000-0000-4000-8000-{index+1:012d}', lock=lock.serialized,
                source_commit='b' * 40)
            roots.append(directory)
        return catalog, roots

    def selection(self, root, catalog):
        """Pin exact external bytes without changing tracked project metadata."""
        path = root / 'selection.json'
        raw = canonical_json(catalog)
        path.write_bytes(raw)
        return path, hashlib.sha256(raw).hexdigest()

    def test_external_selection_analyzes_fresh_runs_without_changing_default_catalog(self):
        """New source/run pins can be selected without modifying frozen tracked policy."""
        tracked = (PROJECT / 'cases.json').read_bytes()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            catalog, roots = self.candidate(root)
            path, digest = self.selection(root, catalog)
            report = self.analysis.analyze(*roots, catalog_path=path, catalog_sha256=digest)
            self.assertEqual(report['selection_sha256'], digest)
            self.assertEqual([row['run_id'] for row in report['cases']],
                             [case['accepted']['run_id'] for case in catalog['cases']])
            self.assertEqual({row['source_commit'] for row in report['cases']}, {'b' * 40})
            self.assertNotIn(str(root), self.analysis.encode(report).decode())
            output = root / 'cli-output'
            with mock.patch('sys.argv', ['analysis.py', *map(str, roots), str(output),
                                        '--catalog', str(path), '--catalog-sha256', digest]):
                self.analysis.main()
            self.assertEqual((output / 'comparison.json').read_bytes(),
                             self.analysis.encode(report))
        self.assertEqual((PROJECT / 'cases.json').read_bytes(), tracked)
        self.assertNotIn('selection_sha256', self.analysis.load_catalog())

    def test_external_selection_hash_policy_cases_and_candidate_pair_are_closed(self):
        """Only observation pins may differ; the pair retains one source and distinct UUIDs."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            catalog, _ = self.candidate(root)
            path, digest = self.selection(root, catalog)
            with self.assertRaises(ValueError):
                self.analysis.load_catalog(path, 'f' * 64)
            for mutation in ('runnable', 'policy', 'reordered', 'duplicate', 'same_run',
                             'mixed_source', 'unknown_pin_field'):
                changed = deepcopy(catalog)
                if mutation == 'runnable':
                    changed['runnable_files']['software.yaml'] = 'f' * 64
                elif mutation == 'policy':
                    changed['cases'][0]['network_emulation'] = True
                elif mutation == 'reordered':
                    changed['cases'].reverse()
                elif mutation == 'duplicate':
                    changed['cases'][1] = deepcopy(changed['cases'][0])
                elif mutation == 'same_run':
                    changed['cases'][1]['accepted']['run_id'] = changed['cases'][0][
                        'accepted']['run_id']
                elif mutation == 'mixed_source':
                    changed['cases'][1]['accepted']['source_commit'] = 'c' * 40
                else:
                    changed['cases'][0]['accepted']['extra'] = True
                path, digest = self.selection(root, changed)
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    self.analysis.load_catalog(path, digest)
            duplicate_json = canonical_json(catalog).replace(
                b'"schema_version":1', b'"schema_version":1,"schema_version":1', 1)
            path.write_bytes(duplicate_json)
            with self.assertRaises(ValueError):
                self.analysis.load_catalog(path, hashlib.sha256(duplicate_json).hexdigest())
            oversized = b' ' * (1024**2 + 1) + canonical_json(catalog)
            path.write_bytes(oversized)
            with self.assertRaises(ValueError):
                self.analysis.load_catalog(path, hashlib.sha256(oversized).hexdigest())

    def test_external_selection_rejects_stale_pins_and_false_source_claims(self):
        """PAX comments check archive-claim consistency and do not attest a clean checkout."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            catalog, roots = self.candidate(root)
            changed = deepcopy(catalog)
            changed['cases'][0]['accepted']['files']['source.tar'] = 'f' * 64
            path, digest = self.selection(root, changed)
            with self.assertRaises(ValueError):
                self.analysis.analyze(*roots, catalog_path=path, catalog_sha256=digest)
            for case in catalog['cases']:
                case['accepted']['source_commit'] = 'c' * 40
            path, digest = self.selection(root, catalog)
            with self.assertRaisesRegex(ValueError, 'archive.*commit'):
                self.analysis.analyze(*roots, catalog_path=path, catalog_sha256=digest)
            for case in catalog['cases']:
                case['accepted']['source_commit'] = 'b' * 40
            with tarfile.open(roots[0] / 'source.tar', 'w', format=tarfile.USTAR_FORMAT) as archive:
                archive.addfile(tarfile.TarInfo('no-pax-commit'))
            accepted = catalog['cases'][0]['accepted']
            raw = (roots[0] / 'source.tar').read_bytes()
            accepted['files']['source.tar'] = hashlib.sha256(raw).hexdigest()
            preserved = json.loads((roots[0] / 'inventory.json').read_bytes())
            preserved['source.tar'] = {'bytes': len(raw), 'sha256': accepted['files']['source.tar']}
            (roots[0] / 'inventory.json').write_bytes(canonical_json(preserved))
            accepted['files']['inventory.json'] = hashlib.sha256(
                (roots[0] / 'inventory.json').read_bytes()).hexdigest()
            path, digest = self.selection(root, catalog)
            with self.assertRaisesRegex(ValueError, 'archive.*commit'):
                self.analysis.analyze(*roots, catalog_path=path, catalog_sha256=digest)

    def test_external_selection_requires_the_declared_canonical_native_policy(self):
        """Repinning a valid lock cannot change resources, software or case network policy."""
        for mutation in ('resources', 'network', 'software_pin'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                catalog, roots = self.candidate(root)
                actual, _ = load_lock(roots[0] / 'native-result/experiment_lock.json')
                if mutation == 'resources':
                    changed = replace(actual, benchmark=replace(actual.benchmark, config={
                        **actual.benchmark.config, 'application_worker_cpu': 2.0}))
                elif mutation == 'network':
                    changed = replace(actual, infrastructure=replace(actual.infrastructure,
                        network=replace(actual.infrastructure.network, emulation=True)))
                else:
                    module = actual.software[0]
                    config = {**module.config, 'image_pins': {**module.config['image_pins'],
                        'coredns': {**module.config['image_pins']['coredns'],
                                   'config_digest': 'sha256:' + 'f' * 64}}}
                    changed = replace(actual, software=(replace(module, config=config),
                                                        actual.software[1]))
                lock = prepare_lock(changed).serialized
                # Rebuild a real bundle, instead of bypassing native lock validation.
                shutil.rmtree(roots[0] / 'native-result')
                catalog['cases'][0]['accepted'] = synthetic_bundle(roots[0],
                    catalog['cases'][0]['accepted']['run_id'], lock=lock, source_commit='b' * 40)
                path, digest = self.selection(root, catalog)
                with self.assertRaisesRegex(ValueError, 'canonical.*policy'):
                    self.analysis.analyze(*roots, catalog_path=path, catalog_sha256=digest)

    def test_external_catalog_flags_must_be_supplied_together(self):
        """CLI refuses an unpinned selection before inspecting operator evidence."""
        for option in ('--catalog', '--catalog-sha256'):
            with mock.patch('sys.argv', ['analysis.py', 'standard', 'verizon', 'output',
                                        option, 'value']), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                self.analysis.main()

    def test_real_native_replay_and_deterministic_outputs_survive_moved_input(self):
        """Re-extract synthetic full-corpus logs and produce path-independent reports."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            accepted = synthetic_bundle(root / 'original', 'synthetic-53')
            moved = root / 'moved'
            (root / 'original').rename(moved)
            row = self.analysis.read_case('r14-translation-standard', moved, accepted)
            self.assertEqual((row['sent'], row['processed'], row['received']), (53, 53, 53))
            self.assertEqual(row['timing_rows'], 265)
            self.assertEqual(row['processing_mean_ms'], .002)
            self.assertTrue(row['ordered_output_agreement'])
            report = {'schema_version': 1, 'cases': [row], 'limitations': ['synthetic']}
            self.analysis.write_outputs(root / 'one', report)
            self.analysis.write_outputs(root / 'two', report)
            for name in ('comparison.json', 'comparison.csv', 'comparison.md'):
                self.assertEqual((root / 'one' / name).read_bytes(),
                                 (root / 'two' / name).read_bytes())
            self.assertNotIn(str(root), (root / 'one/comparison.json').read_text())

    def test_preserved_bytes_and_accepted_identity_cannot_be_relabelled(self):
        """Reject foreign run/lock declarations and corrupted native log bytes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            accepted = synthetic_bundle(root, 'synthetic-53')
            for key, wrong in (('run_id', 'other'), ('lock_sha256', 'f' * 64)):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    self.analysis.read_case('r14-translation-standard', root,
                                            {**accepted, key: wrong})
            (root / 'native-result/benchmark/subscriber.cri').write_bytes(b'tampered')
            with self.assertRaises(ValueError):
                self.analysis.read_case('r14-translation-standard', root, accepted)

    def test_preservation_rejects_escaping_paths_and_modified_hashes(self):
        """The pinned evidence inventory cannot escape its root or admit altered bytes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            accepted = synthetic_bundle(root, 'synthetic-53')
            for name, digest in (('../outside', 'a' * 64), ('source.tar', 'f' * 64)):
                changed = deepcopy(accepted)
                changed['files'][name] = digest
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.analysis.read_case('r14-translation-standard', root, changed)

    def test_comparison_refuses_different_requested_resources(self):
        """Individually replayable arms still need the same requested application policy."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            standard = synthetic_bundle(root / 'standard', 'synthetic-standard')
            verizon = synthetic_bundle(root / 'verizon', 'synthetic-verizon', b'{"cpu": 2}')
            catalog = {'cases': [
                {'id': 'r14-translation-standard', 'accepted': standard},
                {'id': 'r14-translation-verizon-lte', 'accepted': verizon}], 'replay_matrix': {}}
            with mock.patch.object(self.analysis, 'load_catalog', return_value=catalog):
                with self.assertRaisesRegex(ValueError, 'resources.requested'):
                    self.analysis.analyze(root / 'standard', root / 'verizon')

    def test_catalog_case_hashes_and_closed_yaml_preserve_selected_protocol(self):
        """Resolve both canonical cases with explicit temporary operator inputs."""
        catalog = self.analysis.load_catalog()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {'schema_version': 1, 'kind': 'ContinuumEnvironment',
                           'provider': {'name': 'qemu', 'config': {
                               'base_path': str(root / 'runtime'), 'cpu_pin': True,
                               'delete_on_exit': True, 'netperf': False,
                               'guest_release': '20.04'}}}
            (root / 'environment.yaml').write_text(yaml.safe_dump(environment))
            for case in catalog['cases']:
                document = yaml.safe_load((PROJECT / case['configuration']).read_bytes())
                document['use'].update(environment=str(root / 'environment.yaml'),
                                       software=str(PROJECT / 'software.yaml'))
                path = root / 'case.yaml'
                path.write_text(yaml.safe_dump(document))
                experiment = resolve_experiment(path)
                runtime.preflight(prepare_lock(experiment))
                self.assertEqual(runtime.expected_count(experiment.benchmark.config), 53)
                self.assertEqual(experiment.benchmark.config['image_pins'], PINS)
                self.assertEqual(experiment.infrastructure.network.wireless_preset,
                                 case['wireless_preset'])


if __name__ == '__main__':
    unittest.main()
