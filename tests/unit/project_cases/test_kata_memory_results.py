"""Reproduce the two R07 memory tables from a complete, matched set of moved bundles."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
import csv
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.benchmarks.mem_usage.replay import replay
from tests.unit.test_mem_usage_replay import DelayedWire
from tests.unit.test_mem_usage_runtime import CASES, PROJECT
from tests.unit.test_stress_inputs import replace_artifact


SPEC = importlib.util.spec_from_file_location('r07_memory', PROJECT/'memory_results.py')
memory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(memory)
CATALOG = decode_json((PROJECT/'cases.json').read_bytes())


def _moved(root, arm='runc'):
    wire = DelayedWire(root, arm=arm)
    path = wire.root/'invocation.json'
    invocation = decode_json(path.read_bytes())
    invocation['owners'][0]['machine_id'] = 'a'*32
    path.write_bytes(canonical_json(invocation)+b'\n')
    result = wire.publish()
    return wire.root.rename(root/'moved'), result


def _replace(path, result, role, document):
    data = canonical_json(document)+b'\n'
    replace_artifact(path, result, role, data)
    if role == 'experiment.lock':
        result['lock_sha256'] = 'sha256:'+sha(data)
    (path/'result.json').write_bytes(canonical_json(result)+b'\n')


class MemorySourceTests(unittest.TestCase):
    """Changes with valid file hashes can still invalidate a comparison."""

    def test_native_arms_keep_the_signed_values_and_background_observations(self):
        for arm, case in CASES.items():
            with self.subTest(runtime=arm), TemporaryDirectory() as tmp:
                path, result = _moved(Path(tmp), arm)
                row = memory.read_case(path)
                self.assertEqual(row['case'], case)
                self.assertEqual(row['runtime'], arm)
                self.assertEqual(row['run_id'], result['run_id'])
                self.assertEqual(row['lock_sha256'], result['lock_sha256'])
                self.assertEqual(row['canonical_result_sha256'], sha(canonical_json(result)+b'\n'))
                experiment = (PROJECT/(case+'.yaml')).read_bytes()
                self.assertEqual(row['experiment_sha256'], sha(experiment))
                self.assertEqual(row['mib_per_pod'], -1)
                self.assertEqual(row['ready_pods'], 100)
                self.assertEqual(row['native_commands'], replay(path)['native_commands'])
                self.assertEqual(row['guest_versions']['kernelVersion'], '5.15.0-198-generic')
                self.assertEqual(len(row['background']), 4)
                self.assertNotEqual(row['background']['before_baseline'],
                                    row['background']['after_loaded'])
                self.assertNotIn('a'*32, str(row))

    def test_study_checks_source_names_digests_and_effective_experiment(self):
        with TemporaryDirectory() as tmp:
            path, result = _moved(Path(tmp))
            lock = decode_json((path/'experiment_lock.json').read_bytes())
            _, environment, software = lock['payload']['sources']
            other = PROJECT/(CASES['kata-qemu']+'.yaml')
            renamed = Path(software['path']).with_name('kata-study-kata-qemu-local.yaml')
            for edits in [
                {0: {'sha256': 'c'*64}}, {0: {'path': '/tmp/unlisted.yaml'}},
                {0: {'path': str(other), 'sha256': sha(other.read_bytes())},
                 2: {'path': str(renamed)}},
                {1: {'path': environment['path']+'.other'}},
                {2: {'path': '/elsewhere/kata-study-runc-local.yaml'}},
            ]:
                with self.subTest(edits=edits):
                    changed = deepcopy(lock)
                    for index, fields in edits.items():
                        changed['payload']['sources'][index].update(fields)
                    changed['payload_sha256'] = sha(canonical_json(changed['payload']))
                    _replace(path, result, 'experiment.lock', changed)
                    self.assertEqual(replay(path)['status'], 'worker_memory_verified')
                    with self.assertRaisesRegex(ValueError, 'R07 memory'):
                        memory.read_case(path)

    def test_rehashed_missing_or_malformed_host_identity_rejected(self):
        with TemporaryDirectory() as tmp:
            path, result = _moved(Path(tmp))
            doc = decode_json((path/'invocation.json').read_bytes())
            for value in (None, '', '0'*32, 'not-a-machine'):
                with self.subTest(value=value):
                    owner = doc['owners'][0]
                    if value is None:
                        del owner['machine_id']
                    else:
                        owner['machine_id'] = value
                    _replace(path, result, 'infrastructure.invocation', doc)
                    self.assertEqual(replay(path)['status'], 'worker_memory_verified')
                    with self.assertRaisesRegex(ValueError, 'host'):
                        memory.read_case(path)

    def test_consistent_kernel_change_on_one_guest_still_breaks_matching(self):
        with TemporaryDirectory() as tmp:
            path, result = _moved(Path(tmp))
            rows = (path/'benchmark/commands.jsonl').read_bytes().splitlines()
            for row in map(decode_json, rows):
                if row['argv'][3:5] == ['get', 'nodes']:
                    role = row['receipt']+'.stdout'
                    doc = decode_json((path/'benchmark'/role).read_bytes())
                    doc['items'][0]['status']['nodeInfo']['kernelVersion'] = '6.8.0-1'
                    _replace(path, result, role, doc)
            self.assertEqual(replay(path)['status'], 'worker_memory_verified')
            with self.assertRaisesRegex(ValueError, 'guest versions'):
                memory.read_case(path)

    def test_successful_receipt_with_rehashed_invalid_measurement_produces_no_files(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, result = _moved(root)
            value = decode_json((path/'benchmark/memory.json').read_bytes())
            value['mib_per_pod'] = 1
            _replace(path, result, 'memory.json', value)
            self.assertTrue(result['acceptance']['passed'])
            with self.assertRaisesRegex(ValueError, 'Memory document'):
                memory.render([path]*3, root/'tables')
            self.assertFalse((root/'tables').exists())


def _rows():
    rows = []
    for index, (arm, case) in enumerate(CASES.items()):
        delta = (35, 101, -5)[index]
        rows.append({
            'run_id': str(index), 'case': case, 'runtime': arm, 'ready_pods': 100,
            'runtime_filesystem': 'devmapper' if arm == 'kata-fc' else 'overlayfs',
            'free_delta_sum_kib': delta, 'mib_per_pod': delta/(11*1024*100),
            'node_uids': [f'node{index}', f'worker{index}'],
            'guest_uuids': [f'vm{index}', f'guest{index}'],
            'boot_ids': [f'boot{index}', f'workerboot{index}'],
            'host_sha256': 'host', 'workspace_sha256': str(index),
            'common_software_sha256': 'same', 'guest_versions': {'kernelVersion': 'same'},
            'kata_inputs_sha256': None if arm == 'runc' else 'kata',
        })
    return rows


class MemoryTableTests(unittest.TestCase):
    """Use distinct deltas that round to zero to expose premature rounding."""

    @staticmethod
    def analyze(rows, catalog=CATALOG):
        with (patch.object(memory, 'read_case', side_effect=lambda row: row),
              patch.object(memory, 'decode_json', return_value=catalog)):
            return memory.analyze(rows)

    def test_unrounded_signed_ratios_and_exact_order(self):
        rows = _rows()
        data = self.analyze(rows)
        self.assertEqual(data, self.analyze(reversed(rows)))
        self.assertFalse(data['scientific_qualified'] or data['physical_placement_verified']
                         or data['teardown_independently_verified'])
        self.assertEqual(data['catalog_sha256'], sha((PROJECT/'cases.json').read_bytes()))
        for key in ('table_5_1', 'table_7_1'):
            table = data['tables'][key]
            self.assertEqual([x['case'] for x in table], CATALOG['outputs'][key])
            for row, item in zip(rows, table, strict=True):
                self.assertEqual(item['run_id'], row['run_id'])
                self.assertEqual(item['mib_per_pod'], row['mib_per_pod'])
        baseline, qemu, fc = data['tables']['table_7_1']
        self.assertIsNone(baseline['percent_of_runc'])
        self.assertEqual(qemu['percent_of_runc'], 10100/35)
        self.assertEqual(fc['percent_of_runc'], -500/35)
        for row in (qemu, fc):
            self.assertEqual(row['baseline_run_id'], baseline['run_id'])

    def test_incomplete_or_incompatible_sets_cannot_supply_a_table(self):
        rows = _rows()
        for bad in (rows[:2], rows+rows[:1], rows[:2]+rows[:1]):
            with self.assertRaises(ValueError):
                self.analyze(bad)
        for key, value in [('run_id', '0'), ('case', CASES['runc']), ('host_sha256', 'other'),
                           ('common_software_sha256', 'changed'), ('guest_versions', {}),
                           ('kata_inputs_sha256', 'changed'), ('workspace_sha256', '0')]:
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.analyze([*rows[:2], dict(rows[2], **{key: value})])
        for key in ('node_uids', 'guest_uuids', 'boot_ids'):
            with self.subTest(field=key), self.assertRaises(ValueError):
                bad = _rows()
                bad[2][key][0] = bad[0][key][1]
                self.analyze(bad)
        for value in (0, -1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'positive'):
                self.analyze([dict(rows[0], free_delta_sum_kib=value,
                                   mib_per_pod=value/(11*1024*100)), *rows[1:]])

    def test_catalog_cannot_change_a_label_or_the_protocol(self):
        for key in ('table_5_1', 'table_7_1'):
            catalog = deepcopy(CATALOG)
            catalog['outputs'][key].reverse()
            with self.subTest(table=key), self.assertRaises(ValueError):
                self.analyze(_rows(), catalog)
        for key, value in [('workers', True), ('pods_per_worker', 50), ('runtime', 'runc'),
                           ('runtime_filesystem', 'overlayfs'), ('pass', 'cpu')]:
            catalog = deepcopy(CATALOG)
            case, = (c for c in catalog['cases'] if c['id'] == CASES['kata-fc'])
            case[key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.analyze(_rows(), catalog)

    def test_rendered_csv_and_json_agree_and_never_overwrite_an_input(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = {root/r['run_id']: r for r in _rows()}
            for path in rows:
                path.mkdir()
            out = root/'tables'
            other = root/'other'
            with patch.object(memory, 'read_case', side_effect=rows.__getitem__):
                memory.render(rows, out)
                memory.render(reversed(rows), other)
                with self.assertRaises(FileExistsError):
                    memory.render(rows, out)
                with self.assertRaises(ValueError):
                    memory.render(rows, next(iter(rows))/'analysis')
            self.assertFalse(out.stat().st_mode & 0o077)
            data = decode_json((out/'analysis.json').read_bytes())
            self.assertEqual({p.name for p in out.iterdir()},
                             {'table-5.1.csv', 'table-7.1.csv', 'analysis.json'})
            for path in out.iterdir():
                self.assertEqual(path.read_bytes(), (other/path.name).read_bytes())
            for name in ('5.1', '7.1'):
                with (out/f'table-{name}.csv').open(newline='') as stream:
                    rendered = list(csv.DictReader(stream))
                expected = data['tables']['table_'+name.replace('.', '_')]
                self.assertEqual(rendered, [{k: '' if v is None else str(v)
                                             for k, v in row.items()} for row in expected])
