"""Check the R07 startup cohort, native admission and scaling figures."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.benchmarks.kube_startup.replay import replay
from tests.unit.test_kube_startup_runtime import CASE, QEMU_DEVMAPPER, StartupWire
from tests.unit.test_kube_startup_scaling import ScaledWire
from tests.unit.test_mem_usage_runtime import PROJECT
from tests.unit.test_stress_inputs import replace_artifact


SPEC = importlib.util.spec_from_file_location('r07_startup', PROJECT/'startup_results.py')
study = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(study)
CATALOG = decode_json((PROJECT/'cases.json').read_bytes())


def _moved(root, workers=1, **options):
    wire = StartupWire(root, **options) if workers == 1 else ScaledWire(root, workers, **options)
    path = wire.root/'invocation.json'
    invocation = decode_json(path.read_bytes())
    invocation['owners'][0]['machine_id'] = 'a'*32
    path.write_bytes(canonical_json(invocation)+b'\n')
    result = wire.publish()
    return wire.root.rename(root/'moved'), result


class StartupSourceTests(unittest.TestCase):
    """Match exact source bytes for tracked inputs and for generated ones."""

    def test_summary_is_based_on_verified_native_replies(self):
        for case, workers, options in [
            (CASE, 1, {}), ('r07-start-weak-kata-fc-devmapper-w1', 1,
                            {'arm': 'kata-fc', 'small': True}),
            (QEMU_DEVMAPPER.replace('w1', 'w2'), 2, {'qemu_devmapper': True}),
            (CASE.replace('w1', 'w4'), 4, {}),
        ]:
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, result = _moved(root, workers, **options)
                source = (PROJECT if case == CASE else root)/(case+'.yaml')
                digest = sha(source.read_bytes())
                if case != CASE:
                    source.unlink()
                row = study.read_case(path, CATALOG['cases'])
                self.assertEqual(row['case'], case)
                self.assertEqual(row['experiment_sha256'], digest)
                self.assertEqual(row['canonical_result_sha256'], sha(canonical_json(result)+b'\n'))
                self.assertEqual(row['workers'], workers)
                self.assertEqual(len(row['boot_ids']), workers+1)
                self.assertEqual(row['runc_tasks_per_read'], 20 if 'runc' in case else None)
                count = 25 if 'weak' in case else 100
                self.assertEqual(row['running_per_poll'], [count-1, count])
                measurement = decode_json((path/'benchmark/startup.json').read_bytes())
                for field in ('observed_ns', 'poll_width_ns', 'job_uid'):
                    self.assertEqual(row[field], measurement[field])

    def test_rehashed_source_profile_and_alias_changes_cannot_supply_a_series(self):
        for workers in (1, 4):
            with TemporaryDirectory() as tmp:
                path, result = _moved(Path(tmp), workers)
                if workers == 1:
                    cases = deepcopy(CATALOG['cases'])
                    row, = (r for r in cases if r['id'] == CASE)
                    row['workers'] = True
                    with self.assertRaisesRegex(ValueError, 'Startup case'):
                        study.read_case(path, cases)
                lock = decode_json((path/'experiment_lock.json').read_bytes())
                changes = [{0: {'sha256': 'c'*64}},
                           {2: {'path': '/tmp/kata-study-runc-local.yaml'}}]
                if workers == 4:
                    alias = 'r07-start-weak-runc-w4'
                    document = study.startup.experiment(alias, CATALOG['cases'])
                    changes.append({0: {'sha256': sha(study.startup.render(document)),
                                        'path': '/tmp/'+alias+'.yaml'}})
                for edits in changes:
                    with self.subTest(workers=workers, edits=edits):
                        changed = deepcopy(lock)
                        for index, fields in edits.items():
                            changed['payload']['sources'][index].update(fields)
                        changed['payload_sha256'] = sha(canonical_json(changed['payload']))
                        raw = canonical_json(changed)+b'\n'
                        replace_artifact(path, result, 'experiment.lock', raw)
                        result['lock_sha256'] = 'sha256:'+sha(raw)
                        (path/'result.json').write_bytes(canonical_json(result)+b'\n')
                        self.assertEqual(replay(path)['status'], 'startup_observation_verified')
                        with self.assertRaisesRegex(ValueError, 'R07 startup'):
                            study.read_case(path, CATALOG['cases'])


def _rows():
    rows = []
    for case in CATALOG['cases']:
        if case['pass'] != 'start' or (case['scale'] == 'weak' and case['workers'] == 4):
            continue
        key = str(len(rows))
        runtime, workers = case['runtime'], case['workers']
        elapsed = (len(rows)+1)*1_000_000_000 + 12_345_679
        row = {
            'case': case['id'], 'workers': workers, 'runtime': runtime, 'run_id': key,
            'runtime_filesystem': case['runtime_filesystem'], 'observed_ns': elapsed,
            'poll_width_ns': elapsed if not rows else 987654321,
            'host_sha256': 'host', 'workspace_sha256': key,
            'common_software_sha256': 'same', 'guest_versions': {'kernelVersion': 'same'},
            'kata_inputs_sha256': None if runtime == 'runc' else 'kata',
        }
        for field in ('guest_uuids', 'boot_ids', 'node_uids'):
            row[field] = [f'{field}-{key}-{i}' for i in range(workers+1)]
        rows.append(row)
    return rows


class StartupFigureTests(unittest.TestCase):
    """Check all plotted values and the exact population before sharing a four-worker run."""

    @staticmethod
    def analyze(rows, catalog=CATALOG):
        with (patch.object(study, 'read_case', side_effect=lambda row, _: row),
              patch.object(study, 'decode_json', return_value=catalog)):
            return study.analyze(rows)

    def test_both_four_worker_labels_can_supply_the_observation(self):
        for scale in ('strong', 'weak'):
            rows = _rows()
            for row in rows:
                if row['workers'] == 4:
                    row['case'] = row['case'].replace('strong', scale)
            data = self.analyze(rows)
            self.assertEqual(data, self.analyze(reversed(rows)))
            self.assertFalse(data['physical_placement_verified'] or data['scientific_qualified']
                             or data['teardown_independently_verified'])
            self.assertEqual(data['qemu_devmapper_controls'],
                             {row['case']: row['run_id'] for row in rows[-2:]})
            selected = {}
            for number in ('5.1', '5.6'):
                key = 'figure_'+number.replace('.', '_')
                points = data['figures'][key]
                self.assertEqual([p['case'] for p in points], CATALOG['outputs'][key])
                for point, (run, value, start) in zip(points, study.results.points(data, number),
                                                      strict=True):
                    self.assertNotIn(run, rows[-2:])
                    label = point['case']
                    actual = label.replace('weak', scale).replace('strong', scale)
                    self.assertEqual(run['case'], actual if label.endswith('w4') else label)
                    self.assertEqual(value, run['observed_ns']/1e9)
                    self.assertEqual(start, (run['observed_ns']-run['poll_width_ns'])/1e9)
                    selected[label] = run
            self.assertEqual(next(study.results.points(data, '5.1'))[2], 0)
            ratios = data['figures']['figure_7_1']
            expected = [s for s in CATALOG['outputs']['figure_5_1'] if 'runc' not in s]
            self.assertCountEqual([p['case'] for p in ratios], expected)
            for point in ratios:
                row = selected[point['case']]
                reference = f"r07-start-strong-runc-w{row['workers']}"
                baseline = selected[reference]
                self.assertEqual(point['run_id'], row['run_id'])
                self.assertEqual(point['workers'], row['workers'])
                self.assertEqual(point['baseline_case'], reference)
                num, den = row['observed_ns'], baseline['observed_ns']
                self.assertEqual((point['numerator_ns'], point['denominator_ns']), (num, den))
                self.assertEqual(point['percent_of_baseline'], 100*num/den)
                self.assertEqual(point['baseline_run_id'], baseline['run_id'])

    def test_incomplete_duplicate_and_incompatible_selections_fail(self):
        rows = _rows()
        for bad in (rows[:-1], rows+rows[:1]):
            with self.assertRaises(ValueError):
                self.analyze(bad)
        for key, value in [('run_id', '0'), ('workspace_sha256', '0'), ('host_sha256', 'other'),
                           ('case', 'r07-start-weak-runc-w4'), ('case', QEMU_DEVMAPPER),
                           ('common_software_sha256', 'other'), ('kata_inputs_sha256', 'other'),
                           ('guest_versions', {})]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.analyze([*rows[:-1], dict(rows[-1], **{key: value})])
        for key in ('boot_ids', 'node_uids', 'guest_uuids'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'Reused'):
                changed = _rows()
                changed[2][key][-1] = changed[0][key][0]
                self.analyze(changed)

    def test_figure_labels_pins_and_unsubmitted_protocol_must_agree(self):
        for name in ('figure_5_1', 'figure_5_6', 'figure_7_1'):
            catalog = deepcopy(CATALOG)
            catalog['outputs'][name].reverse()
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.analyze(_rows(), catalog)
        catalog = deepcopy(CATALOG)
        catalog['historical_equivalence_candidates'].pop(0)
        with self.assertRaises(ValueError):
            self.analyze(_rows(), catalog)
        for key, value in [('path', '../other.cfg'), ('sha256', '7'*64), ('blob', 'a'*40),
                           ('sleep_time', 180), ('cloud_vms', 5.0)]:
            catalog = deepcopy(CATALOG)
            case, = (c for c in catalog['cases'] if c['id'] == 'r07-start-weak-runc-w4')
            case['archived_configuration'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.analyze(_rows(), catalog)

    def test_other_alias_may_only_change_the_id(self):
        select = study.startup.select

        def changed(case, cases):
            row, document = select(case, cases)
            if case == 'r07-start-weak-runc-w4':
                document['benchmark']['config']['sleep_time'] = 120
            return row, document

        with (patch.object(study.startup, 'select', side_effect=changed),
              self.assertRaisesRegex(ValueError, 'four-worker inputs')):
            self.analyze(_rows())

    def test_complete_reversed_render_matches_every_byte(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = {root/r['run_id']: r for r in _rows()}
            for path in rows:
                path.mkdir()
            with patch.object(study, 'read_case', side_effect=lambda path, _: rows[path]):
                study.render(rows, root/'one')
                study.render(reversed(rows), root/'two')
            files = {f.name: f.read_bytes() for f in (root/'one').iterdir()}
            self.assertEqual(set(files), {'analysis.json', 'figure-5.1.pdf', 'figure-5.6.pdf',
                                          'figure-7.1.pdf'})
            self.assertEqual(files, {f.name: f.read_bytes() for f in (root/'two').iterdir()})
            self.assertEqual(decode_json(files['analysis.json']), self.analyze(rows.values()))
