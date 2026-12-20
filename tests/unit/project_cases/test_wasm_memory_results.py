"""Exercise the development memory reader on moved native R12 inputs."""

# pylint: disable=missing-function-docstring,protected-access
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.wasm_memory import dense_memory_replay, replay
from tests.unit import test_wasm_memory_replay as native
from tests.unit.project_cases.test_wasm_startup_results import _moved


PROJECT = Path(__file__).resolve().parents[3]/'projects/wasm-memory'
SPEC = importlib.util.spec_from_file_location('r12_memory', PROJECT/'memory_results.py')
study = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(study)


def _path(root, mode='local'):
    experiment = PROJECT/'r12-runc-python-memory-pods010.yaml'
    return _moved(root, mode, public=experiment, owner=native, build=native._bundle)


class MemoryResultTests(native.DenseReplayCase):
    """Match the project selection and retain exactly the paired attempts."""

    def test_exact_input_and_joint_observations(self):
        for mode in ('local', 'public', 'archive', 'sorted'):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                result = study.read_case(_path(Path(tmp), mode))
                self.assertEqual(result['case'], 'r12-runc-python-pods010')
                self.assertIsNone(result['checkpoint_versions'])
                self.assertFalse(result['scientific_qualified'] or result['continuous_coverage']
                                 or result['producer_clock_qualified'])
                loaded = result['phases']['loaded']
                self.assertEqual([r['attempt'] for r in loaded['joint']], [2, 3])
                self.assertEqual([r['attempt'] for r in loaded['samples']], [2, 3])
                for row in loaded['joint']:
                    self.assertEqual(row['free_bytes']['free'], 500)
                    self.assertEqual(row['node']['memory_quantity'], '200Ki')
                    self.assertEqual(set(row['pods']), set(result['pod_uids']))
                    self.assertEqual(set(row['raw_commands']), {'node', 'pods', 'free', 'meminfo'})

    def test_retained_attempt_outside_the_joint_window_does_not_contribute(self):
        with TemporaryDirectory() as tmp:
            _, _, phases = dense_memory_replay.stock_inputs(_path(Path(tmp)))
            data, report = phases['loaded']
            first = data['observations'][0]
            stamp = '2026-11-26T00:04:00Z'
            outside = {**first, 'attempt': 1,
                       'node_metrics': {**first['node_metrics'], 'timestamp': stamp}}
            data['observations'].insert(0, outside)
            report['samples'].insert(0, {'attempt': 1, 'linux_enclosed': True,
                                         'metrics_outside_provisional_range': ['node/worker']})
            loaded = study._phase(data, report)
            self.assertEqual([row['attempt'] for row in loaded['samples']], [1, 2, 3])
            self.assertEqual([row['attempt'] for row in loaded['joint']], [2, 3])

    def test_native_success_cannot_replace_the_project_experiment(self):
        with TemporaryDirectory() as tmp:
            path = _path(Path(tmp), 'different')
            self.assertEqual(replay.memory(path)['holds'], [])
            with self.assertRaisesRegex(ValueError, 'experiment bytes'):
                study.read_case(path)

    def test_matching_raw_and_saved_values_still_need_the_expected_free_layout(self):
        with TemporaryDirectory() as tmp:
            path = _path(Path(tmp))
            phase = decode_json((path/'benchmark/baseline.json').read_bytes())
            row = phase['observations'][0]
            row['free_raw'] = row['free_raw'].replace('used free', 'free used')
            name = row['raw_commands']['free']['receipt']+'.stdout'
            changes = {'baseline.json': canonical_json(phase), name: row['free_raw'].encode()}
            with native._repin(path, changes):
                self.assertEqual(replay.memory(path)['holds'], [])
                with self.assertRaisesRegex(ValueError, 'free field layout'):
                    study.read_case(path)

    def test_dense_comparison_requires_unchanged_individual_object_versions(self):
        experiment = PROJECT/'r12-runc-python-memory-pods100.yaml'
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp), 'sorted', public=experiment, owner=native,
                          build=lambda _: self._fixture('runc-python'))
            result = study.read_case(path)
            self.assertEqual(len(result['checkpoint_versions']), 101)
            folder = path/'benchmark'
            checkpoints = decode_json((folder/'dense-memory-checkpoints.json').read_bytes())
            last = checkpoints['after_loaded']
            for field in ('job_receipt', 'pods_receipt'):
                for version in ('changed', None):
                    name = last[field]+'.stdout'
                    doc = decode_json((folder/name).read_bytes())
                    obj = doc if field == 'job_receipt' else doc['items'][0]
                    obj['metadata']['resourceVersion'] = version
                    with self.subTest(field=field, version=version), native._repin(
                            path, {name: canonical_json(doc)}):
                        self.assertEqual(dense_memory_replay.replay(path)['holds'], [])
                        with self.assertRaisesRegex(ValueError, 'object version'):
                            study.read_case(path)
