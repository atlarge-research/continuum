"""Exercise the development memory reader on moved native R12 inputs."""

# pylint: disable=missing-function-docstring,protected-access
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.wasm_memory import dense_memory_replay, replay
from tests.unit import test_wasm_memory_replay as native
from tests.unit.project_cases.test_wasm_startup_results import _moved


PROJECT = Path(__file__).resolve().parents[3]/'projects/wasm-memory'
SPEC = importlib.util.spec_from_file_location('r12_memory', PROJECT/'memory_results.py')
study = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(study)
PLOT = importlib.util.spec_from_file_location('r12_plots', PROJECT/'memory_figures.py')
figures = importlib.util.module_from_spec(PLOT)
PLOT.loader.exec_module(figures)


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
                self.assertEqual(loaded['requested_duration_seconds'], 150)
                self.assertEqual(loaded['max_attempts'], 12)
                self.assertEqual([r['attempt'] for r in loaded['joint']], [2, 3])
                self.assertEqual([r['attempt'] for r in loaded['samples']], [2, 3])
                for row in loaded['joint']:
                    self.assertEqual(row['free_bytes']['free'], 500)
                    self.assertEqual(row['node']['memory_quantity'], '200Ki')
                    self.assertEqual(set(row['pods']), set(result['pod_uids']))
                    self.assertEqual(set(row['raw_commands']), {'node', 'pods', 'free', 'meminfo'})

    def test_private_reader_rejects_stock_even_with_joint_points(self):
        for size in (10, 100):
            with self.subTest(pods=size), TemporaryDirectory() as tmp:
                path = _path(Path(tmp)) if size == 10 else self._fixture('runc-python')
                inputs, nodes, phases = dense_memory_replay.stock_inputs(path)
                self.assertEqual(inputs.count, size)
                self.assertEqual(len(nodes), 2)
                self.assertTrue(all(report['joint_attempts'] for _, report in phases.values()))
                with self.assertRaisesRegex(ValueError, 'private producer held'):
                    study.read_producer_case(path, pods=size)

    def test_private_reader_keeps_the_complete_verified_report(self):
        experiment = PROJECT/'r12-runc-python-memory-pods100.yaml'
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp), 'sorted', public=experiment, owner=native,
                          build=lambda _: self._fixture('runc-python'))
            inputs, nodes, _ = dense_memory_replay.stock_inputs(path)
            # Only the project binding and propagation of exclusions are under test here.
            report = {'status': 'discrete_windows_matched', 'holds': [],
                      'operands': [{'storage_ordinals': [3, 5]}],
                      'phases': {'loaded': {'attempts': [{'attempt': i} for i in (1, 2, 3)],
                                             'joint_attempts': [2, 3]}}}
            with patch.object(study.dense_producer_replay, 'producer_inputs',
                              return_value=(inputs, nodes, report)) as replayed:
                case = study.read_producer_case(path, pods=100)
                replayed.assert_called_once_with(path, include_operands=True)
                with self.assertRaisesRegex(ValueError, 'density differs'):
                    study.read_producer_case(path, pods=400)
            self.assertEqual(case['producer_replay'], report)
            self.assertEqual(case['case'], 'r12-runc-python-pods100')
            self.assertEqual(len(case['checkpoint_versions']), 101)
            self.assertFalse(case['scientific_qualified'] or case['continuous_coverage']
                             or case['producer_clock_qualified'])
            self.assertNotIn('phases', case)

    def test_ten_uses_the_private_membership_reader(self):
        with TemporaryDirectory() as tmp:
            path = _path(Path(tmp))
            inputs, nodes, _ = dense_memory_replay.stock_inputs(path)
            report = {'membership': {'loaded_running': 10}, 'holds': []}
            with patch.object(study.producer_replay, 'producer_inputs',
                              return_value=(inputs, nodes, report)) as replayed:
                case = study.read_producer_case(path, pods=10)
                replayed.assert_called_once_with(path, include_operands=True)
            self.assertEqual(case['producer_replay'], report)
            self.assertIsNone(case['checkpoint_versions'])
            with self.assertRaisesRegex(ValueError, 'Invalid R12 producer density'):
                study.read_producer_case(path, pods=10.0)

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


_MIB = 1024**2


def _reading(second, amount):
    return {'timestamp': f'2026-11-26T00:00:{second:02d}Z', 'window': '5s',
            'memory_quantity': amount}


def _operands():
    idle = [{'attempt': i, 'free_bytes': {'free': value*_MIB}, 'node': _reading(i, '6Mi')}
            for i, value in [(1, 21), (3, 19)]]
    loaded = []
    for i, (free, node_time, node, first, second) in enumerate((
            (22, 3, '0', 0, (1, 1)), (24, 3, '0', 3, (1, 1)), (26, 5, '8Mi', 6, (2, 7))), 1):
        loaded.append({'attempt': i+1, 'free_bytes': {'free': free*_MIB},
                       'node': _reading(node_time, node),
                       'pods': {'a': _reading(i, f'{first*1024}Ki'),
                                'b': _reading(second[0], f'{second[1]}Mi')}})
    return {'pods': 2, 'pod_uids': {'a': 'x', 'b': 'y'},
            'phases': {'baseline': {'joint': idle}, 'loaded': {'joint': loaded}}}


def _rows():
    rows = []
    for arm in study.results.analysis.ARMS:
        for count in (10, 100, 400):
            case = f'r12-{arm}-pods{count:03d}'
            if case == 'r12-shim-wasmer-pods400':
                continue
            row = _operands()
            row['phases']['baseline'].update(requested_duration_seconds=80, max_attempts=16)
            row['phases']['loaded'].update(requested_duration_seconds=110, max_attempts=16)
            row.update(case=case, arm=arm, pods=count, run_id=case+'-run',
                       workspace_sha256=case+'-path', host_sha256='local',
                       guest_versions={'kernelVersion': 'same'}, common_software_sha256='stock',
                       guest_uuids=[case+'-a', case+'-b'], boot_ids=[case+'-c', case+'-d'],
                       node_uids=[case+'-e', case+'-f'])
            for i in range(2, count):
                name = f'pod-{i}'
                row['pod_uids'][name] = name
                for sample in row['phases']['loaded']['joint']:
                    sample['pods'][name] = sample['pods']['a' if i % 2 == 0 else 'b']
            rows.append(row)
    return rows


class MemoryComparisonTests(unittest.TestCase):
    """Distinguish measurements, repeated queries and missing cells."""

    def test_signed_means_and_each_pod_receive_equal_weight(self):
        values = study.measurements(_operands())
        self.assertEqual(values['kubernetes'], -1)
        self.assertEqual(values['linux'], -2)
        self.assertEqual(values['pod_metrics'], 3.5)

    def test_private_metrics_count_distinct_producer_times_per_source(self):
        # The API rounds all these distinct producer times to the same second.
        def point(record):
            wire = '2026-11-26T00:00:00Z'
            offset = (study.timestamp(record['timestamp'])-study.timestamp(wire))//1000
            return {'api_timestamp': wire,
                    'producer_latest_timestamp_ns': study.timestamp(wire)+offset,
                    'memory_quantity': record['memory_quantity']}

        run = _operands()
        rows = []
        for phase, data in run.pop('phases').items():
            for sample in data['joint']:
                rows.append({'kind': 'linux-worker', 'phase': phase,
                             'free_bytes': sample['free_bytes']})
                rows.append({'kind': 'kubernetes-worker', 'phase': phase, **point(sample['node'])})
                for name, pod in sample.get('pods', {}).items():
                    rows.append({'kind': 'kubernetes-pod-container', 'phase': phase,
                                 'pod_uid': run['pod_uids'][name], **point(pod)})
        run['producer_replay'] = {'operands': rows}
        self.assertEqual(study.measurements(run), study.measurements(_operands()))
        del rows[-1]['producer_latest_timestamp_ns']
        with self.assertRaises(KeyError):
            study.measurements(run)

    def test_duplicate_timestamps_do_not_discard_a_linux_acquisition(self):
        run = _operands()
        loaded = run['phases']['loaded']['joint']
        loaded[1]['free_bytes']['free'] = 12*_MIB
        values = study.measurements(run)
        self.assertEqual(values['linux'], 0)
        self.assertEqual(values['kubernetes'], -1)
        loaded[2]['node']['memory_quantity'] = '12Mi'
        self.assertEqual(study.measurements(run)['kubernetes'], 0)

    def test_replayed_memory_quantities_preserve_fractional_and_zero_units(self):
        for text, expected in [('1.5Mi', 1572864), ('2K', 2000), ('1.25M', 1250000),
                               ('0.5', 0.5), ('0.0Mi', 0), ('0Ki', 0)]:
            with self.subTest(quantity=text):
                self.assertEqual(study._metrics([_reading(1, text)]), expected)
        for text in ['1KiB', '0unknown', '0'*129, str(2**63)]:
            with self.subTest(quantity=text), self.assertRaises(ValueError):
                study._metrics([_reading(1, text)])

    def test_equal_density_weights_and_missing_cell_in_catalog_order(self):
        rows = _rows()
        with patch.object(study, 'read_case', side_effect=lambda r: r):
            report = study.analyze(rows)
            self.assertEqual(canonical_json(report), canonical_json(study.analyze(reversed(rows))))
        self.assertEqual(len(report['runs']), 26)
        self.assertEqual(len(report['cases']), 27)
        self.assertFalse(report['scientific_qualified'] or report['continuous_coverage'])
        self.assertEqual(report['unit'], 'MiB per container')
        missing = [cell for cell in report['cases'] if cell['run_id'] is None]
        self.assertEqual(missing, [{'case': 'r12-shim-wasmer-pods400', 'run_id': None}])
        self.assertIsNone(report['density_means']['shim-wasmer'])
        for arm, pair in report['density_means'].items():
            if arm != 'shim-wasmer':
                self.assertEqual(pair, {'kubernetes': -0.075, 'linux': -0.15})
        for row in rows:
            expected = {'kubernetes': -2/row['pods'], 'linux': -4/row['pods'], 'pod_metrics': 3.5}
            self.assertEqual(report['runs'][row['run_id']]['measurements'], expected)

    def test_acquisition_contract_must_match_within_each_density(self):
        rows = _rows()
        ten = [row['phases']['loaded'] for row in rows if row['pods'] == 10]
        with patch.object(study, 'read_case', side_effect=lambda r: r):
            ten[0].update(requested_duration_seconds=150, max_attempts=12)
            with self.assertRaisesRegex(ValueError, 'acquisition'):
                study.analyze(rows)
            for phase in ten[1:]:
                phase.update(requested_duration_seconds=150, max_attempts=12)
            self.assertEqual(len(study.analyze(rows)['runs']), 26)


    def test_incomplete_or_incompatible_matrix_cannot_supply_a_comparison(self):
        rows = _rows()
        with patch.object(study, 'read_case', side_effect=lambda r: r):
            for invalid in [rows[:-1], [rows[1], *rows[1:]], rows+[rows[0]],
                            [{**rows[0], 'case': 'r12-shim-wasmer-pods400'}, *rows[1:]],
                            [{**rows[0], 'host_sha256': 'another'}, *rows[1:]],
                            [{**rows[0], 'boot_ids': rows[1]['boot_ids']}, *rows[1:]]]:
                with self.assertRaises(ValueError):
                    study.analyze(invalid)


class MemoryFigureTests(unittest.TestCase):
    """Match the paper's panel assignments and keep absent data out of the plot."""

    def test_exact_arm_and_measure_assignments(self):
        rows = _rows()
        with patch.object(study, 'read_case', side_effect=lambda r: r):
            report = study.analyze(rows)
        arms = study.results.analysis.ARMS
        for i, arm in enumerate(arms):
            for run in report['runs'].values():
                if run['arm'] == arm:
                    run['measurements'] = {'linux': i+10, 'kubernetes': i}
        for number, indices, offset in [('3', (0, 1, 2, 3), 0), ('4', (0, 1, 2, 3), 10),
                                        ('5', (0, 4, 5, 6), 10), ('6', (0, 7, 8), 0),
                                        ('7', (0, 7, 8), 10)]:
            panel = figures.series(report, number)
            self.assertEqual(list(panel), ['10 Pods', '100 Pods', '400 Pods'])
            for label, series in panel.items():
                expected = [None if label == '400 Pods' and i == 5 else i+offset for i in indices]
                self.assertEqual(series, expected)
        means = figures.series(report, '10')
        self.assertEqual(means['Kubernetes'], [-0.075]*5+[None]+[-0.075]*3)
        self.assertEqual(means['Linux'], [-0.15]*5+[None]+[-0.15]*3)
        for number, count in [('5', 1), ('10', 2)]:
            axis, = figures._figure(report, number).axes
            self.assertEqual(sum(t.get_text() == 'Missing' for t in axis.texts), count)

    def test_all_panels_share_the_same_selection_and_preserve_existing_results(self):
        with TemporaryDirectory() as tmp:
            paths = {Path(tmp)/r['case']: r for r in _rows()}
            for path in paths:
                path.mkdir()
            first, second = Path(tmp)/'first', Path(tmp)/'second'
            with patch.object(figures.memory, 'read_case', side_effect=paths.__getitem__):
                figures.render(paths, first)
                figures.render(reversed(paths), second)
                with self.assertRaises(FileExistsError):
                    figures.render(paths, first)
                with self.assertRaises(ValueError):
                    figures.render(paths, next(iter(paths))/'output')
            files = {f.name: f.read_bytes() for f in first.iterdir()}
            pdfs = {f'figure-{i}.pdf' for i in (3, 4, 5, 6, 7, 10)}
            self.assertEqual(files.keys(), pdfs | {'analysis.json'})
            self.assertEqual(files, {f.name: f.read_bytes() for f in second.iterdir()})
            self.assertTrue(all(files[name].startswith(b'%PDF-') for name in pdfs))
            self.assertEqual(set(decode_json(files['analysis.json'])['runs']),
                             {r['run_id'] for r in paths.values()})
            failed = Path(tmp)/'failed'
            with patch.object(figures.memory, 'read_case', side_effect=ValueError('held')):
                with self.assertRaisesRegex(ValueError, 'held'):
                    figures.render(paths, failed)
            self.assertFalse(failed.exists())
