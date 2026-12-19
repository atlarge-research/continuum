"""Reproduce the R07 CPU plots' inputs without access to the original deployment."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import result_bundle
from modules.benchmarks.analysis import sha
from modules.benchmarks.stress.replay import replay
from tests.unit.stress_replay_fixtures import native_bundle
from tests.unit.test_stress_inputs import RUN_ID, moved_inputs, replace_artifact
from tests.unit.test_stress_runtime import prepared


PROJECT = Path(__file__).resolve().parents[3]/'projects/kata-isolation'
SPEC = importlib.util.spec_from_file_location('r07_results', PROJECT/'cpu_results.py')
results = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(results)
CATALOG = decode_json((PROJECT/'cases.json').read_bytes())


def _prepared(root, workers, pods, *, runtime):
    """Feed the native fixture a generated experiment and its two private profiles."""
    prepared(root, workers, pods, runtime=runtime)
    arm = {'runc': 'runc', 'kata-qemu': 'kata-qemu-overlayfs', 'kata-fc': 'kata-fc-devmapper'}
    case = f'r07-cpu-strong-{arm[runtime]}-w{workers}'
    (root/'environment.yaml').rename(root/'kata-study-local.yaml')
    (root/'software.yaml').rename(root/f'kata-study-{runtime}-local.yaml')
    return prepare_lock(resolve_experiment(results.cpu.generate(case, root)))


def _moved(root, arm='runc'):
    with patch('tests.unit.test_stress_inputs.prepared', _prepared):
        return native_bundle(root, arm=arm)


class MovedCpuTests(unittest.TestCase):
    """Exercise all runtimes with complete moved evidence and rehashed substitutions."""

    def test_native_summary_matches_generated_case_after_original_sources_disappear(self):
        for arm in ('runc', 'kata-qemu', 'kata-fc'):
            with self.subTest(runtime=arm), TemporaryDirectory() as tmp:
                path = _moved(Path(tmp), arm)
                row = results.read_case(path, CATALOG['cases'])
                self.assertEqual(row['run_id'], RUN_ID)
                self.assertEqual(row['runtime'], arm)
                self.assertEqual((row['workers'], row['pods']), (2, 8))
                digest = sha((path/'result.json').read_bytes())
                self.assertEqual(row['canonical_result_sha256'], digest)
                series = decode_json((path/'benchmark/cpu-samples.json').read_bytes())
                baseline, sample, terminal = series['samples']
                self.assertEqual(row['samples'], 3)
                self.assertEqual(row['running_api_validation_ns'],
                                 sample['owner_after_ns']-sample['owner_before_ns'])
                counters = sample['worker_cpu'].values()
                expected = sum(c['owner_after_ns']-c['owner_before_ns'] for c in counters)
                self.assertEqual(row['running_counter_reads_ns'], expected)
                self.assertEqual(row['terminal_missing_pods'], len(terminal['missing_pods']))
                self.assertEqual(row['missing_pod_entries'], 8)
                self.assertEqual(row['worker_scrapes']['repeats'], 4)
                self.assertEqual(len(row['worker_bounds']), len(baseline['worker_cpu']))

    def test_mixed_or_incompatible_guest_builds_can_be_stable_during_both_jobs(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp))
            result = result_bundle.load_result_bundle(path)
            commands = (path/'benchmark/commands.jsonl').read_bytes().splitlines()
            roles = [r['receipt']+'.stdout' for r in map(decode_json, commands)
                     if r['argv'][3:5] == ['get', 'nodes']]
            sources = {role: (path/'benchmark'/role).read_bytes() for role in roles}
            for key, value, mixed in [('kubeletVersion', 'v1.27.0+other', True),
                                      ('kubeProxyVersion', 'v1.27.01', False),
                                      ('kubeProxyVersion', 'v1.27.0-', False),
                                      ('kubeletVersion', 'v1.27.0+build invalid', False),
                                      ('kubeletVersion', 'v1.27.0-16+', False),
                                      ('architecture', 'arm64', False),
                                      ('osImage', 'Ubuntu 20.04.6 LTS', False),
                                      ('osImage', 'Ubuntu 24.04.1 LTS', False),
                                      ('osImage', 'Ubuntu 22.040 LTS', False),
                                      ('containerRuntimeVersion', 'containerd://', False),
                                      ('containerRuntimeVersion', 'containerd://2.3.6', False),
                                      ('containerRuntimeVersion', 'cri-o://1.27.0', False)]:
                with self.subTest(field=key, value=value):
                    for role, raw in sources.items():
                        doc = decode_json(raw)
                        nodes = doc['items'][1:2] if mixed else doc['items']
                        for node in nodes:
                            node['status']['nodeInfo'][key] = value
                        replace_artifact(path, result, role, canonical_json(doc))
                    (path/'result.json').write_bytes(canonical_json(result)+b'\n')
                    self.assertEqual(replay(path)['status'], 'discrete_samples_verified')
                    with self.assertRaisesRegex(ValueError, 'guest versions'):
                        results.read_case(path, CATALOG['cases'])

    def test_generic_summary_cannot_supply_a_series(self):
        with (TemporaryDirectory() as tmp,
              patch('tests.unit.test_stress_inputs.prepared', _prepared)):
            path = moved_inputs(Path(tmp))
            with self.assertRaisesRegex(ValueError, 'stress command'):
                results.read_case(path, CATALOG['cases'])

    def test_accepted_result_with_failed_command_cannot_supply_a_series(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp))
            result = result_bundle.load_result_bundle(path)
            commands = (path/'benchmark/commands.jsonl').read_bytes().splitlines(keepends=True)
            commands[0] = canonical_json(dict(decode_json(commands[0]), returncode=1))+b'\n'
            replace_artifact(path, result, 'commands.jsonl', b''.join(commands))
            (path/'result.json').write_bytes(canonical_json(result)+b'\n')
            self.assertTrue(result_bundle.load_result_bundle(path)['acceptance']['passed'])
            with self.assertRaises(ValueError):
                results.read_case(path, CATALOG['cases'])


    def test_rehashed_source_substitutions_pass_native_replay_but_change_the_study(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp))
            result = result_bundle.load_result_bundle(path)
            lock = decode_json((path/'experiment_lock.json').read_bytes())
            source, environment, _ = lock['payload']['sources']
            weak = 'r07-cpu-weak-runc-w2'
            renamed = str(Path(source['path']).with_name(weak+'.yaml'))
            weak_pin = sha(results.cpu.render(results.cpu.experiment(weak, CATALOG['cases'])))
            for index, fields in [
                (0, {'sha256': 'b'*64}), (0, {'path': renamed, 'sha256': weak_pin}),
                (1, {'path': environment['path']+'.other'}),
                (2, {'path': '/elsewhere/kata-study-runc-local.yaml'}),
            ]:
                with self.subTest(index=index, fields=fields):
                    changed = deepcopy(lock)
                    changed['payload']['sources'][index].update(fields)
                    changed['payload_sha256'] = sha(canonical_json(changed['payload']))
                    data = canonical_json(changed)+b'\n'
                    replace_artifact(path, result, 'experiment.lock', data)
                    result['lock_sha256'] = 'sha256:'+sha(data)
                    (path/'result.json').write_bytes(canonical_json(result)+b'\n')
                    self.assertEqual(replay(path)['status'], 'discrete_samples_verified')
                    with self.assertRaisesRegex(ValueError, 'R07 CPU'):
                        results.read_case(path, CATALOG['cases'])


def _rows():
    """Give each arm, scale and size a unique duration to detect incorrect joins."""
    rows = []
    for case in CATALOG['cases']:
        if case['pass'] != 'cpu' or case['scale'] == 'weak' and case['workers'] == 1:
            continue
        rows.append({
            'run_id': str(len(rows)+1), 'case': case['id'], 'runtime': case['runtime'],
            'workers': case['workers'], 'pods': case['pods_per_worker']*case['workers'],
            'common_software_sha256': 'shared', 'guest_versions': {'kernelVersion': 'same'},
            'kata_inputs_sha256': None if case['runtime'] == 'runc' else 'kata',
            'observed_ns': 60_000_000_001+len(rows)*1_000_000_000,
            'poll_width_ns': 1_000_000_000,
        })
    return rows


class CpuFiguresTests(unittest.TestCase):
    """Match the exact figure labels and refuse ambiguous sets and denominators."""

    @staticmethod
    def analyze(rows, catalog=CATALOG):
        with (patch.object(results, 'read_case', side_effect=lambda row, _: row),
              patch.object(results, 'decode_json', return_value=catalog)):
            return results.analyze(rows)

    def test_all_figures_are_order_independent_and_share_only_one_worker_inputs(self):
        rows = _rows()
        data = self.analyze(rows)
        self.assertEqual(canonical_json(data), canonical_json(self.analyze(reversed(rows))))
        self.assertFalse(data['scientific_qualified'] or data['continuous_coverage'])
        self.assertEqual(data['catalog_sha256'], sha((PROJECT/'cases.json').read_bytes()))
        self.assertEqual(len(data['runs']), 15)
        labels = {}
        for figure in ('figure_5_8', 'figure_5_9'):
            points = data['figures'][figure]
            self.assertEqual([p['case'] for p in points], CATALOG['outputs'][figure])
            labels.update({p['case']: data['runs'][p['run_id']] for p in points})
        for case, row in labels.items():
            expected = case.replace('weak', 'strong') if case.endswith('-w1') else case
            self.assertEqual(row['case'], expected)

        ratios = data['figures']['figure_7_2']
        self.assertEqual(len(ratios), 6)
        for value in ratios:
            workers = value['workers']
            baseline = labels[f'r07-cpu-weak-runc-w{workers}']
            sample = labels[value['case']]
            self.assertEqual(value['baseline_run_id'], baseline['run_id'])
            self.assertEqual(value['run_id'], sample['run_id'])
            self.assertEqual(value['numerator_ns'], sample['observed_ns'])
            self.assertEqual(value['denominator_ns'], baseline['observed_ns'])
            self.assertEqual(value['percent_of_baseline'],
                             100*sample['observed_ns']/baseline['observed_ns'])


    def test_incomplete_duplicate_and_incompatible_selections_fail(self):
        rows = _rows()
        alias = dict(rows[0], case='r07-cpu-weak-runc-w1', run_id='another')
        self.assertIn('another', self.analyze([alias, *rows[1:]])['runs'])
        for selected in [
            rows[:-1], [*rows, alias], [*rows[:-1], alias],
            [*rows[:-1], dict(rows[-1], run_id=rows[0]['run_id'])],
            [*rows[:-1], dict(rows[-1], common_software_sha256='different')],
            [dict(rows[0], guest_versions={'kernelVersion': 'other'}), *rows[1:]],
            [*rows[:-1], dict(rows[-1], kata_inputs_sha256='different')],
        ]:
            with self.subTest(last=selected[-1], n=len(selected)), self.assertRaises(ValueError):
                self.analyze(selected)

    def test_catalog_drift_cannot_change_pairs_or_ratios_silently(self):
        catalog = deepcopy(CATALOG)
        catalog['outputs']['figure_5_8'].pop()
        with self.assertRaises(ValueError):
            self.analyze(_rows(), catalog)
        catalog = deepcopy(CATALOG)
        catalog['historical_equivalence_candidates'].pop()
        with self.assertRaises(ValueError):
            self.analyze(_rows(), catalog)
        catalog = deepcopy(CATALOG)
        catalog['derived_cpu_overhead']['pairs'][1]['baseline_case'] = 'r07-cpu-strong-runc-w2'
        with self.assertRaises(ValueError):
            self.analyze(_rows(), catalog)
        for count in (True, 1.0):
            catalog = deepcopy(CATALOG)
            catalog['derived_cpu_overhead']['pairs'][0]['workers'] = count
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.analyze(_rows(), catalog)
