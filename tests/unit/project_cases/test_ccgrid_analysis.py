"""CCGRID mathematical/catalog fixtures, never physical measurements."""

import unittest
import copy
import hashlib
import json
from pathlib import Path
import tempfile
from unittest import mock

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from tests.unit.fast_fixtures import ROOT, load_project, selection_fixture, substitute_lock_on_hash


def _vm_shape(cluster):
    """Return tier, VM count, cores, memory in GiB and CPU quota."""
    vms = cluster['resources']['vms']
    spec = vms['spec']
    return cluster['tier'], vms['count'], spec['cores'], spec['memory_gb'], spec['cpu_quota']


def _observed_images(images):
    """Represent each declared participant once in the synthetic result."""
    return [{'role': role, 'vm_id': vm_id, 'source_ref': image.source_ref,
             'manifest_digest': image.source_digest, 'config_digest': image.expected_config_digest}
            for role, image in images.items() for vm_id in image.target_vm_ids]


class DeploymentInputTests(unittest.TestCase):
    """Keep complete deployment plans separate from their held physical qualification."""

    def test_figure6_resources_and_owned_plans(self):
        """Check three managed shapes and ten explicit Mist pairs."""
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        from modules.benchmarks.image_classification import paired_runtime, runtime
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        analysis = load_project('ccgrid-2023')
        cases = [case for case in analysis.catalog()['cases'] if case['figure'] == 6]
        shapes = {
            'r02-f06-cloud': [('cloud', 11, 4, 4, 1.0), ('endpoint', 40, 1, 1, 0.5)],
            'r02-f06-edge-large': [('cloud', 1, 4, 4, 1.0), ('edge', 10, 4, 4, 1.0),
                                   ('endpoint', 40, 1, 1, 0.5)],
            'r02-f06-edge-small': [('cloud', 1, 4, 4, 1.0), ('edge', 10, 2, 2, 0.75),
                                   ('endpoint', 20, 1, 1, 0.5)],
            'r02-f06-mist': [('endpoint', 10, 2, 2, 0.5), ('endpoint', 10, 1, 1, 0.5)],
        }
        self.assertEqual({case['case'] for case in cases}, shapes.keys())
        baseline = _intent(json.loads(stock_case(1, 1).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                self.assertEqual(case['published_runs'], 3)
                experiment = yaml.safe_load((ROOT / 'projects/ccgrid-2023' /
                                             (case['case'] + '.yaml')).read_bytes())
                mist = case['case'].endswith('-mist')
                small = case['case'].endswith('-edge-small')
                edge = '-edge-' in case['case']
                environment, software = copy.deepcopy(baseline[1:])
                for document, kind in ((environment, 'Environment'), (software, 'Software')):
                    document.update(schema_version=1, kind='Continuum' + kind)
                environment['provider']['config'].update(
                    guest_release='22.04', cpu_pin=False, delete_on_exit=True, netperf=False)
                modules = software['software']['modules']
                modules[-1]['assign_to'] = {'match': {'tier': 'endpoint'}}
                if mist:
                    software['software']['modules'] = [modules[-1]]
                elif edge:
                    modules[0]['type'] = 'kubeedge'
                    modules[0]['assign_to'] = {'any_of': [{'tier': 'cloud'}, {'tier': 'edge'}]}
                experiment['use'] = {'environment': './environment.yaml',
                                     'software': './software.yaml'}
                self.assertEqual(experiment['benchmark']['id'], case['case'])
                self.assertEqual(experiment['run'], {
                    'targets': ['infrastructure', 'software', 'benchmark'],
                    'registry_refresh': 'missing'})
                config = experiment['benchmark']['config']
                expected = {'frequency': 5, 'duration': 300, 'applications_per_worker': 1,
                    'application_worker_cpu': 1.5 if mist or small else 3.5,
                    'application_worker_memory': 1.5 if mist else
                    (1500 if small else 3500) / 1024,
                    'application_endpoint_cpu': 1, 'application_endpoint_memory': 1}
                if mist:
                    expected['application_worker_processes'] = 2
                self.assertEqual(config, expected)
                config['image_pins'] = copy.deepcopy(
                    baseline[0]['benchmark']['config']['image_pins'])
                clusters = experiment['infrastructure']['clusters']
                self.assertEqual([_vm_shape(c) for c in clusters], shapes[case['case']])
                if mist:
                    self.assertEqual([c['id'] for c in clusters],
                                     ['processing-endpoints', 'sender-endpoints'])
                network = {'emulation': True, 'wireless_preset': '4g', 'overrides': {}}
                if case['case'].endswith('-edge-large'):
                    network['overrides'] = {'edge_endpoint_latency_avg': 30,
                        'edge_endpoint_latency_var': 5, 'edge_endpoint_throughput': 7.21}
                if mist:
                    policy = {'delay_ms': 7.5, 'jitter_ms': 2.5, 'rate_mbps': 7.21}
                    network['endpoint_pairs'] = [{'first_vm_id': index,
                        'second_vm_id': index + 10, 'forward': policy, 'reverse': policy}
                        for index in range(1, 11)]
                self.assertEqual(experiment['infrastructure']['network'], network)
                root = Path(temporary)
                for name, document in (('experiment', experiment), ('environment', environment),
                                       ('software', software)):
                    (root / (name + '.yaml')).write_text(yaml.safe_dump(document))
                prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                runtime.preflight(prepared)
                if mist:
                    _owner, groups, images, options = paired_runtime.planned_pairs(
                        prepared.experiment, prepared.plan)
                    self.assertEqual(groups, tuple((index, index + 10) for index in range(1, 11)))
                    self.assertEqual(paired_runtime.worker_processes(options), 2)
                    workers, endpoints = tuple(range(1, 11)), tuple(range(11, 21))
                else:
                    _owner, controller, groups, images, _options = runtime._planned_groups(
                        prepared.experiment, prepared.plan)
                    self.assertEqual(controller, 1)
                    width = 2 if small else 4
                    self.assertEqual(groups, tuple((index + 2, tuple(range(
                        12 + index * width, 12 + (index + 1) * width))) for index in range(10)))
                    workers, endpoints = tuple(range(2, 12)), tuple(range(12, 32 if small else 52))
                self.assertEqual(images['subscriber'].target_vm_ids, workers)
                self.assertEqual(images['publisher'].target_vm_ids, endpoints)
                result = {'procedure_id': 'image_classification', 'resolved_inputs': expected,
                          'observed_images': _observed_images(images)}
                protocol = {'worker_processes': 20 if mist else 10 if small else 30}
                with mock.patch.object(analysis._FAST, '_case_lock',
                                       return_value=(prepared.experiment, prepared.plan)):
                    analysis._FAST._configured_case_lock(root, result, case, protocol)
                    with self.assertRaisesRegex(ValueError, 'interpreter count'):
                        analysis._FAST._configured_case_lock(root, result, case,
                                                            {'worker_processes': 1})


class ModelInputTests(unittest.TestCase):
    """Resolve model measurements separately from full-quota normalization inputs."""

    def test_figure8_resources_and_owned_plans(self):
        """Check the local and offloaded cases at measured and normalized quotas."""
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        from modules.benchmarks.image_classification import local_runtime, runtime
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        catalog = json.loads((ROOT / 'projects/ccgrid-2023/cases.json').read_bytes())
        cases = [case for case in catalog['cases'] if case['figure'] == 8]
        shapes = {
            'r02-f08-local': [('endpoint', 1, 1, 1, 0.5)],
            'r02-f08-local-normalize': [('endpoint', 1, 1, 1, 1.0)],
            'r02-f08-offload': [('cloud', 1, 4, 4, 1.0), ('edge', 1, 2, 2, 0.75),
                                ('endpoint', 2, 1, 1, 0.5)],
            'r02-f08-offload-normalize': [('cloud', 1, 4, 4, 1.0), ('edge', 1, 4, 4, 1.0),
                                          ('endpoint', 1, 1, 1, 1.0)],
        }
        self.assertEqual({case['case'] for case in cases}, shapes.keys())
        baseline = _intent(json.loads(stock_case(1, 1).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                experiment = yaml.safe_load((ROOT / 'projects/ccgrid-2023' /
                                             (case['case'] + '.yaml')).read_bytes())
                local = case.get('backend') == 'local_combined'
                normalize = case['case'].endswith('-normalize')
                environment, software = copy.deepcopy(baseline[1:])
                for document, kind in ((environment, 'Environment'), (software, 'Software')):
                    document.update(schema_version=1, kind='Continuum' + kind)
                environment['provider']['config'].update(
                    guest_release='22.04', cpu_pin=True, delete_on_exit=True, netperf=False)
                modules = software['software']['modules']
                modules[-1]['assign_to'] = {'match': {'cluster': 'endpoint-1'}}
                if local:
                    software['software']['modules'] = [modules[-1]]
                else:
                    modules[0]['type'] = 'kubeedge'
                    modules[0]['assign_to'] = {'any_of': [{'tier': 'cloud'}, {'tier': 'edge'}]}
                experiment['use'] = {'environment': './environment.yaml',
                                     'software': './software.yaml'}
                self.assertEqual(experiment['benchmark']['id'], case['case'])
                self.assertEqual(experiment['run'], {
                    'targets': ['infrastructure', 'software', 'benchmark'],
                    'registry_refresh': 'missing'})
                config = experiment['benchmark']['config']
                self.assertEqual(config, {
                    'frequency': 5, 'duration': 300, 'applications_per_worker': 1,
                    'application_worker_cpu': 1 if local else 3.5 if normalize else 1.5,
                    'application_worker_memory': 1 if local else
                    3500 / 1024 if normalize else 1500 / 1024,
                    'application_endpoint_cpu': 1, 'application_endpoint_memory': 1})
                pins = copy.deepcopy(baseline[0]['benchmark']['config']['image_pins'])
                config['image_pins'] = {'combined': pins['subscriber']} if local else pins
                clusters = experiment['infrastructure']['clusters']
                self.assertEqual([_vm_shape(c) for c in clusters], shapes[case['case']])
                self.assertEqual(experiment['infrastructure']['network'], {
                    'emulation': not local and not normalize, 'wireless_preset': '4g',
                    'overrides': {'edge_endpoint_throughput': 8.0}
                    if not local and not normalize else {}})
                root = Path(temporary)
                for name, document in (('experiment', experiment), ('environment', environment),
                                       ('software', software)):
                    (root / (name + '.yaml')).write_text(yaml.safe_dump(document))
                prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                runtime.preflight(prepared)
                if local:
                    _owner, vm, images, _options = local_runtime.planned_scope(
                        prepared.experiment, prepared.plan)
                    self.assertEqual(vm, 1)
                    self.assertEqual(images['combined'].target_vm_ids, (1,))
                else:
                    _owner, controller, groups, images, _options = runtime._planned_groups(
                        prepared.experiment, prepared.plan)
                    endpoints = (3,) if normalize else (3, 4)
                    self.assertEqual((controller, groups), (1, ((2, endpoints),)))
                    self.assertEqual(images['subscriber'].target_vm_ids, (2,))
                    self.assertEqual(images['publisher'].target_vm_ids, endpoints)

                lock = root / 'experiment.lock'
                lock.write_bytes(prepared.serialized)
                native = _observed_images(images)
                result = {'artifacts': {'experiment.lock': {'path': lock.name}},
                          'lock_sha256': 'sha256:' + hashlib.sha256(lock.read_bytes()).hexdigest(),
                          'resolved_inputs': {key: value for key, value in config.items()
                                              if key != 'image_pins'}, 'observed_images': native}
                analysis = load_project('ccgrid-2023')
                protocol = {'worker_processes': 1 if local or not normalize else 3}
                policy = analysis._model_settings(root, result, case['case'], protocol)
                self.assertEqual(policy['worker_processes'], protocol['worker_processes'])
                self.assertEqual(policy['endpoint_quota'], 1 if normalize else 0.5)
                if not local:
                    with self.assertRaisesRegex(ValueError, 'interpreter count'):
                        analysis._model_settings(root, result, case['case'],
                                                 {'worker_processes': 2})
                bad = copy.deepcopy(result)
                bad['observed_images'][0]['manifest_digest'] = 'sha256:' + 'f' * 64
                with self.assertRaisesRegex(ValueError, 'image declaration'):
                    analysis._model_settings(root, bad, case['case'], protocol)
                bad = copy.deepcopy(result)
                bad['observed_images'].append(copy.deepcopy(native[0]))
                with self.assertRaisesRegex(ValueError, 'roles/counts'):
                    analysis._model_settings(root, bad, case['case'], protocol)
                # A fresh valid lock with a changed quota is still a different study case.
                changed = copy.deepcopy(experiment)
                changed['infrastructure']['clusters'][-1]['resources']['vms']['spec'][
                    'cpu_quota'] = 0.6
                (root / 'experiment.yaml').write_text(yaml.safe_dump(changed))
                altered = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                lock.write_bytes(altered.serialized)
                result['lock_sha256'] = 'sha256:' + hashlib.sha256(lock.read_bytes()).hexdigest()
                with substitute_lock_on_hash(analysis._FAST, lock, prepared.serialized):
                    with self.assertRaisesRegex(ValueError, 'configured VM'):
                        analysis._model_settings(root, result, case['case'], protocol)
                    self.assertEqual(lock.read_bytes(), prepared.serialized)


class CcgridAnalysisTests(unittest.TestCase):
    """Keep published repeat and model boundaries distinct from legacy extraction."""

    def setUp(self):
        self.analysis = load_project("ccgrid-2023")

    def test_figure6_repetitions_match_images_across_registry_ports(self):
        """A changed config digest still invalidates the shared selection."""
        # pylint: disable=protected-access
        image = {'role': 'publisher', 'vm_id': 12, 'manifest_digest': 'sha256:' + '1' * 64,
                 'config_digest': 'sha256:' + '2' * 64}
        protocol = {'observed_images': [image], 'resolved_inputs': {}, 'placements': []}
        case = {'study': 'CCGRID', 'figure': 6}
        for port in (5001, 5002, 5003):
            staged = {**image, 'staged_ref': f'127.0.0.1:{port}/publisher'}
            result = {**protocol, 'observed_images': [staged]}
            self.analysis._FAST._check_run_inputs(result, protocol, case)
            staged['config_digest'] = 'sha256:' + '3' * 64
            with self.assertRaisesRegex(ValueError, 'observed_images'):
                self.analysis._FAST._check_run_inputs(result, protocol, case)

    def test_figure6_cli_keeps_three_paired_runs_per_deployment(self):
        """Communication includes queueing and uses the spread of within-run differences."""
        # pylint: disable=protected-access
        cohort = {'input_set': 'fixture'}
        report = {'study': 'CCGRID', 'input_cohorts': {'mqtt': cohort}, 'cases': []}
        cases = {}
        for offset, shape in enumerate(('cloud', 'edge-large', 'edge-small', 'mist')):
            identity = 'r02-f06-' + shape
            # RTT minus service gives 9, 12, 12 ms plus the deployment offset.
            metrics = {f'{identity}-{index}': {'rtt_ms': rtt + offset, 'service_ms': service,
                                               'queue_ms': 1}
                       for index, (rtt, service) in enumerate(((11, 2), (16, 4), (18, 6)))}
            runs = [{'run_id': name, 'result_sha256': hashlib.sha256(name.encode()).hexdigest()}
                    for name in metrics]
            cases[identity] = offset, [(run['run_id'], run['result_sha256']) for run in runs]
            report['cases'].append({'case': identity, 'figure': 6, 'status': 'complete',
                'configured_case_lock_replayed': True, 'observations_complete': True,
                'measurement_family': 'mqtt', 'input_identity': cohort,
                'protocol_sha256': hashlib.sha256(identity.encode()).hexdigest(),
                'selected_runs': runs, 'run_metrics': metrics})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text('{"schema_version":1,"cases":{}}')
            output = root / 'figure6'
            with mock.patch.object(self.analysis, 'analyze', return_value=report):
                self.assertEqual(self.analysis.main([str(selection), str(root / 'report.json'),
                    '--figure6-dir', str(output)]), 0)
            self.assertTrue((output / 'figure6.pdf').read_bytes().startswith(b'%PDF'))
            rows = json.loads((output / 'figure6-values.json').read_bytes())['cases']
            self.assertCountEqual([row['case'] for row in rows], cases)
            for row in rows:
                offset, bindings = cases[row['case']]
                self.assertCountEqual(
                    [(run['run_id'], run['result_sha256']) for run in row['runs']], bindings)
                self.assertEqual(row['mean_ms'], {'communication': 11 + offset, 'processing': 4,
                                                  'end_to_end': 15 + offset})
                for metric, variance in (('communication', 2), ('processing', 8 / 3),
                                         ('end_to_end', 26 / 3)):
                    self.assertAlmostEqual(row['std_ms'][metric], variance ** 0.5)
            missing = report['cases'][-1]
            del missing['run_metrics'][missing['selected_runs'].pop()['run_id']]
            with self.assertRaises(ValueError):
                self.analysis._FAST.render_breakdown(report, root / 'missing',
                                                     case_catalog=self.analysis.catalog())
            self.assertFalse((root / 'missing').exists())

    def test_preparation_uses_normalization_only_and_keeps_observations_separate(self):
        """Admitted record fixtures retain producer provenance across different programs."""
        # pylint: disable=protected-access
        report = {'study': 'CCGRID', 'cases': [], 'policy': 'fixture equal run weighting',
                  'catalog_sha256': 'f' * 64}
        policies = {}
        for name, metrics in (
                ('local', {'local_processing_ms': 900, 'local_latency_ms': 950}),
                ('local-normalize', {'local_processing_ms': 100}),
                ('offload', {'service_ms': 800, 'preparation_ms': 700, 'rtt_ms': 990}),
                ('offload-normalize', {'service_ms': 50, 'preparation_ms': 20,
                                        'payload_bytes': 100000})):
            identity = 'r02-f08-' + name
            data = {'src/images/photo.jpg': {'sha256': 'a' * 64, 'size': 100},
                    'src/model.tflite': {'sha256': 'b' * 64, 'size': 20},
                    'src/labels.txt': {'sha256': 'c' * 64, 'size': 10}}
            producers = ({'combined': {'data': data, 'program': 'combined'}}
                         if name.startswith('local') else
                         {'publisher': {'data': {k: v for k, v in data.items()
                                                if k.startswith('src/images/')},
                                        'program': 'publisher'},
                          'subscriber': {'data': {k: v for k, v in data.items()
                                                 if not k.startswith('src/images/')},
                                         'program': 'subscriber'}})
            inputs = {'input_set': 'fixture', 'asset_manifest_sha256': 'd' * 64,
                      'producers': producers}
            raw = json.dumps({'run_id': name}).encode()
            report['cases'].append({'case': identity, 'figure': 8, 'status': 'complete',
                'observations_complete': True, 'metrics': {key: {'mean': value, 'runs': 1}
                    for key, value in metrics.items()}, 'input_identity': inputs,
                'input_identities': {name: inputs}, 'selected_runs': [{'run_id': name,
                    'directory': name, 'result_sha256': hashlib.sha256(raw).hexdigest(),
                    'evidence': {'path': name + '.json', 'sha256': 'b' * 64}}],
                'protocol': {}, 'protocol_sha256': name, 'limitations': {name: ['fixture limits']}})
            policies[identity] = {'frequency_hz': 5, 'endpoint_cores': 1,
                'endpoint_quota': 0.5, 'worker_cores': 2, 'worker_quota': 0.75,
                'publishers': 2, 'bandwidth_mbps': 8}
        with tempfile.TemporaryDirectory() as home, \
             mock.patch.object(self.analysis, '_model_settings',
                               side_effect=lambda _directory, _result, identity, _protocol:
                               policies[identity]):
            bundles = Path(home)
            for record in report['cases']:
                name = record['selected_runs'][0]['run_id']
                (bundles / name).mkdir()
                (bundles / name / 'result.json').write_text(json.dumps({'run_id': name}))
            prepared = self.analysis._prepare_figure8(report, bundles)
            self.assertEqual(prepared['status'], 'prepared')
            self.assertEqual(prepared['coefficients'], {
                'local_processing_seconds': 0.1, 'offload_worker_service_seconds': 0.05,
                'publisher_preparation_wall_seconds': 0.02, 'mean_payload_bytes': 100000})
            self.assertEqual(prepared['observations']['A']['metrics']['local_latency_ms']['mean'],
                             950)
            self.assertEqual(prepared['model_coordinates']['B']['bandwidth']['demand'], 4)
            self.assertEqual(prepared['model_coordinates']['B']['worker_processing']['demand'],
                             0.5)
            self.assertEqual(prepared['sources']['r02-f08-local']['limitations'],
                             {'local': ['fixture limits']})
            report['figure8_preparation'] = prepared
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                output = root / 'figure8'
                source = root / 'selection.json'
                source.write_text('{}')
                with mock.patch.object(self.analysis, 'analyze', return_value=report):
                    self.assertEqual(self.analysis.main([str(source), str(root / 'report.json'),
                        '--figure8-dir', str(output)]), 0)
                self.assertTrue((output / 'figure8.png').read_bytes().startswith(b'\x89PNG'))
                sidecar = json.loads((output / 'figure8-values.json').read_bytes())
                self.assertEqual(sidecar['points'][0], {'label': 'A', 'capacity': 0.5,
                    'demand': 0.5, 'color': 'red'})
                self.assertTrue(sidecar['preparation']['model_coordinates']['A']['viable'])
                self.assertEqual(sidecar['points'][1]['demand'], 0.5)
                self.assertEqual(sidecar['palette'], {'red': '#F8CECC', 'yellow': '#FFF2CC',
                                                      'blue': '#DAE8FC', 'green': '#D5E8D4'})
                self.assertEqual(sidecar['preparation']['observations']['B']['metrics'][
                    'service_ms']['mean'], 800)
                self.assertIn('equal axis scales', sidecar['boundary'])
                self.assertIn('configured', sidecar['qualification'])
                with self.assertRaises(FileExistsError):
                    self.analysis.render_figure8(report, output)
                altered = copy.deepcopy(report)
                altered['figure8_preparation']['model_coordinates']['A']['processing'][
                    'demand'] = 900
                with self.assertRaisesRegex(ValueError, 'normalization-derived'):
                    self.analysis.render_figure8(altered, Path(temporary) / 'invalid')
                altered = copy.deepcopy(report)
                altered['figure8_preparation']['status'] = 'incomplete'
                with self.assertRaisesRegex(ValueError, 'four prepared'):
                    self.analysis.render_figure8(altered, Path(temporary) / 'invalid')
                altered = copy.deepcopy(report)
                altered['cases'][0]['selected_runs'][0]['run_id'] = 'offload'
                with self.assertRaisesRegex(ValueError, 'provenance'):
                    self.analysis.render_figure8(altered, Path(temporary) / 'invalid')
                altered = copy.deepcopy(report)
                altered['figure8_preparation']['coefficients']['local_processing_seconds'] = 9
                with self.assertRaisesRegex(ValueError, 'coefficients differ'):
                    self.analysis.render_figure8(altered, Path(temporary) / 'invalid')
                altered = copy.deepcopy(report)
                altered['cases'][-1]['metrics']['service_ms']['mean'] = float('inf')
                with self.assertRaisesRegex(ValueError, 'finite'):
                    self.analysis.render_figure8(altered, Path(temporary) / 'invalid')
                altered = copy.deepcopy(report)
                altered['figure8_preparation']['sources']['r02-f08-local']['limitations'] = {}
                with self.assertRaisesRegex(ValueError, 'provenance'):
                    self.analysis.render_figure8(altered, Path(temporary) / 'invalid')
                self.assertFalse((Path(temporary) / 'invalid').exists())
            report['cases'][-1]['input_identity']['producers']['subscriber']['data'][
                'src/model.tflite']['sha256'] = 'e' * 64
            incompatible = self.analysis._prepare_figure8(report, bundles)
            self.assertEqual(incompatible['status'], 'incomplete')
            self.assertFalse(incompatible['model_coordinates'])
            self.assertIn('fingerprints differ', incompatible['reasons'][0])
            report['cases'][0]['selected_runs'][0]['result_sha256'] = '0' * 64
            changed_result = self.analysis._prepare_figure8(report, bundles)
            self.assertIn('Selected result SHA-256 differs', changed_result['reasons'][0])
            report['cases'][0]['observations_complete'] = False
            incomplete = self.analysis._prepare_figure8(report, bundles)
            self.assertFalse(incomplete['coefficients'])
            self.assertIn('Required native metrics incomplete', incomplete['reasons'][0])

    def test_figure8_legacy_color_priority(self):
        """Red takes priority at equality; fixed preference cutoffs follow in order."""
        # pylint: disable=protected-access
        for capacity, demand, color in ((0.5, 0.5, 'red'), (1, 2, 'red'),
                (3, 0.5, 'yellow'), (3, 0.500001, 'blue'), (3, 2, 'blue'),
                (3, 2.000001, 'green')):
            self.assertEqual(self.analysis._figure8_color(capacity, demand), color)

    def test_exact_catalog_and_published_three_runs(self):
        """Only Figure 6 has an exact recovered published repeat count."""
        cases = self.analysis.catalog()["cases"]
        self.assertEqual(len(cases), 17)
        self.assertEqual({f: sum(c["figure"] == f for c in cases)
                          for f in (6, 7, 8)}, {6: 4, 7: 9, 8: 4})
        self.assertTrue(all(c["published_runs"] == 3 for c in cases if c["figure"] == 6))
        self.assertTrue(all("published_runs" not in c for c in cases if c["figure"] != 6))
        # Figure 7 shares the FAST Figure 5 inputs.
        project = ROOT / 'projects/ccgrid-2023'
        self.assertEqual({path.stem for path in project.glob('r02-*.yaml')},
                         {case['case'] for case in cases if case['figure'] != 7})

    def test_paper_viability_includes_equality_all_constraints(self):
        """Each independent inequality accepts equality and rejects strict excess."""
        self.assertTrue(self.analysis.local_viable(0.2, 5, 1, 1))
        self.assertFalse(self.analysis.local_viable(0.200001, 5, 1, 1))
        self.assertTrue(self.analysis.offload_viable(0.1, 0.2, 5, 2, 1, 1, 1, 1, 8, 8))
        for index in (0, 1, 8):
            values = [0.1, 0.2, 5, 2, 1, 1, 1, 1, 8, 8]
            values[index] *= 1.001
            with self.subTest(index=index):
                self.assertFalse(self.analysis.offload_viable(*values))
        with self.assertRaises(ValueError):
            self.analysis.local_viable(-1, 5, 1, 1)

    def test_payload_demand_uses_bytes_decimal_mbps(self):
        """The demand formula does not mistake decimal bytes for binary units."""
        self.assertEqual(self.analysis.payload_mbps(100000, 5), 4)

    def test_local_constraints_report_equality_and_signed_headroom(self):
        """Normalized demand and capacity retain the exact inclusive boundary."""
        equal = self.analysis.local_constraints(0.25, 4, 2, 0.5)
        self.assertEqual(equal, {"processing": {"demand": 1.0, "capacity": 1.0,
                         "headroom": 0.0, "unit": "normalized cores", "passes": True},
                         "viable": True})
        over = self.analysis.local_constraints(0.3125, 4, 2, 0.5)
        self.assertEqual(over["processing"]["headroom"], -0.25)
        self.assertFalse(over["processing"]["passes"])
        self.assertFalse(over["viable"])

    def test_offload_constraints_identify_each_independent_failure(self):
        """Processing, preparation and explicit bandwidth can fail separately."""
        values = [0.125, 0.25, 4, 2, 2, 0.5, 1, 1, 8, 8]
        equal = self.analysis.offload_constraints(*values)
        names = ("worker_processing", "endpoint_preparation", "bandwidth")
        self.assertTrue(equal["viable"])
        for name in names:
            self.assertEqual(equal[name]["demand"], equal[name]["capacity"])
            self.assertEqual(equal[name]["headroom"], 0)
            self.assertTrue(equal[name]["passes"])
        self.assertEqual(equal["bandwidth"]["unit"], "decimal Mbps")
        for index, failed in ((0, "worker_processing"), (1, "endpoint_preparation"),
                              (8, "bandwidth")):
            changed = list(values)
            changed[index] *= 1.25
            with self.subTest(failed=failed):
                report = self.analysis.offload_constraints(*changed)
                self.assertEqual([name for name in names if not report[name]["passes"]],
                                 [failed])
                self.assertLess(report[failed]["headroom"], 0)
                self.assertFalse(report["viable"])

    def test_boolean_and_breakdown_match_independent_fixed_cases(self):
        """Fractional quotas, endpoint counts and simultaneous excess stay distinct."""
        for values, expected in (((0.125, 4, 2, 0.5), True),
                                 ((0.25, 8, 2, 0.5), False),
                                 ((0.125, 8, 4, 0.25), True)):
            with self.subTest(local=values):
                self.assertIs(self.analysis.local_viable(*values), expected)
                self.assertIs(self.analysis.local_constraints(*values)["viable"], expected)
        for values, expected, failed in (
                ((0.0625, 0.125, 8, 4, 4, 0.5, 2, 0.5, 4, 8), True, []),
                ((0.125, 0.25, 8, 4, 4, 0.5, 2, 0.5, 16, 8), False,
                 ["worker_processing", "endpoint_preparation", "bandwidth"]),
                ((0.125, 0.125, 8, 2, 4, 0.5, 2, 0.5, 8, 8), True, [])):
            with self.subTest(offload=values):
                report = self.analysis.offload_constraints(*values)
                self.assertIs(self.analysis.offload_viable(*values), expected)
                self.assertIs(report["viable"], expected)
                self.assertEqual([name for name in ("worker_processing", "endpoint_preparation",
                                                   "bandwidth") if not report[name]["passes"]],
                                 failed)

    def test_constraint_inputs_reject_nonpositive_bool_and_nonfinite_every_position(self):
        """Shared numeric admission applies to both public diagnostics and booleans."""
        for diagnostic, boolean, values in (
                (self.analysis.local_constraints, self.analysis.local_viable, [0.25, 4, 2, 0.5]),
                (self.analysis.offload_constraints, self.analysis.offload_viable,
                 [0.125, 0.25, 4, 2, 2, 0.5, 1, 1, 8, 8])):
            for index in range(len(values)):
                for bad in (True, False, 0, -1, float("nan"), float("inf")):
                    changed = list(values)
                    changed[index] = bad
                    with self.subTest(function=diagnostic.__name__, index=index, bad=bad):
                        for function in (diagnostic, boolean):
                            with self.assertRaises(ValueError):
                                function(*changed)

    def test_derived_overflow_rejects_instead_of_emitting_infinite_model_proof(self):
        """Finite inputs may overflow; the legacy inf<=inf result is not a proof."""
        for function, values in (
                (self.analysis.local_constraints, [1e308, 1e308, 1e308, 1e308]),
                (self.analysis.local_viable, [1e308, 1e308, 1e308, 1e308]),
                (self.analysis.offload_constraints,
                 [1e308, 0.25, 4, 2, 1e308, 1e308, 1, 1, 8, 8]),
                (self.analysis.offload_viable,
                 [1e308, 0.25, 4, 2, 1e308, 1e308, 1, 1, 8, 8])):
            with self.subTest(function=function.__name__), self.assertRaises(ValueError):
                function(*values)
        with self.assertRaises((ValueError, OverflowError)):
            self.analysis.local_constraints(10**10000, 1, 1, 1)

    def test_actual_reader_rejects_non_three_repeat_deployment(self):
        """The repeat rule is enforced by the reader, not just catalog prose."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected, chosen = selection_fixture(
                root, load_project("fastcontinuum-2023"), flower=True)
            case = next(c for c in self.analysis.catalog()["cases"] if c["figure"] == 6)
            chosen["protocol"].update(case=case["case"],
                                       source_sha256=case["current_source_SHA256"],
                                       decisions=case["required_decisions"])
            fast = load_project("fastcontinuum-2023")
            chosen["protocol_sha256"] = fast.digest(json.dumps(
                chosen["protocol"], sort_keys=True, separators=(",", ":")).encode())
            selected["cases"] = {case["case"]: chosen}
            report = self.analysis.analyze(selected, root)
            record = next(c for c in report["cases"] if c["case"] == case["case"])
            self.assertIn("Published repetition count differs", record["reasons"])

            run, = chosen['runs']
            sources = run['producers']
            selection = {'schema_version': 2, 'cases': {case['case']: [run['directory']]},
                         'asset_manifest': sources['publisher']['asset_manifest']['path'],
                         'producers': {role: {k: ref[k]['path'] for k in ('expected', 'observed')}
                                       for role, ref in sources.items()}}
            report = self.analysis.analyze(selection, root)
            record = next(c for c in report['cases'] if c['case'] == case['case'])
            self.assertIn('Published repetition count differs', record['reasons'])

    def test_report_requires_figure8_preparation_even_with_complete_cases(self):
        """Complete observations can still leave the model inputs incompatible."""
        cases = [{'case': case['case'], 'figure': case['figure'], 'status': 'complete',
                  'observations_complete': True} for case in self.analysis.catalog()['cases']]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text('{"schema_version":1,"cases":{}}')
            for status, expected in (('incomplete', 2), ('prepared', 0)):
                report = {'study': 'CCGRID', 'cases': cases,
                          'figure8_preparation': {'status': status}}
                with self.subTest(status=status), \
                     mock.patch.object(self.analysis, 'analyze', return_value=report):
                    self.assertEqual(self.analysis.main([str(selection), str(root / status)]),
                                     expected)

    def test_cli_uses_preparation_and_keeps_exclusive_output(self):
        """An empty CLI selection explicitly reports missing preparation and exits 2."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text('{"schema_version":1,"cases":{}}')
            output = root / 'report.json'
            self.assertEqual(self.analysis.main([str(selection), str(output)]), 2)
            report = json.loads(output.read_bytes())
            self.assertEqual(len(report['cases']), 17)
            self.assertTrue(all(case['status'] == 'missing' for case in report['cases']))
            self.assertEqual(report['figure8_preparation']['status'], 'incomplete')
            with self.assertRaises(FileExistsError):
                self.analysis.main([str(selection), str(output)])
            fresh = root / 'fresh.json'
            figures = root / 'figure8'
            with self.assertRaisesRegex(ValueError, 'four prepared'):
                self.analysis.main([str(selection), str(fresh), '--figure8-dir', str(figures)])
            with self.assertRaisesRegex(ValueError, 'conflict'):
                self.analysis.main([str(selection), str(figures / 'report.json'),
                    '--figure8-dir', str(figures)])
            with self.assertRaises(FileExistsError):
                self.analysis.main([str(selection), str(output), '--figure8-dir', str(figures)])
            self.assertFalse(fresh.exists())
            self.assertFalse(figures.exists())
