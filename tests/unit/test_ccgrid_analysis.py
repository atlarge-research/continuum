"""CCGRID mathematical/catalog fixtures, never physical measurements."""

import unittest
import configparser
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from unittest import mock

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from tests.unit.test_fastcontinuum_analysis import ROOT, load_project, selection_fixture


class DeploymentInputTests(unittest.TestCase):
    """Keep complete deployment plans separate from their held physical qualification."""

    def test_figure6_sources_resources_and_owned_plans(self):
        """Historical declarations bind three managed shapes and ten explicit Mist pairs."""
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        from modules.benchmarks.image_classification import paired_runtime, runtime
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        catalog = json.loads((ROOT / 'projects/ccgrid-2023/cases.json').read_bytes())
        cases = [case for case in catalog['cases'] if case['figure'] == 6]
        self.assertEqual({case['case'] for case in cases}, {
            'r02-f06-cloud', 'r02-f06-edge-large', 'r02-f06-edge-small', 'r02-f06-mist'})
        baseline = _intent(json.loads(stock_case(1, 1).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                source = subprocess.check_output(
                    ['git', 'show', catalog['source_commit'] + ':' + case['source']], cwd=ROOT)
                for key in ('current_source_SHA256', 'historical_source_SHA256'):
                    self.assertEqual(hashlib.sha256(source).hexdigest(), case[key])
                declarations = configparser.ConfigParser()
                declarations.read_string(source.decode())
                for section, values in case['source_declarations'].items():
                    for key, value in values.items():
                        self.assertEqual(declarations[section][key], value)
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
                if mist:
                    self.assertEqual([(c['id'], c['tier'], c['resources']['vms'])
                                      for c in clusters],
                        [('processing-endpoints', 'endpoint', {'count': 10, 'spec': {
                            'cores': 2, 'memory_gb': 2, 'cpu_quota': 0.5}}),
                         ('sender-endpoints', 'endpoint', {'count': 10, 'spec': {
                             'cores': 1, 'memory_gb': 1, 'cpu_quota': 0.5}})])
                else:
                    source_infra = case['source_declarations']['infrastructure']
                    self.assertEqual([c['tier'] for c in clusters], ['cloud', 'edge', 'endpoint']
                                     if edge else ['cloud', 'endpoint'])
                    for cluster in clusters:
                        tier = cluster['tier']
                        self.assertEqual(cluster['resources']['vms'], {
                            'count': int(source_infra[tier + '_nodes']), 'spec': {
                                'cores': int(source_infra[tier + '_cores']),
                                'cpu_quota': float(source_infra[tier + '_quota']),
                                'memory_gb': 1 if tier == 'endpoint' else
                                2 if tier == 'edge' and small else 4}})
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


class ModelInputTests(unittest.TestCase):
    """Resolve model measurements separately from full-quota normalization inputs."""

    def test_figure8_sources_resources_and_owned_plans(self):
        """Private fixture profiles close all four literal historical topologies."""
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        from modules.benchmarks.image_classification import local_runtime, runtime
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        catalog = json.loads((ROOT / 'projects/ccgrid-2023/cases.json').read_bytes())
        cases = [case for case in catalog['cases'] if case['figure'] == 8]
        self.assertEqual({case['case'] for case in cases}, {
            'r02-f08-local', 'r02-f08-local-normalize',
            'r02-f08-offload', 'r02-f08-offload-normalize'})
        baseline = _intent(json.loads(stock_case(1, 1).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                source = subprocess.check_output(
                    ['git', 'show', catalog['source_commit'] + ':' + case['source']], cwd=ROOT)
                for key in ('current_source_SHA256', 'historical_source_SHA256'):
                    self.assertEqual(hashlib.sha256(source).hexdigest(), case[key])
                declarations = configparser.ConfigParser()
                declarations.read_string(source.decode())
                for section, values in case['source_declarations'].items():
                    for key, value in values.items():
                        self.assertEqual(declarations[section][key], value)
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
                source_infra = case['source_declarations']['infrastructure']
                clusters = experiment['infrastructure']['clusters']
                self.assertEqual([cluster['tier'] for cluster in clusters],
                                 ['endpoint'] if local else ['cloud', 'edge', 'endpoint'])
                for cluster in clusters:
                    tier = cluster['tier']
                    self.assertEqual(cluster['resources']['vms'], {
                        'count': int(source_infra[tier + '_nodes']),
                        'spec': {'cores': int(source_infra[tier + '_cores']),
                                 'cpu_quota': float(source_infra[tier + '_quota']),
                                 'memory_gb': 4 if tier == 'cloud' else
                                 (4 if normalize else 2) if tier == 'edge' else 1}})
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
                declarations = images
                native = [{'role': role, 'vm_id': vm_id,
                           'source_ref': image.source_ref,
                           'manifest_digest': image.source_digest,
                           'config_digest': image.expected_config_digest}
                          for role, image in declarations.items()
                          for vm_id in image.target_vm_ids]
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
                with self.assertRaisesRegex(ValueError, 'configured VM'):
                    analysis._model_settings(root, result, case['case'], protocol)


class CcgridAnalysisTests(unittest.TestCase):
    """Keep published repeat and model boundaries distinct from legacy extraction."""

    def setUp(self):
        self.analysis = load_project("ccgrid-2023")

    def test_preparation_uses_normalization_only_and_keeps_observations_separate(self):
        """Admitted record fixtures retain producer provenance across different programs."""
        # pylint: disable=protected-access
        report = {'cases': [], 'policy': 'fixture equal run weighting', 'catalog_sha256': 'f' * 64}
        selection = {'cases': {}}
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
            report['cases'].append({'case': identity, 'figure': 8,
                'observations_complete': True, 'metrics': {key: {'mean': value, 'runs': 1}
                    for key, value in metrics.items()}, 'input_identity': inputs,
                'input_identities': {name: inputs}, 'selected_runs': [{'run_id': name,
                    'directory': name, 'result_sha256': 'a' * 64,
                    'evidence': {'path': name + '.json', 'sha256': 'b' * 64}}],
                'protocol_sha256': name, 'limitations': {name: ['fixture limits']}})
            raw = json.dumps({'run_id': 'fixture'}).encode()
            selection['cases'][identity] = {'protocol': {}, 'runs': [{'directory': name,
                'run_id': 'fixture', 'result_sha256': hashlib.sha256(raw).hexdigest()}]}
            policies[identity] = {'frequency_hz': 5, 'endpoint_cores': 1,
                'endpoint_quota': 0.5, 'worker_cores': 2, 'worker_quota': 0.75,
                'publishers': 2, 'bandwidth_mbps': 8}
        directory = mock.MagicMock()
        (directory / 'result.json').read_bytes.return_value = raw
        with mock.patch.object(self.analysis._FAST, '_contained', return_value=directory), \
             mock.patch.object(self.analysis, '_model_settings',
                               side_effect=lambda _directory, _result, identity, _protocol:
                               policies[identity]):
            prepared = self.analysis._prepare_figure8(report, selection, '.')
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
                output = Path(temporary) / 'figure8'
                self.analysis.render_figure8(report, output)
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
                self.assertIn('held', sidecar['qualification'])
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
            incompatible = self.analysis._prepare_figure8(report, selection, '.')
            self.assertEqual(incompatible['status'], 'incomplete')
            self.assertFalse(incompatible['model_coordinates'])
            self.assertIn('fingerprints differ', incompatible['reasons'][0])
            selection['cases']['r02-f08-local']['runs'][0]['result_sha256'] = '0' * 64
            changed_result = self.analysis._prepare_figure8(report, selection, '.')
            self.assertIn('Selected result SHA-256 differs', changed_result['reasons'][0])
            report['cases'][0]['observations_complete'] = False
            incomplete = self.analysis._prepare_figure8(report, selection, '.')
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
        for case in cases:
            self.assertEqual(hashlib.sha256((ROOT / case["source"]).read_bytes()).hexdigest(),
                             case["current_source_SHA256"])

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
            selected, chosen = selection_fixture(root, load_project("fastcontinuum-2023"))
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

    def test_all_cases_accounted_while_backend_is_held(self):
        """Missing local/wider observations remain missing rather than zeros."""
        report = self.analysis.analyze({"schema_version": 1, "cases": {}}, ".")
        self.assertEqual(len(report["cases"]), 17)
        self.assertTrue(all(c["status"] == "missing" for c in report["cases"]))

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
            self.assertEqual(report['figure8_preparation']['status'], 'incomplete')
            with self.assertRaises(FileExistsError):
                self.analysis.main([str(selection), str(output)])
            with mock.patch.object(self.analysis, 'render_figure8') as renderer:
                fresh = root / 'fresh.json'
                figures = root / 'figure8'
                self.assertEqual(self.analysis.main([str(selection), str(fresh),
                    '--figure8-dir', str(figures)]), 2)
                renderer.assert_called_once()
                with self.assertRaisesRegex(ValueError, 'conflicts'):
                    self.analysis.main([str(selection), str(figures / 'report.json'),
                        '--figure8-dir', str(figures)])
                with self.assertRaises(FileExistsError):
                    self.analysis.main([str(selection), str(output),
                        '--figure8-dir', str(figures)])
