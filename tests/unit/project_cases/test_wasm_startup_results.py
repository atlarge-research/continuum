"""Check the per-density R12 startup comparison and its source bindings."""

# pylint: disable=missing-function-docstring,protected-access
from copy import deepcopy
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.benchmarks.wasm_memory import replay
from tests.unit import test_wasm_startup_replay as native
from tests.unit.test_stress_inputs import replace_artifact


PROJECT = Path(__file__).resolve().parents[3]/'projects/wasm-memory'
SPEC = importlib.util.spec_from_file_location('r12_startup', PROJECT/'startup_results.py')
study = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(study)
PUBLIC = PROJECT/'r12-runc-python-pods010.yaml'


def _selected(path, mode, public=PUBLIC):
    """Use the tracked experiment with the private fixture's real resolver and profiles."""
    document = yaml.safe_load(public.read_bytes())
    if mode == 'public':
        for key, name in document['use'].items():
            folder = Path.home()/'.continuum/configs/profiles'/key
            folder.mkdir(parents=True)
            (path.parent/(key+'.yaml')).rename(folder/(name+'.yaml'))
        path.write_bytes(public.read_bytes())
    else:
        document['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
        if mode == 'archive':
            worker = document['benchmark']['config']['image_pins']['worker']
            digest = worker['source_ref'].split('@')[1]
            worker['source_ref'] = 'oci-archive:/owner/python.tar@'+digest
        if mode == 'different':
            document['benchmark']['id'] = 'another-run'
        path.write_text(yaml.safe_dump(document, sort_keys=mode == 'sorted'))
    return resolve_experiment(path)


def _moved(root, mode='local', *, public=PUBLIC, owner=native, build=native._native_bundle):
    original = owner._nodes

    def versioned(run):
        response = original(run)
        for i, node in enumerate(response['items']):
            info = node['status']['nodeInfo']
            info.update(architecture='amd64', operatingSystem='linux', osImage='Ubuntu 22.04.5 LTS',
                        kernelVersion='5.15.0', containerRuntimeVersion='containerd://1.7.27',
                        kubeletVersion='v1.27.0-test', kubeProxyVersion='v1.27.0-test',
                        systemUUID='b'+native.UID[1:-1]+str(i))
            if not i:
                info['bootID'] = 'c'+native.UID[1:]
        return response

    with (TemporaryDirectory(dir=root) as tmp, patch.dict(os.environ, HOME=tmp),
          patch.object(owner, '_nodes', versioned),
          patch.object(native, 'resolve_experiment', lambda path: _selected(path, mode, public))):
        path = build(Path(tmp)).rename(root/'moved')
    receipt = decode_json((path/'result.json').read_bytes())
    invocation = decode_json((path/'invocation.json').read_bytes())
    invocation['owners'][0]['machine_id'] = 'a'*32
    replace_artifact(path, receipt, 'infrastructure.invocation', canonical_json(invocation))
    (path/'result.json').write_bytes(canonical_json(receipt)+b'\n')
    return path


class StartupResultTests(unittest.TestCase):
    """Compare only complete native startup intervals from the selected inputs."""

    def test_profile_forms_reproduce_the_same_moved_observation(self):
        for mode in ('public', 'local', 'archive'):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                path = _moved(Path(tmp), mode)
                point = study.read_case(path)
                self.assertEqual(point['case'], PUBLIC.stem)
                actual = sha((path/'result.json').read_bytes())
                self.assertEqual(point['canonical_result_sha256'], actual)
                self.assertEqual(point['project_experiment_sha256'], sha(PUBLIC.read_bytes()))
                self.assertEqual(point['experiment_sha256'] == sha(PUBLIC.read_bytes()),
                                 mode == 'public')
                self.assertEqual(point['startup_interval_ns'],
                                 {'lower_ns': 2400000100, 'upper_ns': 2700000100})

    def test_sorted_profile_variant_is_limited_to_memory(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp), 'sorted')
            self.assertEqual(replay.startup(path)['holds'], [])
            with self.assertRaisesRegex(ValueError, 'experiment bytes'):
                study.read_case(path)

    def test_alternate_experiment_with_identical_workload_is_rejected(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp), 'different')
            self.assertEqual(replay.startup(path)['holds'], [])
            with self.assertRaisesRegex(ValueError, 'experiment bytes'):
                study.read_case(path)

            lock = decode_json((path/'experiment_lock.json').read_bytes())
            with TemporaryDirectory() as sibling:
                match = _moved(Path(sibling))
                source = decode_json((match/'experiment_lock.json').read_bytes())['payload']
                lock['payload']['sources'][0]['sha256'] = source['sources'][0]['sha256']
            lock['payload_sha256'] = sha(canonical_json(lock['payload']))
            raw = canonical_json(lock)+b'\n'
            result = decode_json((path/'result.json').read_bytes())
            replace_artifact(path, result, 'experiment.lock', raw)
            result['lock_sha256'] = 'sha256:'+sha(raw)
            (path/'result.json').write_bytes(canonical_json(result)+b'\n')
            self.assertEqual(replay.startup(path)['holds'], [])
            with self.assertRaisesRegex(ValueError, 'resolved settings differ'):
                study.read_case(path)

    def test_bad_timing_or_workload_never_produces_a_point(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp))
            for role in ('startup-clock.json', 'cleanup.json'):
                with self.subTest(role=role), native._repin(path, {role: b'{}'}):
                    with self.assertRaisesRegex(ValueError, 'startup held'):
                        study.read_case(path)

    def test_final_guest_identity_and_build_matter_after_native_replay(self):
        with TemporaryDirectory() as tmp:
            path = _moved(Path(tmp))
            raw = (path/'benchmark'/'commands.jsonl').read_bytes().splitlines()
            command = next(r for r in map(decode_json, reversed(raw))
                           if r['argv'][-4:] == ['get', 'nodes', '-o', 'json'])
            role = command['receipt']+'.stdout'
            nodes = decode_json((path/'benchmark'/role).read_bytes())
            worker = nodes['items'][1]['status']['nodeInfo']
            for field, value in (('containerRuntimeVersion', 'containerd://Unknown'),
                                 ('systemUUID', worker['systemUUID'])):
                changed = deepcopy(nodes)
                changed['items'][0]['status']['nodeInfo'][field] = value
                with (self.subTest(field=field),
                      native._repin(path, {role: canonical_json(changed)})):
                    self.assertEqual(replay.startup(path)['holds'], [])
                    with self.assertRaises(ValueError):
                        study.read_case(path)

    def test_functional_100_pod_control_has_no_published_startup_point(self):
        result = {'status': 'startup_verified', 'holds': [], 'startup_interval_ns': None}
        with patch.object(replay, 'startup_inputs', return_value=(None, None, result)):
            with self.assertRaisesRegex(ValueError, 'timed'):
                study.read_case('control')


def _points(count):
    return [{
        'case': f'r12-{arm}-pods{count:03d}', 'pods': count, 'arm': arm,
        'run_id': f'run-{i}', 'workspace_sha256': f'private-{i}',
        'node_uids': [f'n{i}a', f'n{i}b'], 'guest_uuids': [f'g{i}a', f'g{i}b'],
        'boot_ids': [f'b{i}a', f'b{i}b'], 'host_sha256': 'same host',
        'guest_versions': {'kernelVersion': 'same'}, 'common_software_sha256': 'stock',
        'startup_interval_ns': {'lower_ns': 1000000000+i, 'upper_ns': 1200000000+i},
    } for i, arm in enumerate(study.analysis.ARMS)]


def _cohort(rows):
    with patch.object(study, 'read_case', side_effect=lambda row: row):
        return study.analyze(rows)


class StartupCohortTests(unittest.TestCase):
    """Use one measured interval per arm without filling a failed cell."""

    def test_exact_figure_mapping_in_either_order(self):
        for count, figure in [(10, '8'), (400, '9')]:
            rows = _points(count)
            report = _cohort(rows)
            self.assertEqual(report['figure'], figure)
            self.assertFalse(report['scientific_qualified'])
            self.assertEqual(canonical_json(report), canonical_json(_cohort(reversed(rows))))
            for row, point in zip(rows, report['cases'], strict=True):
                self.assertEqual(point, {'case': row['case'], 'run_id': row['run_id']})
                self.assertEqual(report['runs'][point['run_id']], row)

    def test_only_absent_400_shim_wasmer_may_be_empty(self):
        for count in (10, 400):
            rows = _points(count)
            for i, omitted in enumerate(rows):
                subset = rows[:i]+rows[i+1:]
                with self.subTest(case=omitted['case']):
                    if omitted['case'] == 'r12-shim-wasmer-pods400':
                        report = _cohort(subset)
                        self.assertEqual(len(report['runs']), 8)
                        self.assertEqual(report['cases'][i],
                                         {'case': omitted['case'], 'run_id': None})
                        with patch.object(study, 'read_case',
                                          side_effect=[*subset, ValueError('held')]):
                            with self.assertRaisesRegex(ValueError, 'held'):
                                study.analyze([*subset, omitted])
                    else:
                        with self.assertRaises(ValueError):
                            _cohort(subset)

    def test_reused_identity_or_different_host_build_or_software_is_rejected(self):
        rows = _points(400)
        for key in ('workspace_sha256', 'run_id', 'guest_uuids', 'boot_ids', 'node_uids',
                    'host_sha256', 'guest_versions', 'common_software_sha256'):
            changed = deepcopy(rows)
            if isinstance(changed[0][key], list):
                changed[0][key][1] = rows[1][key][0]
            elif key in ('workspace_sha256', 'run_id'):
                changed[0][key] = rows[1][key]
            else:
                changed[0][key] = 'other'
            with self.subTest(key=key), self.assertRaises(ValueError):
                _cohort(changed)
        for extra in (rows[1], _points(10)[0]):
            with self.assertRaises(ValueError):
                _cohort([extra, *rows[1:]])


class StartupFigureTests(unittest.TestCase):
    """Check the rendered bounds and the retained one-observation inputs."""

    def test_intervals_and_labels_use_both_limits_in_catalog_order(self):
        for count in (10, 400):
            rows = _points(count)
            # Exact milliseconds and either side of the display boundaries.
            rows[1]['startup_interval_ns'] = {'lower_ns': 999999999, 'upper_ns': 1200000001}
            if count == 400:
                del rows[5]
            report = _cohort(reversed(rows))
            axis, = study._figure(report).axes
            labels = [text.get_text() for text in axis.texts]
            self.assertEqual(labels[:2], ['1.000–1.200', '0.999–1.201'])
            self.assertEqual(len(labels), 9)
            arms = [tick.get_text().lower().replace(' / ', '-') for tick in axis.get_yticklabels()]
            self.assertEqual(tuple(arms), study.analysis.ARMS)
            if count == 400:
                self.assertEqual(labels[5], 'Missing')
            else:
                self.assertNotIn('Missing', labels)
            for line, row in zip(axis.lines, rows, strict=True):
                y = study.analysis.ARMS.index(row['arm'])
                bounds = row['startup_interval_ns']
                self.assertEqual(list(line.get_ydata()), [y, y])
                self.assertEqual(list(line.get_xdata()),
                                 [bounds['lower_ns']/1e9, bounds['upper_ns']/1e9])

    def test_reversed_inputs_reproduce_the_same_private_files(self):
        with TemporaryDirectory() as root:
            data = {Path(root)/r['run_id']: r for r in _points(400)
                    if r['case'] != study.LIMITATION}
            for path in data:
                path.mkdir()
            first, second = Path(root)/'first', Path(root)/'second'
            with patch.object(study, 'read_case', side_effect=data.__getitem__):
                study.render(data, first)
                study.render(reversed(data), second)
                report = study.analyze(data)
                with self.assertRaises(ValueError):
                    study.render(data, next(iter(data))/'output')
                with self.assertRaises(FileExistsError):
                    study.render(data, first)
            files = {f.name: f.read_bytes() for f in first.iterdir()}
            self.assertEqual(set(files), {'analysis.json', 'figure-9.pdf'})
            self.assertFalse(first.stat().st_mode & 0o077)
            self.assertTrue(files['figure-9.pdf'].startswith(b'%PDF-'))
            self.assertEqual(decode_json(files['analysis.json']), report)
            self.assertEqual(files, {f.name: f.read_bytes() for f in second.iterdir()})
            failed = Path(root)/'failed'
            with patch.object(study, 'read_case', side_effect=ValueError('held')):
                with self.assertRaisesRegex(ValueError, 'held'):
                    study.render(data, failed)
            self.assertFalse(failed.exists())
