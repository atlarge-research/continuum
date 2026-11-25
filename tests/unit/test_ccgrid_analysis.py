"""CCGRID mathematical/catalog fixtures, never physical measurements."""

import unittest
import configparser
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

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


class CcgridAnalysisTests(unittest.TestCase):
    """Keep published repeat and model boundaries distinct from legacy extraction."""

    def setUp(self):
        self.analysis = load_project("ccgrid-2023")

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
