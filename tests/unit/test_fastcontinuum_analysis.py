"""Offline project tests; synthetic observations are never figure evidence."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from uuid import UUID

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock

from modules.benchmarks import result_bundle
from modules.benchmarks.image_classification import measurements
from tests.unit.test_benchmark_result_bundle import _result
from tests.unit.test_knative_classification_contract import prepared_case


ROOT = Path(__file__).resolve().parents[2]


def load_project(name):
    """Load the file without requiring a Python package or executing its CLI."""
    path = ROOT / "projects" / name / "analysis.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EndpointScalingRenderTests(unittest.TestCase):
    """Synthetic observations exercise shared plots, never scientific qualification."""

    def report(self, project):
        """Use normal selection validation and equal-run aggregation at the native seam."""
        # pylint: disable=protected-access
        analysis = load_project(project)
        reader = analysis if project == 'fastcontinuum-2023' else analysis._FAST
        selection = {'schema_version': 1, 'cases': {}}
        data = {'src/images/photo': {'sha256': 'a' * 64, 'size': 10},
                'src/model.tflite': {'sha256': 'b' * 64, 'size': 20}}
        local_inputs = {'input_set': 'fixture', 'asset_manifest_sha256': 'c' * 64,
                        'producers': {'combined': {'data': data, 'program': 'combined'}}}
        mqtt_inputs = {'input_set': 'fixture', 'asset_manifest_sha256': 'c' * 64,
            'producers': {'publisher': {'data': {'src/images/photo': data['src/images/photo']},
                                        'program': 'publisher'},
                          'subscriber': {'data': {'src/model.tflite': data['src/model.tflite']},
                                         'program': 'subscriber'}}}
        figure_id = 5 if project == 'fastcontinuum-2023' else 7
        for case in analysis.catalog()['cases']:
            if case['figure'] != figure_id or case.get('backend') == 'knative':
                continue
            protocol = {'case': case['case'], 'source_sha256': case['current_source_SHA256'],
                'decisions': case['required_decisions'], 'worker_processes': 3,
                'resolved_inputs': {'application_worker_cpu': 3.5},
                'local_policy': {'application_cpu_millicores': 500, 'frequency_hz': 5,
                                 'vm_cores': 1, 'vm_cpu_quota': 0.5}}
            selection['cases'][case['case']] = {'protocol': protocol,
                'protocol_sha256': reader.digest(json.dumps(protocol, sort_keys=True,
                    separators=(',', ':')).encode()), 'repetitions': 2,
                'metrics': ['local_latency_ms'] if case.get('backend') == 'local_combined' else
                           ['rtt_ms', 'load_percent'],
                'runs': [{'run_id': case['case'] + str(index), 'directory': case['case'],
                          'result_sha256': 'd' * 64,
                          'evidence': {'path': 'proof', 'sha256': 'e' * 64}}
                         for index in range(2)]}
        def observed(_root, run, _protocol, _metrics, case):
            local = case.get('backend') == 'local_combined'
            processing = 100 if run['run_id'].endswith('0') else 300
            metrics = ({'local_latency_ms': processing * 10} if local else
                       {'load_percent': case['target']['publishers'] * 70,
                        'rtt_ms': case['target']['publishers'] * 10000})
            return {'metrics': metrics, 'unavailable': {},
                'series': {'combined': {'local_processing_ms': {'mean': processing}}},
                'recorder_windows': {}, 'limitations': ['synthetic native seam'],
                'input_identity': local_inputs if local else mqtt_inputs}
        with mock.patch.object(reader, '_run', side_effect=observed):
            report = analysis.analyze(selection, Path('/unused'))
        return analysis, reader, report

    def test_both_studies_pdf_provenance_and_local_equal_run_load(self):
        """Shared plots fit all observations and retain holds and family distinctions."""
        # pylint: disable=import-outside-toplevel
        from matplotlib.figure import Figure
        for project in ('fastcontinuum-2023', 'ccgrid-2023'):
            with self.subTest(project=project), tempfile.TemporaryDirectory() as temporary:
                analysis, reader, report = self.report(project)
                output = Path(temporary) / 'render'
                savefig = Figure.savefig
                with mock.patch.object(Figure, 'savefig', autospec=True,
                                       side_effect=savefig) as save:
                    reader.render_endpoint_scaling(report, output, case_catalog=analysis.catalog())
                axis = save.call_args.args[0].axes[0]
                latency_axis = save.call_args.args[0].axes[1]
                self.assertEqual(latency_axis.get_yscale(), 'log')
                self.assertGreater(latency_axis.get_ylim()[1], 80000)
                self.assertGreater(axis.get_ylim()[1], 560)
                self.assertEqual(len(axis.patches), 9)
                self.assertEqual(len(axis.lines), 3)
                self.assertEqual(len(latency_axis.lines), 3)
                self.assertEqual([line.get_ydata()[0] for line in axis.lines], [100, 200, 300])
                self.assertTrue((output / 'EndpointScaling_load_development.pdf').read_bytes(
                    ).startswith(b'%PDF'))
                table = json.loads((output / 'EndpointScaling_load_development.json').read_bytes())
                self.assertEqual(len(table['rows']), 9)
                local = next(row for row in table['rows'] if row['group'] == 'local')
                self.assertEqual(local['load_percent']['mean'], 100)
                self.assertEqual([row['load_percent'] for row in local['per_run']], [50, 150])
                self.assertEqual(local['latency_ms']['mean'], 2000)
                self.assertEqual(local['analysis']['status'], 'incomplete')
                self.assertIn('nominal VM-core', table['load_definition'])
                with self.assertRaises(FileExistsError):
                    reader.render_endpoint_scaling(report, output, case_catalog=analysis.catalog())

    def test_incomplete_nonfinite_policy_and_provenance_reject_before_files(self):
        """Each evidence gate rejects independently without leaving plot artifacts."""
        analysis, reader, report = self.report('fastcontinuum-2023')
        local = next(row for row in report['cases'] if row['case'].endswith('endpoint-local'))
        index = report['cases'].index(local)
        variants = []
        missing = copy.deepcopy(report)
        missing['cases'][index]['observations_complete'] = False
        variants.append(missing)
        for key, value in (('frequency_hz', 6), ('application_cpu_millicores', 2000)):
            bad = copy.deepcopy(report)
            record = bad['cases'][index]
            record['protocol']['local_policy'][key] = value
            record['protocol_sha256'] = reader.digest(json.dumps(record['protocol'],
                sort_keys=True, separators=(',', ':')).encode())
            variants.append(bad)
        bad = copy.deepcopy(report)
        bad['cases'][index]['selected_runs'][0]['evidence'] = {}
        variants.append(bad)
        bad = copy.deepcopy(report)
        bad['input_cohorts']['mqtt']['producers']['subscriber']['data'][
            'src/model.tflite'] = {'sha256': 'f' * 64, 'size': 20}
        variants.append(bad)
        bad = copy.deepcopy(report)
        first = next(row for row in bad['cases'] if row.get('run_metrics')
                     and row['measurement_family'] == 'mqtt')
        first['run_metrics'][first['selected_runs'][0]['run_id']]['rtt_ms'] = float('inf')
        variants.append(bad)
        bad = copy.deepcopy(report)
        first = next(row for row in bad['cases'] if row.get('run_metrics')
                     and row['measurement_family'] == 'mqtt')
        first['selected_runs'][0]['run_id'] = local['selected_runs'][0]['run_id']
        variants.append(bad)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'invalid'
            for index, variant in enumerate(variants):
                with self.subTest(variant=index):
                    with self.assertRaises((ValueError, KeyError)):
                        reader.render_endpoint_scaling(variant, output,
                                                       case_catalog=analysis.catalog())
                    self.assertFalse(output.exists())

    def test_optional_cli_routes_and_report_overlap(self):
        """Both CLIs call the shared renderer and retain held exit codes and fresh files."""
        for project in ('fastcontinuum-2023', 'ccgrid-2023'):
            with self.subTest(project=project), tempfile.TemporaryDirectory() as temporary:
                analysis, reader, report = self.report(project)
                root = Path(temporary)
                selection = root / 'selection.json'
                selection.write_text('{"schema_version":1,"cases":{}}')
                output, plots = root / 'report.json', root / 'plots'
                with mock.patch.object(analysis, 'analyze', return_value=report), \
                     mock.patch.object(reader, 'render_endpoint_scaling') as render:
                    self.assertEqual(analysis.main([str(selection), str(output),
                        '--endpoint-scaling-dir', str(plots)]), 2)
                    render.assert_called_once()
                    with self.assertRaises(FileExistsError):
                        analysis.main([str(selection), str(output),
                            '--endpoint-scaling-dir', str(plots)])
                    with self.assertRaisesRegex(ValueError, 'conflict'):
                        analysis.main([str(selection), str(plots / 'report.json'),
                            '--endpoint-scaling-dir', str(plots)])
                    other = '--figure7-dir' if project == 'fastcontinuum-2023' else '--figure8-dir'
                    with mock.patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as stopped:
                        analysis.main([str(selection), str(root / 'unused.json'),
                            '--endpoint-scaling-dir', str(plots), other, str(root / 'other')])
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertFalse((root / 'unused.json').exists())


class Figure6RenderTests(unittest.TestCase):
    """Synthetic 55-cell RTT artifacts preserve source and held qualification evidence."""

    def setUp(self):
        self.analysis = load_project('fastcontinuum-2023')

    def report(self):
        """Exercise the real report route at its separately tested native admission seam."""
        selection = {'schema_version': 1, 'cases': {}}
        for case in self.analysis.catalog()['cases']:
            if case['figure'] != 6:
                continue
            protocol = {'case': case['case'], 'source_sha256': case['current_source_SHA256'],
                        'decisions': case['required_decisions']}
            selection['cases'][case['case']] = {'protocol': protocol,
                'protocol_sha256': self.analysis.digest(json.dumps(protocol,
                    sort_keys=True, separators=(',', ':')).encode()),
                'metrics': ['rtt_ms', 'load_percent', 'queue_ms'], 'repetitions': 1,
                'runs': [{'run_id': case['case'], 'directory': case['case'],
                          'result_sha256': 'a' * 64,
                          'evidence': {'path': 'proof', 'sha256': 'b' * 64}}]}
        def observed(_root, _run, _protocol, _metrics, case):
            delay = int(case['case'].split('-lat')[1].split('-')[0])
            return {'metrics': {'rtt_ms': 0.01 if delay == 0 else delay * 1000,
                                'load_percent': 123},
                    'unavailable': {'queue_ms': 'synthetic missing queue'},
                    'series': {}, 'recorder_windows': {}, 'limitations': ['synthetic seam'],
                    'input_identity': {'fixture': 'same admitted producer cohort'}}
        with mock.patch.object(self.analysis, '_run', side_effect=observed):
            return self.analysis.analyze(selection, Path('/unused'))

    def test_pdf_55_cells_five_series_and_held_queue_provenance(self):
        """All RTT observations fit log axes; unavailable queue does not gate RTT output."""
        # pylint: disable=import-outside-toplevel
        from matplotlib.figure import Figure
        report = self.report()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'figure6'
            savefig = Figure.savefig
            with mock.patch.object(Figure, 'savefig', autospec=True, side_effect=savefig) as save:
                self.analysis.render_figure6(report, output)
            axis = save.call_args.args[0].axes[0]
            self.assertEqual(axis.get_yscale(), 'log')
            self.assertLess(axis.get_ylim()[0], .01)
            self.assertGreater(axis.get_ylim()[1], 100000)
            self.assertEqual(len(axis.lines), 5)
            self.assertTrue(all(list(line.get_xdata()) == list(range(0, 101, 10))
                                for line in axis.lines))
            self.assertTrue((output / 'LatencyCPUVariation_development.pdf').read_bytes(
                ).startswith(b'%PDF'))
            table = json.loads((output / 'LatencyCPUVariation_development.json').read_bytes())
            self.assertEqual(len(table['rows']), 55)
            self.assertEqual({row['application_cpu'] for row in table['rows']}, {.5, 1, 2, 4, 8})
            self.assertTrue(all(row['analysis']['status'] == 'incomplete' for row in table['rows']))
            self.assertEqual(table['rows'][0]['analysis']['metrics']['load_percent']['mean'], 123)
            self.assertIn('queue_ms', table['rows'][0]['analysis']['unavailable_metrics'])
            with self.assertRaises(FileExistsError):
                self.analysis.render_figure6(report, output)

    def test_missing_nonfinite_unreplayed_and_conflicting_provenance_reject(self):
        """No rejected report leaves a partial output directory."""
        report = self.report()
        index = next(index for index, row in enumerate(report['cases']) if row['figure'] == 6)
        variants = []
        missing = copy.deepcopy(report)
        missing['cases'].pop(index)
        variants.append(missing)
        for key, value in (('configured_case_lock_replayed', False), ('protocol_sha256', 'bad')):
            bad = copy.deepcopy(report)
            bad['cases'][index][key] = value
            variants.append(bad)
        bad = copy.deepcopy(report)
        row = bad['cases'][index]
        row['run_metrics'][row['selected_runs'][0]['run_id']]['rtt_ms'] = float('inf')
        variants.append(bad)
        bad = copy.deepcopy(report)
        bad['input_cohorts']['mqtt'] = {'status': 'incompatible'}
        variants.append(bad)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'invalid'
            for variant in variants:
                with self.assertRaises((ValueError, KeyError)):
                    self.analysis.render_figure6(variant, output)
                self.assertFalse(output.exists())

    def test_cli_fresh_path_guard_and_render_exclusion(self):
        """The optional renderer retains exit 2 and fails before conflicting writes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, output, plots = root / 'selection.json', root / 'report.json', root / 'plots'
            selection.write_text('{"schema_version":1,"cases":{}}')
            with mock.patch.object(self.analysis, 'analyze', return_value=self.report()), \
                 mock.patch.object(self.analysis, 'render_figure6') as render:
                self.assertEqual(self.analysis.main([str(selection), str(output),
                    '--figure6-dir', str(plots)]), 2)
                render.assert_called_once()
                with self.assertRaises(FileExistsError):
                    self.analysis.main([str(selection), str(output), '--figure6-dir', str(plots)])
                with self.assertRaisesRegex(ValueError, 'conflict'):
                    self.analysis.main([str(selection), str(plots / 'report.json'),
                        '--figure6-dir', str(plots)])
                with mock.patch.object(sys, 'stderr'), self.assertRaises(SystemExit):
                    self.analysis.main([str(selection), str(root / 'unused.json'),
                        '--figure6-dir', str(plots), '--figure7-dir', str(root / 'other')])


class Figure7RenderTests(unittest.TestCase):
    """Synthetic plotting inputs never confer physical or scientific qualification."""

    def setUp(self):
        self.analysis = load_project('fastcontinuum-2023')
        self.selection = {'schema_version': 1, 'cases': {}}
        for case in self.analysis.catalog()['cases']:
            if case['figure'] != 7:
                continue
            protocol = {'case': case['case'], 'source_sha256': case['current_source_SHA256'],
                        'decisions': case['required_decisions']}
            self.selection['cases'][case['case']] = {
                'protocol': protocol, 'protocol_sha256': self.analysis.digest(json.dumps(
                    protocol, sort_keys=True, separators=(',', ':')).encode()),
                'repetitions': 1, 'metrics': ['http_round_trip_ms'], 'runs': [{
                    'run_id': case['case'], 'directory': case['case'],
                    'result_sha256': 'a' * 64, 'evidence': {'path': 'proof', 'sha256': 'b' * 64}}]}

    def observed(self, _root, _run, _protocol, _metrics, case):
        """Supply synthetic HTTP observations at the independently tested native-reader seam."""
        return {'metrics': {'http_round_trip_ms': case['target']['publishers'] * 10},
                'unavailable': {}, 'series': {}, 'recorder_windows': {},
                'limitations': ['synthetic numerical seam'],
                'input_identity': {'fixture': 'flower60'}}

    def report(self):
        """Keep real selection, aggregation and held qualification behavior."""
        with mock.patch.object(self.analysis, '_run', side_effect=self.observed):
            return self.analysis.analyze(self.selection, Path('/unused'))

    def test_grid_pdf_table_and_scientific_hold(self):
        """The real PDF plots all cells with retained source data and held statuses."""
        # pylint: disable=import-outside-toplevel
        from matplotlib.figure import Figure
        report = self.report()
        before = copy.deepcopy(report)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'figure7'
            savefig = Figure.savefig
            with mock.patch.object(Figure, 'savefig', autospec=True, side_effect=savefig) as save:
                self.analysis.render_figure7(report, output)
            axis = save.call_args.args[0].axes[0]
            self.assertEqual(axis.get_xscale(), 'log')
            self.assertEqual(list(axis.get_xticks()), [1, 2, 4, 8])
            self.assertEqual(len(axis.lines), 3)
            self.assertFalse(axis.collections)  # No invented uncertainty/error bars.
            for line in axis.lines:
                self.assertEqual(list(line.get_xdata()), [1, 2, 4, 8])
                self.assertEqual(list(line.get_ydata()), [10, 20, 40, 80])
            self.assertTrue((output / 'figure7.pdf').read_bytes().startswith(b'%PDF'))
            table = json.loads((output / 'figure7-values.json').read_bytes())
            self.assertEqual(len(table['rows']), 12)
            self.assertEqual({(r['endpoints_per_worker'], r['worker_vcpus'])
                              for r in table['rows']},
                             {(ep, cpu) for ep in (1, 2, 4, 8) for cpu in (2, 4, 8)})
            self.assertEqual(table['units'], 'ms')
            self.assertIn('Knative', table['qualification'])
            self.assertIn('flower60', table['qualification'])
            self.assertEqual(table['input_cohort'], {'fixture': 'flower60'})
            for row in table['rows']:
                self.assertEqual(row['http_round_trip_ms'], row['endpoints_per_worker'] * 10)
                self.assertEqual(row['analysis']['status'], 'incomplete')
                self.assertEqual(row['analysis']['selected_runs'][0]['run_id'], row['case'])
                self.assertTrue(row['held_gates'])
                self.assertNotIn('native_series', row['analysis'])
                self.assertNotIn('recorder_windows', row['analysis'])
            with self.assertRaises(FileExistsError):
                self.analysis.render_figure7(report, output)
        self.assertEqual(report, before)

    def test_invalid_or_missing_cells_fail_before_outputs(self):
        """No invalid grid can leave even an output directory behind."""
        base = self.report()
        index = next(i for i, row in enumerate(base['cases']) if row['figure'] == 7)
        changes = [lambda r: r['cases'].pop(index),
                   lambda r: r['input_cohorts'].update(http={'status': 'incompatible'}),
                   lambda r: r['cases'][index].update(observations_complete=False),
                   lambda r: r['cases'][index].update(measurement_family='mqtt'),
                   lambda r: r['cases'][index]['selected_runs'].clear(),
                   lambda r: r['cases'][index]['metrics']['http_round_trip_ms'].update(runs=2)]
        for value in (float('nan'), float('inf'), 0, -1, True):
            changes.append(lambda r, value=value: r['cases'][index]['metrics'][
                'http_round_trip_ms'].update(mean=value))
        for change in changes:
            report = copy.deepcopy(base)
            change(report)
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / 'figure7'
                with self.assertRaises(ValueError):
                    self.analysis.render_figure7(report, output)
                self.assertFalse(output.exists())

    def test_cli_uses_analysis_and_retains_held_exit_status(self):
        """Successful development rendering preserves the CLI's incomplete-study exit."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text(json.dumps(self.selection), encoding='utf-8')
            with mock.patch.object(self.analysis, '_run', side_effect=self.observed):
                status = self.analysis.main([str(selection), str(root / 'report.json'),
                                             '--figure7-dir', str(root / 'figure7')])
            self.assertEqual(status, 2)
            report = json.loads((root / 'report.json').read_bytes())
            self.assertTrue(any(row['status'] == 'missing' for row in report['cases']))
            self.assertTrue((root / 'figure7' / 'figure7.pdf').exists())

    def test_cli_missing_selection_leaves_all_outputs_absent(self):
        """A native selection failure blocks both the report and figure artifacts."""
        self.selection['cases'].pop(next(iter(self.selection['cases'])))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text(json.dumps(self.selection), encoding='utf-8')
            with mock.patch.object(self.analysis, '_run', side_effect=self.observed):
                with self.assertRaises(ValueError):
                    self.analysis.main([str(selection), str(root / 'report.json'),
                                        '--figure7-dir', str(root / 'figure7')])
            self.assertFalse((root / 'report.json').exists())
            self.assertFalse((root / 'figure7').exists())

    def test_cli_report_collision_leaves_figure_directory_absent(self):
        """Reserve each output path for exactly one artifact."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text(json.dumps(self.selection), encoding='utf-8')
            figure = root / 'figure7'
            for report in (figure, figure / 'figure7.pdf', figure / 'figure7-values.json'):
                with self.subTest(report=report):
                    with mock.patch.object(self.analysis, '_run', side_effect=self.observed):
                        with self.assertRaisesRegex(ValueError, 'conflicts with Figure 7 outputs'):
                            self.analysis.main([str(selection), str(report),
                                                '--figure7-dir', str(figure)])
                    self.assertFalse(figure.exists())

    def test_drawing_or_output_write_failure_leaves_no_destination(self):
        """A failed draw or second-file write cleans only this invocation's outputs."""
        report = self.report()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'figure7'
            with mock.patch('matplotlib.figure.Figure.savefig', side_effect=OSError('draw')):
                with self.assertRaisesRegex(OSError, 'draw'):
                    self.analysis.render_figure7(report, output)
            self.assertFalse(output.exists())
            original_open = Path.open

            def open_output(path, *args, **kwargs):
                if path.name == 'figure7-values.json':
                    raise OSError('table write')
                return original_open(path, *args, **kwargs)

            with mock.patch.object(Path, 'open', new=open_output):
                with self.assertRaisesRegex(OSError, 'table write'):
                    self.analysis.render_figure7(report, output)
            self.assertFalse(output.exists())


class ScalingInputTests(unittest.TestCase):
    """Resolve maintained study inputs through the real lock and benchmark admission."""

    def test_figure6_grid_sources_resources_and_owned_plans(self):
        """All 55 selected cells retain their source policy and admit real closed plans."""
        # Synthetic pins and guest addresses only; this performs no deployment or probes.
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        import configparser
        from infrastructure.directed_links import LinkProfile, plan_static_links
        from modules.benchmarks.image_classification import runtime
        from modules.infrastructure.qemu.deployment_state import GuestAllocation
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        project = ROOT / 'projects/fastcontinuum-2023'
        catalog = json.loads((project / 'cases.json').read_bytes())
        cases = [row for row in catalog['cases'] if row['figure'] == 6]
        expected = {f'r01-f06-lat{latency:03d}-cpu{cpu:03d}'
                    for latency in range(0, 101, 10) for cpu in (50, 100, 200, 400, 800)}
        self.assertEqual({case['case'] for case in cases}, expected)
        self.assertEqual({path.stem for path in project.glob('r01-f06-*.yaml')}, expected)
        baseline = _intent(json.loads(stock_case(1, 4).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                source = subprocess.check_output(
                    ['git', 'show', f"{catalog['source_commit']}:{case['source']}"], cwd=ROOT)
                self.assertEqual(hashlib.sha256(source).hexdigest(),
                                 case['historical_source_SHA256'])
                self.assertEqual(hashlib.sha256(source).hexdigest(),
                                 case['current_source_SHA256'])
                declarations = configparser.ConfigParser()
                declarations.read_string(source.decode('utf-8'))
                for section, values in case['source_declarations'].items():
                    for key, value in values.items():
                        self.assertEqual(declarations[section][key], value)
                self.assertFalse(case['runtime_ready'])
                self.assertTrue(case['held_gates'])
                experiment = yaml.safe_load((project / (case['case'] + '.yaml')).read_bytes())
                self.assertEqual(experiment['benchmark']['id'], case['case'])
                self.assertEqual(experiment['benchmark']['assign_to'],
                                 {'match': {'cluster': 'cloud-1'}})
                config = experiment['benchmark']['config']
                source_benchmark = declarations['benchmark']
                self.assertEqual(config, {
                    'frequency': int(source_benchmark['frequency']), 'duration': 300,
                    'applications_per_worker': 1, 'application_endpoint_cpu': 1,
                    'application_endpoint_memory': 1,
                    'application_worker_cpu': float(source_benchmark['application_worker_cpu']),
                    'application_worker_memory': float(
                        source_benchmark['application_worker_memory'])})
                self.assertEqual(experiment['run'], {
                    'targets': ['infrastructure', 'software', 'benchmark'],
                    'registry_refresh': 'missing'})
                for cluster in experiment['infrastructure']['clusters']:
                    tier = cluster['tier']
                    vms = cluster['resources']['vms']
                    self.assertEqual(vms['count'],
                                     int(declarations['infrastructure'][tier + '_nodes']))
                    self.assertEqual(vms['spec'], {
                        'cores': int(declarations['infrastructure'][tier + '_cores']),
                        'memory_gb': float(declarations['infrastructure'][tier + '_memory']),
                        'cpu_quota': float(declarations['infrastructure'][tier + '_quota'])})
                source_infra = declarations['infrastructure']
                enabled = source_infra.getboolean('network_emulation', fallback=False)
                latency = source_infra.getfloat('cloud_endpoint_latency_avg', fallback=0)
                jitter = source_infra.getfloat('cloud_endpoint_latency_var', fallback=0)
                self.assertEqual(jitter, latency / 10)
                self.assertEqual(experiment['infrastructure']['network'], {
                    'emulation': enabled, 'wireless_preset': '4g', 'overrides': {
                        'cloud_endpoint_latency_avg': latency,
                        'cloud_endpoint_latency_var': jitter} if enabled else {}})
                environment, software = copy.deepcopy(baseline[1:])
                for document, kind in ((environment, 'Environment'), (software, 'Software')):
                    document.update(schema_version=1, kind='Continuum' + kind)
                environment['provider']['config'].update(
                    cpu_pin=True, guest_release='22.04', delete_on_exit=True, netperf=enabled)
                software['software']['modules'][0]['assign_to'] = {'match': {'tier': 'cloud'}}
                software['software']['modules'][-1]['assign_to'] = {
                    'match': {'cluster': 'endpoint-1'}}
                experiment['use'] = {'environment': './environment.yaml',
                                     'software': './software.yaml'}
                config['image_pins'] = copy.deepcopy(
                    baseline[0]['benchmark']['config']['image_pins'])
                root = Path(temporary)
                for name, document in (('experiment', experiment), ('environment', environment),
                                       ('software', software)):
                    (root / (name + '.yaml')).write_text(yaml.safe_dump(document))
                prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                runtime.preflight(prepared)
                _owner, controller, groups, images, _options = runtime._planned_groups(
                    prepared.experiment, prepared.plan)
                self.assertEqual((controller, groups), (1, ((2, (3, 4, 5, 6)),)))
                self.assertEqual(images['subscriber'].target_vm_ids, (2,))
                self.assertEqual(images['publisher'].target_vm_ids, (3, 4, 5, 6))
                self.assertFalse(runtime._distributed_intent(prepared.experiment))
                analysis = load_project('fastcontinuum-2023')
                lock = root / 'experiment.lock'
                lock.write_bytes(prepared.serialized)
                result = {'artifacts': {'experiment.lock': {'path': lock.name}},
                    'lock_sha256': 'sha256:' + hashlib.sha256(lock.read_bytes()).hexdigest(),
                    'resolved_inputs': {key: value for key, value in config.items()
                                        if key != 'image_pins'},
                    'observed_images': [{'role': role, 'vm_id': vm_id,
                        'source_ref': image.source_ref, 'manifest_digest': image.source_digest,
                        'config_digest': image.expected_config_digest}
                        for role, image in images.items() for vm_id in image.target_vm_ids]}
                protocol = {'worker_processes': max(1, int(config['application_worker_cpu']))}
                analysis._figure6_case_settings(root, result, case, protocol)
                if case['case'] in ('r01-f06-lat000-cpu050', 'r01-f06-lat010-cpu050'):
                    with self.assertRaisesRegex(ValueError, 'interpreter count'):
                        analysis._figure6_case_settings(root, result, case, {'worker_processes': 2})
                    bad = copy.deepcopy(result)
                    bad['observed_images'][0]['manifest_digest'] = 'sha256:' + 'f' * 64
                    with self.assertRaisesRegex(ValueError, 'image declaration'):
                        analysis._figure6_case_settings(root, bad, case, protocol)
                    for change in ('pin', 'netperf', 'memory', 'application', 'network'):
                        altered_experiment, altered_environment = copy.deepcopy(
                            (experiment, environment))
                        if change in ('pin', 'netperf'):
                            key = 'cpu_pin' if change == 'pin' else 'netperf'
                            altered_environment['provider']['config'][key] = (
                                False if change == 'pin' else not enabled)
                        elif change == 'memory':
                            altered_experiment['infrastructure']['clusters'][-1][
                                'resources']['vms']['spec']['memory_gb'] = 2
                        elif change == 'application':
                            altered_experiment['benchmark']['config'][
                                'application_worker_memory'] = 1.5
                        else:
                            altered_experiment['infrastructure']['network']['overrides'][
                                'cloud_endpoint_latency_avg'] = 99
                        (root / 'experiment.yaml').write_text(yaml.safe_dump(altered_experiment))
                        (root / 'environment.yaml').write_text(yaml.safe_dump(altered_environment))
                        altered = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                        lock.write_bytes(altered.serialized)
                        bad = copy.deepcopy(result)
                        bad['lock_sha256'] = 'sha256:' + hashlib.sha256(
                            lock.read_bytes()).hexdigest()
                        with self.subTest(change=change), self.assertRaisesRegex(
                                ValueError, 'Figure 6'):
                            analysis._figure6_case_settings(root, bad, case, protocol)
                resources = prepared.experiment.infrastructure.resources
                guests = tuple(GuestAllocation(vm.vm_id, 'local', f'guest{vm.vm_id}',
                                               f'192.168.100.{vm.vm_id}') for vm in resources)
                links = plan_static_links(prepared.experiment.infrastructure.network,
                                          resources, guests)
                # Endpoint peers are absent; only cloud peers and cloud–endpoint links exist.
                self.assertEqual(len(links), 18)
                if enabled:
                    endpoint_links = [link for link in links
                                      if (link.source.vm_id <= 2) != (link.target.vm_id <= 2)]
                    self.assertEqual(len(endpoint_links), 16)
                    self.assertTrue(all(link.profile == LinkProfile(latency, jitter, 7.21)
                                        for link in endpoint_links))
                else:
                    self.assertTrue(all(link.profile is None for link in links))

    def test_figure5_figure7_sources_resources_and_owned_plans(self):
        """All source pairs retain literal topology while private pins close real plans."""
        # Existing synthetic pins are only parser/planner fixtures, never native evidence.
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        import configparser
        from modules.benchmarks.image_classification import local_runtime, runtime
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        fast = json.loads((ROOT / 'projects/fastcontinuum-2023/cases.json').read_bytes())
        ccgrid = json.loads((ROOT / 'projects/ccgrid-2023/cases.json').read_bytes())
        cases = [row for row in fast['cases'] if row['figure'] == 5]
        self.assertEqual(len(cases), 9)
        baseline = _intent(json.loads(stock_case(1, 1).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                counterpart = next(row for row in ccgrid['cases']
                                   if row['case'] == case['case'].replace('r01-f05', 'r02-f07'))
                for key in ('source', 'current_source_SHA256', 'historical_source_SHA256',
                            'source_declarations', 'target'):
                    self.assertEqual(case[key], counterpart[key])
                source_ref = f"{fast['source_commit']}:{case['source']}"
                source = subprocess.check_output(['git', 'show', source_ref], cwd=ROOT)
                self.assertEqual(hashlib.sha256(source).hexdigest(),
                                 case['current_source_SHA256'])
                declarations = configparser.ConfigParser()
                declarations.read_string(source.decode('utf-8'))
                for section, values in case['source_declarations'].items():
                    for key, value in values.items():
                        self.assertEqual(declarations[section][key], value)
                experiment = yaml.safe_load((ROOT / 'projects/fastcontinuum-2023' /
                                             (case['case'] + '.yaml')).read_bytes())
                environment, software = copy.deepcopy(baseline[1:])
                for document, kind in ((environment, 'Environment'), (software, 'Software')):
                    document.update(schema_version=1, kind='Continuum' + kind)
                local = case.get('backend') == 'local_combined'
                edge = '-edge-' in case['case']
                environment['provider']['config'].update(
                    cpu_pin=True, guest_release='22.04', delete_on_exit=True, netperf=not local)
                modules = software['software']['modules']
                modules[-1]['assign_to'] = {'match': {'cluster': 'endpoint-1'}}
                if local:
                    software['software']['modules'] = [modules[-1]]
                else:
                    modules[0]['type'] = 'kubeedge' if edge else 'kubernetes'
                    modules[0]['assign_to'] = (
                        {'any_of': [{'tier': 'cloud'}, {'tier': 'edge'}]} if edge
                        else {'match': {'tier': 'cloud'}})
                experiment['use'] = {'environment': './environment.yaml',
                                     'software': './software.yaml'}
                config = experiment['benchmark']['config']
                pins = copy.deepcopy(baseline[0]['benchmark']['config']['image_pins'])
                config['image_pins'] = {'combined': pins['subscriber']} if local else pins
                self.assertEqual({key: config[key] for key in (
                    'frequency', 'duration', 'applications_per_worker',
                    'application_endpoint_cpu', 'application_endpoint_memory')}, {
                        'frequency': 5, 'duration': 300, 'applications_per_worker': 1,
                        'application_endpoint_cpu': 1, 'application_endpoint_memory': 1})
                self.assertEqual((config['application_worker_cpu'],
                                  config['application_worker_memory']),
                                 (1, 1) if local else (1.5, 1500 / 1024) if edge
                                 else (3.5, 3500 / 1024))
                self.assertEqual(experiment['run'], {
                    'targets': ['infrastructure', 'software', 'benchmark'],
                    'registry_refresh': 'missing'})
                self.assertEqual(experiment['infrastructure']['network'], {
                    'emulation': True, 'wireless_preset': '4g', 'overrides': {}})
                for cluster in experiment['infrastructure']['clusters']:
                    tier = cluster['tier']
                    vms = cluster['resources']['vms']
                    source_infra = case['source_declarations']['infrastructure']
                    self.assertEqual(vms['count'], int(source_infra[tier + '_nodes']))
                    self.assertEqual(vms['spec'], {
                        'cores': int(source_infra[tier + '_cores']),
                        'memory_gb': float(source_infra[tier + '_memory']),
                        'cpu_quota': float(source_infra[tier + '_quota'])})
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
                    self.assertFalse(prepared.experiment.infrastructure.network.endpoint_pairs)
                else:
                    _owner, controller, groups, images, _options = runtime._planned_groups(
                        prepared.experiment, prepared.plan)
                    endpoints = tuple(range(3, 3 + case['target']['publishers']))
                    self.assertEqual((controller, groups), (1, ((2, endpoints),)))
                    self.assertEqual(images['subscriber'].target_vm_ids, (2,))
                    self.assertEqual(images['publisher'].target_vm_ids, endpoints)
                    self.assertFalse(runtime._distributed_intent(prepared.experiment))


def fixture(directory, *, run_id="pilot-01", subscriber_first=False):
    """Use the real bundle writer and native extractor, with fake log bytes only."""
    directory.mkdir(mode=0o700)
    run = _result()
    run["run_id"] = run_id
    publisher = run["observed_images"][0]
    subscriber = dict(publisher, role="subscriber", vm_id=1)
    run["observed_images"].append(subscriber)
    run["resolved_inputs"] = {"frequency": 5, "duration": 2}
    run["counts"] = {"publisher.3.sent": 10, "publisher.3.received": 10,
                     "subscriber.processed": 10}
    run["placements"].append(dict(run["placements"][0], role="subscriber", vm_id=1))
    raw = {
        "publisher": b"".join(
            f"2026-01-01T00:00:{i:02d}Z Sending data (bytes): 100\n"
            f"2026-01-01T00:00:{i:02d}Z Preparation and preprocessing (ns): 5000000\n"
            f"2026-01-01T00:00:{i:02d}Z Latency (ns): 200000000\n".encode()
            for i in range(10)),
        "subscriber": b"".join(
            f"2026-01-01T00:00:{i:02d}Z [ForkPoolWorker-1] Latency (ns): 40000000\n"
            f"2026-01-01T00:00:{i:02d}Z [ForkPoolWorker-1] Processing (ns): 100000000\n"
            f"2026-01-01T00:00:{i:02d}Z [ForkPoolWorker-1] Queue wait (ns): 10000000\n".encode()
            for i in range(10)),
    }
    components = []
    artifacts = {}
    images = run['observed_images']
    if subscriber_first:
        images = sorted(images, key=lambda image: image['role'] != 'subscriber')
    for image in images:
        role = image["role"]
        path = role + ".stdout"
        (directory / path).write_bytes(raw[role])
        artifacts[path] = path
        components.append({"role": role, "vm_id": image["vm_id"], "image": image,
                           "container_id": "d" * 64, "artifact": path,
                           "raw": raw[role], "format": "docker"})
    samples, metadata, _ = measurements.extract(
        components, {"subscriber": 10, "publisher.3": 10}, configured_demand={
            "frequency_hz_per_publisher": 5, "duration_seconds": 2,
            "publisher_count": 1, "kind": "configured_nominal_demand_not_observed_offer_rate"})
    (directory / "samples.csv").write_bytes(samples)
    (directory / "measurement.json").write_text(json.dumps(metadata, sort_keys=subscriber_first),
                                               encoding="utf-8")
    artifacts.update({"samples.csv": "samples.csv", "measurement.json": "measurement.json"})
    result_bundle.write_result_bundle(directory, result=run,
                                      expected_artifact_roles=tuple(artifacts),
                                      artifact_paths=artifacts)
    return run, metadata


def http_fixture(directory, change=None):
    """Use lightweight protocol records and the real portable writer, with no image assets."""
    from modules.benchmarks.knative_image_classification import contract, measurements as http
    from tests.unit.test_knative_classification_measurements import records
    from tests.unit.test_knative_protocol import fixture as input_fixture
    token, publisher, cid = '1' * 32, 'endpoint1', 'd' * 64
    directory.mkdir(mode=0o700)
    rows = records()
    for row in rows:
        row['run_id'] = token
    source = input_fixture()
    route, host = rows[0]['route'], rows[0]['host_header']
    raw = '\n'.join(json.dumps(row) for row in rows).encode()
    measured = http.extract(raw, fixture=source, run_id=token, publisher_id=publisher,
                            count=2, frequency_hz=5, route=route, host_header=host)
    counts, metrics = http.combine({3: measured}, endpoint_ids=(3,), count=2,
                                   controller_elapsed_ns=1000000000)
    run = _result()
    run.update(run_id=token, procedure_id=contract.PROCEDURE, counts=counts, metrics=metrics,
               resolved_inputs={'backend': 'knative', 'asset_manifest_sha256': source.manifest_sha256,
                                'count': 2, 'frequency_hz': 5, 'application_worker_cpu': 1,
                                'application_worker_memory': 1, 'application_endpoint_cpu': 0.5,
                                'application_endpoint_memory': 0.5})
    run['placements'][0].update(guest_name=publisher, runtime_node=publisher)
    image = run['observed_images'][0]
    command = ['--route', route, '--host-header', host, '--run-id', token,
               '--publisher-id', publisher, '--count', '2', '--frequency-hz', '5']
    container = {'Id': cid, 'Name': f'/knative-publisher-{token}-3',
                 'Image': image['observed_image_id'],
                 'Config': {'Image': image['staged_ref'], 'Cmd': command,
                            'Labels': contract.labels(token)},
                 'HostConfig': {'NetworkMode': 'host', 'NanoCpus': 500000000,
                                'CpuQuota': 0, 'CpuPeriod': 0, 'Memory': 536870912},
                 'State': {'Running': False, 'Status': 'exited', 'ExitCode': 0, 'OOMKilled': False}}
    documents = {'measurements.json': {'publishers': {'3': measured},
                                      'controller_elapsed_ns': 1000000000},
                 'publishers.json': {'controller_elapsed_ns': 1000000000,
                    'controller_window': 'before first start through last observed completion; includes RPCs',
                    'start_policy': 'all prepared, then sequential controller-issued starts',
                    'participants': [{'vm_id': 3, 'publisher_id': publisher, 'container_id': cid}]},
                 'service.final.json': {'metadata': {'name': 'image-classification',
                    'namespace': 'continuum-' + token, 'labels': contract.labels(token)},
                    'status': {'url': 'http://' + host}},
                 'publisher-3.created.json': copy.deepcopy(container),
                 'publisher-3.final.json': copy.deepcopy(container)}
    streams = {'publisher-3.stdout': raw, 'publisher-3.stderr': b''}
    if change is not None:
        change(run, documents, streams)
    artifacts = {}
    for role, value in {**{key: json.dumps(value).encode() for key, value in documents.items()},
                        **streams}.items():
        (directory / role).write_bytes(value)
        artifacts[role] = role
    result_bundle.write_result_bundle(directory, result=run, expected_artifact_roles=tuple(artifacts),
                                      artifact_paths=artifacts)
    return source


def selection_fixture(root, analysis, *, flower=False, run_id="pilot-01",
                      case_id="r01-f05-cloud-ep1"):
    """Synthetic pinned inputs exercise admission; no actual producer/backend claim."""
    run, metadata = fixture(root / "bundle", run_id=run_id)
    case = next(c for c in analysis.catalog()["cases"] if c["case"] == case_id)
    protocol = {"case": case["case"], "source_sha256": case["current_source_SHA256"],
                "decisions": case["required_decisions"], "worker_processes": 4,
                "configured_demand": metadata["configured_demand"],
                "expected_component_counts": metadata["expected_component_counts"],
                **{key: run[key] for key in ("resolved_inputs", "placements", "observed_images")}}

    def receipt(name, value):
        raw = json.dumps(value).encode()
        (root / name).write_bytes(raw)
        return {"path": name, "sha256": hashlib.sha256(raw).hexdigest()}

    producers = {}
    assets = ROOT / "application/image_classification/src/assets"
    manifest_raw = (assets / "inputs.json").read_bytes() if flower else None
    manifest = json.loads(manifest_raw) if flower else {}
    if flower:
        (root / "asset-manifest.json").write_bytes(manifest_raw)
    for role in ("publisher", "subscriber"):
        names = ([f"src/images/ILSVRC2012_val_{i:08d}.JPEG" for i in range(1, 61)]
                 if role == "publisher" else ["src/model.tflite", "src/labels.txt"])
        names.append(f"src/{role}.py")
        files = {name: {"sha256": "e" * 64, "size": 1, "mode": "0644"} for name in names}
        expected = {"kind": "ContinuumClassificationBuildInputs", "schema_version": 1,
                    "role": role, "platform": "linux/amd64", "files": files,
                    "producer_git": {"revision": "f" * 40}}
        if flower:
            files.clear()
            files[f"src/{role}.py"] = {"sha256": "e" * 64, "size": 1, "mode": "0644"}
            files["src/classification-inputs.json"] = {
                "sha256": hashlib.sha256(manifest_raw).hexdigest(), "size": len(manifest_raw),
                "mode": "0644"}
            if role == "publisher":
                files.update({image["context_path"]: {"sha256": image["sha256"],
                    "size": image["bytes"], "mode": "0644"} for image in manifest["photos"]["images"]})
                notice = (assets / "flower60.NOTICE.txt").read_bytes()
                files["src/flower60.NOTICE.txt"] = {"sha256": hashlib.sha256(notice).hexdigest(),
                                                  "size": len(notice), "mode": "0644"}
            else:
                for source in manifest["model_labels"]["sources"]:
                    name = "model.tflite" if source["kind"] == "model" else "labels.txt"
                    files["src/" + name] = {"sha256": source["member_sha256"],
                                           "size": source["bytes"], "mode": "0644"}
            expected.update(input_set=manifest["input_set"],
                            asset_manifest_sha256=hashlib.sha256(manifest_raw).hexdigest())
        expected_ref = receipt(role + "-expected.json", expected)
        observed = {"kind": "ContinuumClassificationBuildObservation", "schema_version": 1,
                    "role": role, "expected_sha256": expected_ref["sha256"], "status": "observed",
                    "image": {key: run["observed_images"][0][key]
                              for key in ("manifest_digest", "config_digest")}}
        if flower:
            observed.update(input_set=expected["input_set"],
                            asset_manifest_sha256=expected["asset_manifest_sha256"])
        producers[role] = {"expected": expected_ref,
                           "observed": receipt(role + "-observed.json", observed),
                           "producer_revision": "f" * 40, "files": files}
        if flower:
            producers[role]["asset_manifest"] = {"path": "asset-manifest.json",
                                                  "sha256": expected["asset_manifest_sha256"]}
    result_sha = hashlib.sha256((root / "bundle/result.json").read_bytes()).hexdigest()
    evidence = {"run_id": run["run_id"], "result_sha256": result_sha,
                "lock_sha256": run["lock_sha256"], "protocol": protocol}
    chosen = {"protocol": protocol,
              "protocol_sha256": hashlib.sha256(json.dumps(
                  protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
              "repetitions": 1, "metrics": ["service_ms", "rtt_ms", "load_percent"],
              "runs": [{"directory": "bundle", "run_id": run["run_id"],
                        "result_sha256": result_sha, "evidence": receipt("evidence.json", evidence),
                        "producers": producers}]}
    return {"schema_version": 1, "cases": {case["case"]: chosen}}, chosen


def repin_producer(root, run, role, change, observed_change=None):
    """Rewrite synthetic raw receipts consistently so admission negatives reach their target."""
    reference = run["producers"][role]
    expected_path = root / reference["expected"]["path"]
    expected = json.loads(expected_path.read_bytes())
    change(expected)
    expected_path.write_text(json.dumps(expected))
    reference["expected"]["sha256"] = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    reference["files"] = expected["files"]
    observed_path = root / reference["observed"]["path"]
    observed = json.loads(observed_path.read_bytes())
    observed["expected_sha256"] = reference["expected"]["sha256"]
    if observed_change:
        observed_change(observed)
    observed_path.write_text(json.dumps(observed))
    reference["observed"]["sha256"] = hashlib.sha256(observed_path.read_bytes()).hexdigest()


def http_producer_fixture(root, analysis):
    """Reuse lightweight licensed-input metadata, changing only the fixed HTTP recipe roles."""
    _selection, chosen = selection_fixture(root, analysis, flower=True)
    run = chosen['runs'][0]
    prefix = 'src/application/image_classification/src/'
    for role, build_role, component in (
        ('publisher', 'http_publisher', 'knative_publisher.py'),
        ('subscriber', 'function', 'knative_function.py'),
    ):
        def change(expected, original=role, selected=build_role, program=component):
            expected['role'] = selected
            files = expected['files']
            files[prefix + program] = files.pop('src/' + original + '.py')
            files[prefix + 'knative_protocol.py'] = {'sha256': 'd' * 64, 'size': 1, 'mode': '0644'}
        repin_producer(root, run, role, change,
                       lambda observed, selected=build_role: observed.update(role=selected))
    run['producers']['function'] = run['producers'].pop('subscriber')
    images = copy.deepcopy(chosen['protocol']['observed_images'])
    for image in images:
        if image['role'] == 'subscriber':
            image['role'] = 'function'
    function = next(image for image in images if image['role'] == 'function')
    images.extend(dict(function, role=role) for role in ('queue-proxy', 'pause'))
    return run, images


def combined_producer_fixture(root, analysis):
    """Use only licensed-input fingerprints; no JPEGs or model bytes enter tests."""
    _selection, chosen = selection_fixture(root, analysis, flower=True)
    run = chosen['runs'][0]
    subscriber = json.loads((root / run['producers']['subscriber']['expected']['path']).read_bytes())
    policy = json.loads((root / 'asset-manifest.json').read_bytes())
    def combine(expected):
        expected['role'] = 'combined'
        files = expected['files']
        program = files.pop('src/publisher.py')
        files.update(subscriber['files'])
        del files['src/subscriber.py']
        files['src/combined.py'] = program
        for notice in policy['model_labels']['notice_binding']['files']:
            files['src/notices/' + notice['path']] = {
                'sha256': notice['sha256'], 'size': notice['bytes'], 'mode': '0644'}
    repin_producer(root, run, 'publisher', combine,
                  lambda observed: observed.update(role='combined'))
    run['producers'] = {'combined': run['producers']['publisher']}
    image = dict(chosen['protocol']['observed_images'][0], role='combined')
    return run, [image]


def local_selection_fixture(root, analysis, *, case_id='r01-f05-endpoint-local',
                            pin=True, emulation=True, memory=1.0, quota=0.5, token='b' * 32):
    """Create a real owned lifecycle bundle over fake transport, without host or binary inputs."""
    # Reuse the existing transport fixtures without coupling collection-time module imports.
    # pylint: disable=too-many-locals,import-outside-toplevel
    from modules.benchmarks.image_classification import paired_runtime, runtime, local_measurements
    from tests.unit import test_paired_image_classification as paired_fixture
    from tests.unit.test_local_image_classification import LocalDockerTranscript
    run, _images = combined_producer_fixture(root, load_project('fastcontinuum-2023'))
    prepared = paired_fixture.prepared_pair(local=True)
    documents = _intent(json.loads(prepared.serialized)['payload']['settings'])
    experiment, environment, _software = documents
    for value, kind in zip(documents, ('Experiment', 'Environment', 'Software')):
        value.update(schema_version=1, kind='Continuum' + kind)
    experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
    environment['provider']['config'].update(cpu_pin=pin, guest_release='22.04', netperf=False)
    experiment['infrastructure']['network']['emulation'] = emulation
    experiment['infrastructure']['clusters'][0]['resources']['vms']['spec'].update(
        memory_gb=memory, cpu_quota=quota)
    config = experiment['benchmark']['config']
    config.update(application_endpoint_cpu=quota, application_endpoint_memory=quota)
    for name, value in zip(('experiment', 'environment', 'software'), documents):
        (root / (name + '.yaml')).write_text(yaml.safe_dump(value), encoding='utf-8')
    prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
    deployment, staged, forwards = paired_fixture.deployment_inputs(prepared)
    deployment.guest_release = '22.04'
    directory = root / token
    directory.mkdir(mode=0o700)
    transcript = LocalDockerTranscript(staged)
    with mock.patch.object(paired_runtime, 'capture', side_effect=transcript.capture):
        evidence = runtime.run_benchmark(prepared.experiment, prepared.plan, deployment,
                                         None, staged, forwards, directory)
    (directory / 'experiment_lock.json').write_bytes(prepared.serialized)
    completion = SimpleNamespace(run_id=str(UUID(token)), directory=directory,
        lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(), phase_completed='benchmark',
        benchmark=evidence, cleanup='verified', primary_failure=None, teardown_failure=None)
    runtime.finalize_result(completion)
    result, _metadata, _rows = local_measurements.read_measurements(directory)
    image, = result['observed_images']
    repin_producer(root, run, 'combined', lambda _expected: None,
        lambda observed: observed.update(image={key:image[key] for key in
                                                ('manifest_digest', 'config_digest')}))
    case = next(value for value in analysis.catalog()['cases'] if value['case'] == case_id)
    policy = {'vm_cores':1, 'vm_memory_gib':memory, 'vm_cpu_quota':quota,
              'application_cpu_millicores':int(quota * 1000),
              'application_memory_bytes':int(quota * 2**30), 'cpu_pin':pin,
              'guest_release':'22.04', 'network_emulation':emulation, 'wireless_preset':'4g',
              'netperf':False, 'frequency_hz':5, 'duration_seconds':12}
    protocol = {'case':case_id, 'source_sha256':case['current_source_SHA256'],
                'decisions':case['required_decisions'], 'local_policy':policy,
                **{key:result[key] for key in ('resolved_inputs', 'placements', 'observed_images')}}
    raw = (directory / 'result.json').read_bytes()
    pinned_result = hashlib.sha256(raw).hexdigest()
    bound = {'run_id':result['run_id'], 'result_sha256':pinned_result,
             'lock_sha256':result['lock_sha256'], 'protocol':protocol}
    evidence_raw = json.dumps(bound).encode()
    (root / 'evidence.json').write_bytes(evidence_raw)
    selected = {'run_id':result['run_id'], 'directory':token, 'result_sha256':pinned_result,
                'producers':run['producers'],
                'evidence':{'path':'evidence.json',
                            'sha256':hashlib.sha256(evidence_raw).hexdigest()}}
    chosen = {'protocol':protocol, 'protocol_sha256':hashlib.sha256(json.dumps(
                  protocol,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
              'repetitions':1, 'metrics':['local_processing_ms','local_latency_ms'],
              'runs':[selected]}
    return {'schema_version':1, 'cases':{case_id:chosen}}, chosen, directory


def prefix_run(run, prefix):
    """Keep independent synthetic runs in distinct contained subdirectories."""
    result = copy.deepcopy(run)
    result["directory"] = prefix + "/" + result["directory"]
    result["evidence"]["path"] = prefix + "/" + result["evidence"]["path"]
    for reference in result["producers"].values():
        for key in ("expected", "observed", "asset_manifest"):
            if key in reference:
                reference[key]["path"] = prefix + "/" + reference[key]["path"]
    return result


class FastcontinuumAnalysisTests(unittest.TestCase):
    """Check catalog, mathematical definitions, native integrity and refusal gates."""

    def test_native_csv_block_order_survives_canonical_metadata_sorting(self):
        """Legacy runtime emits subscriber first while canonical JSON sorts publishers first."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'bundle'
            fixture(root, subscriber_first=True)
            stored = json.loads((root / 'measurement.json').read_bytes())
            self.assertEqual(list(stored['components']), ['publisher.3', 'subscriber'])
            _result, _metadata, rows = self.analysis.read_measurements(root)
            self.assertEqual(rows[0]['component'], 'subscriber')
            self.assertEqual(len(rows), 60)

    def setUp(self):
        self.analysis = load_project("fastcontinuum-2023")

    def test_combined_producer_binds_both_asset_families_and_all_notices(self):
        """One combined producer must carry sixty photos, two model inputs and seven notices."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, images = combined_producer_fixture(root, self.analysis)
            result = self.analysis.producer_binding(root, run['producers'], images)
            combined = result['producers']['combined']
            self.assertEqual(len(combined['data']), 62)
            self.assertEqual(len(combined['notices']), 7)
            self.assertEqual(combined['program']['sha256'], 'e' * 64)
            self.assertEqual(result['input_set'],
                             'tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1')

    def test_combined_coherent_receipt_substitutions_are_rejected(self):
        """Rehashing receipts cannot bypass pinned photos, model, notices or selected source."""
        assets = ROOT / 'application/image_classification/src/assets'
        policy = json.loads((assets / 'inputs.json').read_bytes())
        photo = policy['photos']['images'][0]['context_path']
        changes = [
            lambda value: value.pop('input_set'),
            lambda value: value['files'].pop('src/combined.py'),
            lambda value: value['files']['src/combined.py'].update(sha256='g' * 64),
            lambda value: value['files'].pop('src/model.tflite'),
            lambda value: value['files']['src/model.tflite'].update(sha256='a' * 64),
            lambda value: value['files']['src/labels.txt'].update(sha256='a' * 64),
            lambda value: value['files'].pop(photo),
            lambda value: value['files'][photo].update(sha256='a' * 64),
            lambda value: value['files'].pop('src/flower60.NOTICE.txt'),
            lambda value: value['producer_git'].update(revision='0' * 40),
        ]
        for notice in policy['model_labels']['notice_binding']['files']:
            path = 'src/notices/' + notice['path']
            changes.extend((lambda value, name=path: value['files'].pop(name),
                            lambda value, name=path: value['files'][name].update(sha256='a' * 64)))
        with tempfile.TemporaryDirectory() as temporary:
            for index, change in enumerate(changes):
                with self.subTest(index=index):
                    root = Path(temporary) / str(index)
                    root.mkdir()
                    run, images = combined_producer_fixture(root, self.analysis)
                    repin_producer(root, run, 'combined', change)
                    with self.assertRaises(ValueError):
                        self.analysis.producer_binding(root, run['producers'], images)

    def test_combined_rejects_mixed_duplicate_and_wrong_observed_images(self):
        """The separate local producer family contains exactly one matching native image."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, images = combined_producer_fixture(root, self.analysis)
            for extra in ('publisher', 'subscriber', 'function', 'queue-proxy', 'combined'):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    self.analysis.producer_binding(root, run['producers'],
                                                   [*images, dict(images[0], role=extra)])
            repin_producer(root, run, 'combined', lambda _value: None,
                           lambda value: value['image'].update(config_digest='sha256:' + 'a' * 64))
            with self.assertRaises(ValueError):
                self.analysis.producer_binding(root, run['producers'], images)

    def test_local_case_report_replays_exact_native_data_and_keeps_physical_gate(self):
        """The actual CLI path admits local numbers without qualifying the paper case."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen, directory = local_selection_fixture(root, self.analysis)
            moved = root / 'moved'
            shutil.move(directory, moved)
            chosen['runs'][0]['directory'] = moved.name
            report = self.analysis.analyze(selection, root)
            record = next(row for row in report['cases'] if row['case'] in selection['cases'])
            self.assertTrue(record.get('observations_complete'), record['reasons'])
            self.assertEqual(record['status'], 'incomplete')
            self.assertEqual(record['measurement_family'], 'local_combined')
            self.assertEqual(set(record['metrics']), {'local_processing_ms','local_latency_ms'})
            self.assertEqual(record['protocol'], chosen['protocol'])
            run_id = chosen['runs'][0]['run_id']
            self.assertEqual(record['run_metrics'][run_id]['local_latency_ms'], 0.0001)
            for summary in record['metrics'].values():
                self.assertEqual(summary['mean'], 0.0001)
                self.assertIsNone(summary['std_ddof0'])
            self.assertIn('whole_case_backend_and_effective_policy_qualification_held',
                          record['reasons'])
            (root / 'selection.json').write_text(json.dumps(selection), encoding='utf-8')
            self.assertEqual(self.analysis.main([str(root / 'selection.json'),
                                                 str(root / 'report.json')]), 2)

    def test_local_source_policy_differences_cannot_inherit_development_acceptance(self):
        """The f05 source requires pinning, emulation and its exact VM budget."""
        changes = ({'pin':False}, {'emulation':False}, {'memory':2.0}, {'quota':1.0})
        with tempfile.TemporaryDirectory() as temporary:
            for index, options in enumerate(changes):
                with self.subTest(options=options):
                    root = Path(temporary) / str(index)
                    root.mkdir()
                    selected, _chosen, _directory = local_selection_fixture(
                        root, self.analysis, **options)
                    report = self.analysis.analyze(selected, root)
                    record = next(row for row in report['cases'] if row['case'] in selected['cases'])
                    self.assertFalse(record.get('observations_complete', False))
                    self.assertTrue(any('source' in reason for reason in record['reasons']),
                                    record['reasons'])

    def test_ccgrid_local_cases_use_actual_cli_and_explicit_omitted_memory(self):
        """All three local cases retain held physical gates, including full-quota normalization."""
        analysis = load_project('ccgrid-2023')
        cases = (('r02-f07-endpoint-local',True,0.5,1.0),
                 ('r02-f08-local',False,0.5,2.0),
                 ('r02-f08-local-normalize',False,1.0,2.0))
        with tempfile.TemporaryDirectory() as temporary:
            for index,(case,emulation,quota,memory) in enumerate(cases):
                with self.subTest(case=case):
                    root = Path(temporary) / str(index)
                    root.mkdir()
                    selection,_chosen,_directory = local_selection_fixture(root,analysis,
                        case_id=case,emulation=emulation,quota=quota,memory=memory)
                    (root / 'selection.json').write_text(json.dumps(selection),encoding='utf-8')
                    with mock.patch.object(sys,'argv',['analysis.py',str(root/'selection.json'),
                                                       str(root/'report.json')]), \
                         self.assertRaises(SystemExit) as stopped:
                        runpy.run_path(str(ROOT/'projects/ccgrid-2023/analysis.py'),run_name='__main__')
                    self.assertEqual(stopped.exception.code,2)
                    record = next(row for row in json.loads((root/'report.json').read_bytes())
                                  ['cases'] if row['case']==case)
                    self.assertTrue(record.get('observations_complete'),record['reasons'])
                    self.assertEqual(record['status'],'incomplete')

    def test_local_coherent_native_policy_tampering_rejects_before_metrics(self):
        """Rehashing a successful bundle cannot hide wrong command, ownership or native policy."""
        changes = (
            ('combined.created.json',lambda value:value['Config'].update(Cmd=['sh'])),
            ('combined.created.json',lambda value:value['Config']['Labels'].update(
                {'continuum.io/run':'foreign'})),
            ('combined.created.json',lambda value:value['Config']['Env'].append('DURATION=999')),
            ('combined.inspect.json',lambda value:value['HostConfig'].update(NetworkMode='host')),
            ('combined.inspect.json',lambda value:value['HostConfig'].update(Memory=1)),
            ('combined.inspect.json',lambda value:value['State'].update(ExitCode=2)),
            ('combined.inspect.json',lambda value:value['State'].update(ExitCode=False)),
            ('combined.inspect.json',lambda value:value['State'].update(OOMKilled=True)),
            ('combined.inspect.json',lambda value:value.update(RestartCount=1)),
            ('combined.image.json',lambda value:value[0].update(RepoDigests=['foreign'])),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for index,(role,change) in enumerate(changes):
                with self.subTest(role=role,index=index):
                    root = Path(temporary)/str(index)
                    root.mkdir()
                    selection,chosen,directory = local_selection_fixture(root,self.analysis)
                    result_path = directory/'result.json'
                    result = json.loads(result_path.read_bytes())
                    binding = result['artifacts'][role]
                    target = directory/binding['path']
                    value = json.loads(target.read_bytes())
                    change(value)
                    raw = json.dumps(value).encode()
                    target.write_bytes(raw)
                    binding.update(size=len(raw),sha256='sha256:'+hashlib.sha256(raw).hexdigest())
                    result_path.write_text(json.dumps(result),encoding='utf-8')
                    selected = chosen['runs'][0]
                    selected['result_sha256'] = hashlib.sha256(result_path.read_bytes()).hexdigest()
                    evidence = json.loads((root/'evidence.json').read_bytes())
                    evidence['result_sha256'] = selected['result_sha256']
                    (root/'evidence.json').write_text(json.dumps(evidence),encoding='utf-8')
                    selected['evidence']['sha256'] = hashlib.sha256((root/'evidence.json')
                                                                  .read_bytes()).hexdigest()
                    report = self.analysis.analyze(selection,root)
                    record = next(row for row in report['cases'] if row['case'] in selection['cases'])
                    self.assertFalse(record.get('observations_complete',False),record)
                    self.assertFalse(record['metrics'])

    def test_local_missing_policy_unknown_metrics_duplicate_runs_and_bad_producer_reject(self):
        """The normal selection path enforces its declared family, independent runs and inputs."""
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            selection,chosen,_directory=local_selection_fixture(root,self.analysis)
            variants=[]
            missing=copy.deepcopy(selection)
            record=next(iter(missing['cases'].values()))
            del record['protocol']['local_policy']
            record['protocol_sha256']=hashlib.sha256(json.dumps(record['protocol'],sort_keys=True,
                separators=(',',':')).encode()).hexdigest()
            evidence=json.loads((root/'evidence.json').read_bytes())
            evidence['protocol']=record['protocol']
            raw=json.dumps(evidence).encode()
            (root/'evidence-missing-policy.json').write_bytes(raw)
            record['runs'][0]['evidence']={'path':'evidence-missing-policy.json',
                                          'sha256':hashlib.sha256(raw).hexdigest()}
            variants.append(missing)
            mixed=copy.deepcopy(selection)
            next(iter(mixed['cases'].values()))['metrics'].append('rtt_ms')
            variants.append(mixed)
            duplicate=copy.deepcopy(selection)
            record=next(iter(duplicate['cases'].values()))
            record['repetitions']=2
            record['runs']*=2
            variants.append(duplicate)
            for variant in variants:
                report=self.analysis.analyze(variant,root)
                row=next(row for row in report['cases'] if row['case'] in variant['cases'])
                self.assertFalse(row.get('observations_complete',False))
            repin_producer(root,chosen['runs'][0],'combined',
                lambda expected:expected['files']['src/model.tflite'].update(sha256='a'*64))
            report=self.analysis.analyze(selection,root)
            row=next(row for row in report['cases'] if row['case'] in selection['cases'])
            self.assertFalse(row.get('observations_complete',False))
            self.assertTrue(any('model/label fingerprint' in reason for reason in row['reasons']),
                            row['reasons'])

    def test_local_independent_equal_runs_and_other_measurement_family_stay_separate(self):
        """Equal observations remain separate repetitions and local/MQTT cohorts never pool."""
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            runs=[]
            chosen=None
            for prefix,token in (('first','b'*32),('second','c'*32)):
                child=root/prefix
                child.mkdir()
                _selection,current,_directory=local_selection_fixture(child,self.analysis,token=token)
                chosen=chosen or current
                self.assertEqual(current['protocol'],chosen['protocol'])
                runs.append(prefix_run(current['runs'][0],prefix))
            chosen.update(repetitions=2,runs=runs)
            selection={'schema_version':1,'cases':{'r01-f05-endpoint-local':chosen}}
            child=root/'mqtt'
            child.mkdir()
            _mqtt,mqtt=selection_fixture(child,self.analysis,flower=False)
            mqtt['runs']=[prefix_run(mqtt['runs'][0],'mqtt')]
            selection['cases']['r01-f05-cloud-ep1']=mqtt
            report=self.analysis.analyze(selection,root)
            local=next(row for row in report['cases'] if row['case']=='r01-f05-endpoint-local')
            self.assertTrue(local.get('observations_complete'),local['reasons'])
            self.assertEqual(local['metrics']['local_processing_ms']['runs'],2)
            self.assertEqual(local['metrics']['local_processing_ms']['std_ddof0'],0)
            self.assertEqual(set(report['input_cohorts']),{'mqtt','local_combined'})
            self.assertIsNone(report['input_cohort'])

    def test_http_producers_bind_fixed_recipes_and_exclude_backend_images(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, images = http_producer_fixture(root, self.analysis)
            result = self.analysis.producer_binding(root, run['producers'], images)
            self.assertEqual(set(result['producers']), {'function', 'publisher'})
            self.assertEqual(result['input_set'],
                             'tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1')
            self.assertEqual(result['producers']['function']['protocol']['sha256'], 'd' * 64)
            self.assertEqual(len(result['producers']['publisher']['data']), 60)

    def test_http_producer_substitutions_cannot_hide_behind_rehashed_receipts(self):
        prefix = 'src/application/image_classification/src/'
        changes = (
            lambda value: value.update(role='subscriber'),
            lambda value: value.pop('input_set'),
            lambda value: value['files'].pop(prefix + 'knative_function.py'),
            lambda value: value['files'].pop(prefix + 'knative_protocol.py'),
            lambda value: value['files']['src/model.tflite'].update(sha256='a' * 64),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for index, change in enumerate(changes):
                with self.subTest(index=index):
                    root = Path(temporary) / str(index)
                    root.mkdir()
                    run, images = http_producer_fixture(root, self.analysis)
                    repin_producer(root, run, 'function', change)
                    with self.assertRaises(ValueError):
                        self.analysis.producer_binding(root, run['producers'], images)
            for extra in ('subscriber', 'unknown-provider'):
                root = Path(temporary) / extra
                root.mkdir()
                run, images = http_producer_fixture(root, self.analysis)
                images.append(dict(images[0], role=extra))
                with self.assertRaises(ValueError):
                    self.analysis.producer_binding(root, run['producers'], images)

    def test_http_reader_reextracts_native_intervals_without_image_assets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'run'
            source = http_fixture(root)
            with mock.patch.object(self.analysis.http_protocol, 'load_fixture', return_value=source):
                result, measured = self.analysis.read_knative_measurements(root)
            self.assertEqual(result['counts']['matched'], 2)
            self.assertEqual(measured['publishers']['3']['round_trip_ns'], [1000, 1000])
            self.assertEqual(measured['publishers']['3']['service_duration_ns'], [5, 5])
            self.assertEqual(measured['controller_elapsed_ns'], 1000000000)

    def test_http_reader_rejects_wrong_native_bindings_and_stored_summaries(self):
        changes = (
            lambda run, docs, streams: run.update(procedure_id='classify-images'),
            lambda run, docs, streams: run['deployment_teardown'].update(status='failed'),
            lambda run, docs, streams: docs['publishers.json']['participants'][0].update(vm_id=4),
            lambda run, docs, streams: docs['publisher-3.final.json'].update(Id='e' * 64),
            lambda run, docs, streams: docs['publisher-3.final.json']['State'].update(ExitCode=1),
            lambda run, docs, streams: docs['publisher-3.created.json']['Config'].update(Cmd=[]),
            lambda run, docs, streams: docs['publisher-3.final.json']['HostConfig'].update(Memory=1),
            lambda run, docs, streams: docs['service.final.json']['status'].update(url='http://other.test'),
            lambda run, docs, streams: docs['measurements.json']['publishers']['3'].update(matched=1),
            lambda run, docs, streams: docs['publishers.json'].update(controller_elapsed_ns=2),
            lambda run, docs, streams: streams.update({'publisher-3.stderr': b'failed'}),
            lambda run, docs, streams: streams.update({'publisher-3.stdout': b'{}\n'}),
            lambda run, docs, streams: run['metrics'].update(round_trip_ns_mean=999),
            lambda run, docs, streams: run['observed_images'][0].update(role='function'),
            lambda run, docs, streams: docs['service.final.json']['metadata'].update(namespace='wrong'),
            lambda run, docs, streams: run['resolved_inputs'].update(frequency_hz=True),
            lambda run, docs, streams: streams.pop('publisher-3.stdout'),
            lambda run, docs, streams: docs.pop('publisher-3.created.json'),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for index, change in enumerate(changes):
                with self.subTest(index=index):
                    root = Path(temporary) / str(index)
                    source = http_fixture(root, change)
                    with mock.patch.object(self.analysis.http_protocol, 'load_fixture',
                                           return_value=source), self.assertRaises(ValueError):
                        self.analysis.read_knative_measurements(root)

    def test_actual_fast_main_admits_changed_flower_inputs_from_moved_raw_receipts(self):
        with tempfile.TemporaryDirectory() as temporary:
            original = Path(temporary) / "original"
            original.mkdir()
            selection, _chosen = selection_fixture(original, self.analysis, flower=True)
            (original / "selection.json").write_text(json.dumps(selection))
            moved = Path(temporary) / "moved"
            original.rename(moved)
            output = moved / "report.json"
            self.assertEqual(self.analysis.main([str(moved / "selection.json"), str(output)]), 2)
            report = json.loads(output.read_bytes())
            selected = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertTrue(selected.get("observations_complete"), selected["reasons"])
            self.assertEqual(selected.get("input_identity", {}).get("input_set"),
                             "tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1")
            self.assertEqual(selected["status"], "incomplete")
            self.assertIn("qualification_held", selected["reasons"][0])

    def test_historical_inventory_has_exact_sixty_photos_and_explicit_old_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            raw = (root / "publisher-expected.json").read_bytes()
            report = self.analysis.analyze(selection, root)
            record = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertEqual(record.get("input_identity", {}).get("input_set"),
                             "historical-imagenet60-unversioned")
            self.assertEqual((root / "publisher-expected.json").read_bytes(), raw)
            repin_producer(root, chosen["runs"][0], "publisher", lambda value: value["files"].update({
                "src/images/extra.JPEG": {"sha256": "e" * 64, "size": 1, "mode": "0644"}}))
            report = self.analysis.analyze(selection, root)
            record = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertFalse(record.get("observations_complete", False))
            self.assertFalse(record["metrics"])

    def test_actual_ccgrid_cli_delegates_flower_binding_and_preserves_held_cases(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ccgrid = load_project("ccgrid-2023")
            selection, _chosen = selection_fixture(root, ccgrid, flower=True,
                                                   case_id="r02-f07-cloud-ep1")
            source, output = root / "selection.json", root / "report.json"
            source.write_text(json.dumps(selection))
            script = ROOT / "projects/ccgrid-2023/analysis.py"
            with mock.patch.object(sys, "argv", [str(script), str(source), str(output)]):
                with self.assertRaises(SystemExit) as completed:
                    runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(completed.exception.code, 2)
            report = json.loads(output.read_bytes())
            self.assertEqual(len(report["cases"]), 17)
            selected = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertTrue(selected["observations_complete"])
            self.assertEqual(selected["input_identity"], report["input_cohort"])
            self.assertIn("flower60", selected["input_identity"]["input_set"])
            self.assertEqual(selected["status"], "incomplete")

    def test_rehashed_flower_producer_and_raw_manifest_changes_fail_before_metrics(self):
        changes = {
            "input_set": ("publisher", lambda e: e.update(input_set="invented")),
            "photo_hash": ("publisher", lambda e: e["files"][
                "src/images/flower_daisy_01.JPEG"].update(sha256="0" * 64)),
            "photo_size": ("publisher", lambda e: e["files"][
                "src/images/flower_daisy_01.JPEG"].update(size=1)),
            "photo_extra": ("publisher", lambda e: e["files"].update({
                "src/images/extra.JPEG": {"sha256": "e" * 64, "size": 1, "mode": "0644"}})),
            "photo_missing": ("publisher", lambda e: e["files"].pop("src/images/flower_daisy_01.JPEG")),
            "manifest_size": ("publisher", lambda e: e["files"][
                "src/classification-inputs.json"].update(size=1)),
            "notice": ("publisher", lambda e: e["files"]["src/flower60.NOTICE.txt"].update(sha256="0"*64)),
            "model": ("subscriber", lambda e: e["files"]["src/model.tflite"].update(sha256="0"*64)),
            "labels": ("subscriber", lambda e: e["files"]["src/labels.txt"].update(size=1)),
            "manifest_identity": ("subscriber", lambda e: e.update(asset_manifest_sha256="0"*64)),
        }
        for name, (role, change) in changes.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection, chosen = selection_fixture(root, self.analysis, flower=True)
                repin_producer(root, chosen["runs"][0], role, change)
                record = next(c for c in self.analysis.analyze(selection, root)["cases"]
                              if c["case"] in selection["cases"])
                self.assertFalse(record.get("observations_complete", False), name)
                self.assertFalse(record["metrics"])
        for scenario in ("missing_reference", "missing_raw", "raw_changed", "raw_enlarged",
                         "wrong_observation"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection, chosen = selection_fixture(root, self.analysis, flower=True)
                run = chosen["runs"][0]
                if scenario == "missing_reference":
                    run["producers"]["publisher"].pop("asset_manifest")
                elif scenario == "missing_raw":
                    (root / "asset-manifest.json").unlink()
                elif scenario.startswith("raw"):
                    path = root / "asset-manifest.json"
                    path.write_bytes(path.read_bytes() + (b" " * 100 if scenario == "raw_enlarged" else b"\n"))
                    for reference in run["producers"].values():
                        reference["asset_manifest"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                else:
                    repin_producer(root, run, "publisher", lambda _e: None,
                                   lambda value: value.update(input_set="historical-unversioned"))
                record = next(c for c in self.analysis.analyze(selection, root)["cases"]
                              if c["case"] in selection["cases"])
                self.assertFalse(record.get("observations_complete", False))
                self.assertFalse(record["metrics"])

    def test_duplicate_raw_manifest_reference_is_rejected_by_normal_selection_parser(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, _chosen = selection_fixture(root, self.analysis, flower=True)
            source, output = root / "selection.json", root / "report.json"
            raw = json.dumps(selection).replace('"asset_manifest": {',
                '"asset_manifest": {}, "asset_manifest": {', 1)
            source.write_text(raw)
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                self.analysis.main([str(source), str(output)])
            self.assertFalse(output.exists())

    def test_legacy_unknown_and_retroactively_relabelled_inputs_are_not_flower(self):
        for marker in (None, "invented", "tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection, chosen = selection_fixture(root, self.analysis)
                repin_producer(root, chosen["runs"][0], "publisher",
                               lambda expected: expected.update(input_set=marker),
                               lambda observed: observed.update(input_set=marker))
                record = next(c for c in self.analysis.analyze(selection, root)["cases"]
                              if c["case"] in selection["cases"])
                self.assertFalse(record.get("observations_complete", False))
                self.assertFalse(record["metrics"])

    def test_mixed_repetition_photo_model_and_program_vectors_withhold_all_metrics(self):
        for name, role, field in (("photo", "publisher", "src/images/ILSVRC2012_val_00000001.JPEG"),
                                  ("model", "subscriber", "src/model.tflite"),
                                  ("program", "publisher", "src/publisher.py")):
            with self.subTest(vector=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for directory in (root / "a", root / "b"):
                    directory.mkdir()
                selection, chosen = selection_fixture(root / "a", self.analysis, run_id="one")
                _other, second = selection_fixture(root / "b", self.analysis, run_id="two")
                repin_producer(root / "b", second["runs"][0], role,
                               lambda value: value["files"][field].update(sha256="f"*64))
                chosen["runs"] = [prefix_run(chosen["runs"][0], "a"), prefix_run(second["runs"][0], "b")]
                chosen["repetitions"] = 2
                report = self.analysis.analyze(selection, root)
                record = next(c for c in report["cases"] if c["case"] in selection["cases"])
                self.assertFalse(record["metrics"])
                self.assertFalse(record.get("observations_complete", False))
                self.assertIn("incompatible_workload_input_cohort", record["reasons"])
                self.assertEqual(set(record["input_identities"]), {"one", "two"})

    def test_mixed_case_cohorts_clear_every_selected_comparison_before_main_publishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for directory in (root / "a", root / "b"):
                directory.mkdir()
            selection, first = selection_fixture(root / "a", self.analysis, run_id="one")
            second_selection, second = selection_fixture(root / "b", self.analysis, flower=True,
                run_id="two", case_id="r01-f05-edge-ep1")
            first["runs"] = [prefix_run(first["runs"][0], "a")]
            second["runs"] = [prefix_run(second["runs"][0], "b")]
            selection["cases"].update(second_selection["cases"])
            source, output = root / "selection.json", root / "report.json"
            source.write_text(json.dumps(selection))
            self.assertEqual(self.analysis.main([str(source), str(output)]), 2)
            report = json.loads(output.read_bytes())
            self.assertEqual(report["input_cohort"]["status"], "incompatible")
            selected = [c for c in report["cases"] if c["case"] in selection["cases"]]
            self.assertEqual(len(selected), 2)
            for record in selected:
                self.assertEqual(record["status"], "incomplete")
                self.assertFalse(record["metrics"])
                self.assertIn("incompatible_workload_input_cohort", record["reasons"])
                self.assertTrue(record["native_series"])

    def test_mixed_producer_generations_cannot_form_a_run_input_cohort(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for directory in (root / "old", root / "new"):
                directory.mkdir()
            selection, chosen = selection_fixture(root / "old", self.analysis)
            _new_selection, new = selection_fixture(root / "new", self.analysis, flower=True)
            old_run = prefix_run(chosen["runs"][0], "old")
            new_run = prefix_run(new["runs"][0], "new")
            old_run["producers"]["subscriber"] = new_run["producers"]["subscriber"]
            chosen["runs"] = [old_run]
            report = self.analysis.analyze(selection, root)
            record = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertEqual(report["input_cohort"]["status"], "incompatible")
            self.assertFalse(record["metrics"])
            self.assertIn("incompatible_workload_input_cohort", record["reasons"])

    def test_exact_catalog_includes_selected_knative_grid(self):
        """Every catalog source matches actual retained bytes."""
        catalog = self.analysis.catalog()
        self.assertEqual(len(catalog["cases"]), 80)
        self.assertEqual({f: sum(c["figure"] == f for c in catalog["cases"])
                          for f in (4, 5, 6, 7)}, {4: 4, 5: 9, 6: 55, 7: 12})
        for case in catalog["cases"]:
            if case["figure"] in (5, 7):
                source_ref = f"{catalog['source_commit']}:{case['source']}"
                source = subprocess.check_output(["git", "show", source_ref], cwd=ROOT)
                self.assertEqual(case["historical_source_SHA256"], case["current_source_SHA256"])
            else:
                source = (ROOT / case["source"]).read_bytes()
            self.assertEqual(hashlib.sha256(source).hexdigest(), case["current_source_SHA256"])
            self.assertFalse(case["runtime_ready"])

        cells = [case for case in catalog['cases'] if case['figure'] == 7]
        self.assertEqual({case['case'] for case in cells}, {
            f'r01-f07-knative-ep{endpoints}-cpu{cpu}'
            for endpoints in (1, 2, 4, 8) for cpu in (2, 4, 8)})
        for case in cells:
            target, declarations = case['target'], case['source_declarations']
            self.assertEqual(target['worker_memory_gib'], target['worker_vcpus'])
            self.assertEqual(target['historical_vm_memory_gib'], target['worker_vcpus'] + 2)
            self.assertEqual(declarations['execution_model']['model'], 'openfaas')
            self.assertEqual(case['backend'], 'knative')
            self.assertEqual(case['selected_protocol']['fresh_deployments_per_cell'], 1)
            self.assertEqual(case['selected_protocol']['requests_per_endpoint'], 150)
            self.assertEqual(case['selected_protocol']['max_in_flight_per_endpoint'], 1)
            self.assertEqual(case['selected_protocol']['offered_hz_per_endpoint'], 5)
            self.assertEqual(target['function_cpu'], 1)
            self.assertEqual(target['function_memory_gib'], 1)

    def test_knative_catalog_never_sends_http_results_into_mqtt_reader(self):
        case = next(case for case in self.analysis.catalog()['cases'] if case['figure'] == 7)
        with mock.patch.object(self.analysis, 'read_measurements') as mqtt:
            with self.assertRaisesRegex(ValueError, 'HTTP metric family'):
                self.analysis._run(Path('/nonexistent'), {}, {}, ['rtt_ms'], case)
        mqtt.assert_not_called()

    def test_equal_samples_are_not_deduplicated_and_trim_is_marginal(self):
        """Duplicate numbers are observations; tiny or invalid series are unavailable."""
        result = self.analysis.summarize([10] * 10, worker=False)
        self.assertEqual(result, {"raw_count": 10, "retained_count": 9,
                                  "mean": 10.0, "std_ddof0": 0.0})
        self.assertEqual(self.analysis.summarize([1000001, 1000002], worker=True)["mean"],
                         1.0)
        with self.assertRaises(ValueError):
            self.analysis.summarize([1])
        for values in ([1, -1], [1, float("nan")], [True, 1]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.analysis.summarize(values)

    def test_preserved_plan_mathematical_vectors(self):
        """Use the approved 20-sample, load and three-run synthetic expectations."""
        summary = self.analysis.summarize([i * 1000000 for i in range(20)], worker=True)
        self.assertEqual(summary["retained_count"], 17)
        self.assertEqual(summary["mean"], 9)
        self.assertAlmostEqual(summary["std_ddof0"], 4.898979485566356)
        self.assertAlmostEqual(self.analysis.load_percent(140, 2, 5, 2), 70)
        repeats = self.analysis.aggregate_runs([("a", 10), ("b", 20), ("c", 30)], 3)
        self.assertEqual(repeats["mean"], 20)
        self.assertAlmostEqual(repeats["std_ddof0"], 8.16496580927726)

    def test_historical_residual_negative_is_derived_not_queue(self):
        """Preserve the source formula without claiming a measured queue."""
        result = self.analysis.historical_residual(40, 100, 200, 5)
        self.assertEqual(result["derived_queue_residual_ms"], -15)
        self.assertEqual(result["derived_communication_residual_ms"], 110)
        self.assertIn("unpaired", result["qualification"])

    def test_load_is_demand_over_capacity_not_cpu_or_offer_rate(self):
        """Demand can exceed estimated capacity."""
        self.assertEqual(self.analysis.load_percent(100, 4, 5, 8), 100)
        self.assertEqual(self.analysis.load_percent(100, 4, 5, 16), 200)
        with self.assertRaises(ValueError):
            self.analysis.load_percent(0, 4, 5, 8)

    def test_load_counts_require_positive_integers_and_frequency_can_be_fractional(self):
        """Concurrency and publisher cardinality are counts, not quotas or rates."""
        for invalid in (0.5, 2.0, True, False, 0, -1, "2", None):
            for field in ("processes", "publishers"):
                with self.subTest(invalid=invalid, field=field):
                    arguments = {"service_ms": 100, "processes": 2,
                                 "frequency": 2.5, "publishers": 2}
                    arguments[field] = invalid
                    with self.assertRaisesRegex(ValueError, "positive integer"):
                        self.analysis.load_percent(**arguments)
        self.assertEqual(self.analysis.load_percent(100, 2, 2.5, 2), 25)
        self.assertEqual(self.analysis.aggregate_runs([("a", 25), ("b", 25)], 2),
                         {"runs": 2, "mean": 25, "std_ddof0": 0})

    def test_rehashed_fractional_process_selection_preserves_valid_local_metrics(self):
        """Actual source-bound selection marks invalid capacity unavailable only."""
        for invalid in (0.5, 2.0, True):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection, chosen = selection_fixture(root, self.analysis)
                chosen["protocol"]["worker_processes"] = invalid
                chosen["protocol_sha256"] = hashlib.sha256(json.dumps(
                    chosen["protocol"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                run = chosen["runs"][0]
                evidence_path = root / run["evidence"]["path"]
                evidence = json.loads(evidence_path.read_bytes())
                evidence["protocol"] = chosen["protocol"]
                evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
                run["evidence"]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                report = self.analysis.analyze(selection, root)
                case = next(c for c in report["cases"] if c["case"] in selection["cases"])
                self.assertFalse(case["observations_complete"])
                self.assertEqual(case["metrics"]["rtt_ms"]["mean"], 200)
                self.assertEqual(case["metrics"]["service_ms"]["mean"], 100)
                self.assertEqual(case["unavailable_metrics"], {"load_percent": ["pilot-01"]})

    def test_runs_equal_weight_std_and_duplicates(self):
        """Run IDs establish repetitions, never the number of endpoint samples."""
        result = self.analysis.aggregate_runs([("run-a", 1), ("run-b", 3)], 2)
        self.assertEqual(result, {"runs": 2, "mean": 2.0, "std_ddof0": 1.0})
        for values, count in (([("a", 1), ("a", 1)], 2), ([("a", 1)], 3)):
            with self.assertRaises(ValueError):
                self.analysis.aggregate_runs(values, count)

    def test_native_reextraction_moved_bundle_preserves_equal_ordinals(self):
        """Portable bundle authentication survives moving its directory."""
        with tempfile.TemporaryDirectory() as temporary:
            original = Path(temporary) / "original"
            fixture(original)
            moved = Path(temporary) / "moved"
            original.rename(moved)
            result, metadata, rows = self.analysis.read_measurements(moved)
            self.assertEqual(result["run_id"], "pilot-01")
            self.assertFalse(metadata["study_data_complete"])
            queue = [r for r in rows if r["metric"] == "queue_wait"]
            self.assertEqual(len(queue), 10)
            self.assertEqual([int(r["ordinal"]) for r in queue], list(range(1, 11)))

    def test_rehashed_forged_parsed_samples_still_fail_native_comparison(self):
        """Rehashing a fabricated CSV does not make it agree with the native bytes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "bundle"
            fixture(root)
            samples = root / "samples.csv"
            samples.write_bytes(samples.read_bytes().replace(b"10000000", b"90000000"))
            receipt = json.loads((root / "result.json").read_bytes())
            receipt["artifacts"]["samples.csv"].update(
                size=samples.stat().st_size,
                sha256="sha256:" + hashlib.sha256(samples.read_bytes()).hexdigest())
            (root / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "native"):
                self.analysis.read_measurements(root)

    def test_metric_specific_clock_and_queue_requirements(self):
        """Missing direct queue or synchronization is not a local RTT veto."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "bundle"
            fixture(root)
            _, metadata, rows = self.analysis.read_measurements(root)
            self.assertEqual(self.analysis.metric_values(metadata, rows, "service_ms"), [100])
            self.assertEqual(self.analysis.metric_values(metadata, rows, "rtt_ms"), [200])
            self.assertEqual(self.analysis.metric_values(metadata, rows, "queue_ms"), [10])
            with self.assertRaisesRegex(ValueError, "clock"):
                self.analysis.metric_values(metadata, rows, "one_way_ms")
            damaged = copy.deepcopy(metadata)
            damaged["series"]["subscriber.queue_wait"]["complete"] = False
            self.assertEqual(self.analysis.metric_values(damaged, rows, "rtt_ms"), [200])
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.analysis.metric_values(damaged, rows, "queue_ms")

    def test_empty_selection_accounts_every_case_and_refuses_figures(self):
        """Unknown cases fail; known missing cases remain explicitly counted."""
        report = self.analysis.analyze({"schema_version": 1, "cases": {}}, Path("."))
        self.assertEqual(len(report["cases"]), 80)
        self.assertTrue(all(c["status"] == "missing" for c in report["cases"]))
        self.assertFalse(hasattr(self.analysis, "plot"))
        with self.assertRaisesRegex(ValueError, "Unknown"):
            self.analysis.analyze({"schema_version": 1, "cases": {"invented": {}}}, Path("."))

    def test_metric_complete_source_bound_packet_keeps_backend_gate_open(self):
        """Synthetic consistent inputs cannot bypass actual physical qualification."""
        with tempfile.TemporaryDirectory() as temporary:
            selection, _ = selection_fixture(Path(temporary), self.analysis)
            report = self.analysis.analyze(selection, Path(temporary))
            selected = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertTrue(selected["observations_complete"])
            self.assertEqual(selected["metrics"]["rtt_ms"]["mean"], 200)
            self.assertEqual(selected["status"], "incomplete")
            self.assertIn("qualification_held", selected["reasons"][0])

    def test_selection_mismatches_are_incomplete_never_silent_drop(self):
        """Adversarial changes leave a visible incomplete case."""
        changes = {
            "result": lambda c: c["runs"][0].update(result_sha256="0" * 64),
            "identity": lambda c: c["runs"][0].update(run_id="wrong"),
            "missing_source": lambda c: c["runs"][0]["producers"].pop("publisher"),
            "data": lambda c: c["runs"][0]["producers"]["publisher"]["files"].clear(),
            "repetition": lambda c: c.update(repetitions=2),
            "duplicate": lambda c: (c.update(repetitions=2), c["runs"].append(c["runs"][0])),
            "unknown_metric": lambda c: c.update(metrics=["cpu_usage"]),
            "source": lambda c: c["protocol"].update(source_sha256="0" * 64),
        }
        for name, change in changes.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                selection, chosen = selection_fixture(Path(temporary), self.analysis)
                change(chosen)
                report = self.analysis.analyze(selection, Path(temporary))
                selected = next(c for c in report["cases"] if c["case"] in selection["cases"])
                self.assertEqual(selected["status"], "incomplete")
                self.assertFalse(selected.get("observations_complete", False))
                self.assertTrue(selected["reasons"])

    def test_unavailable_one_way_does_not_hide_valid_local_rtt(self):
        """Selecting a cross-clock metric cannot veto valid local-clock observations."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            chosen["metrics"] = ["rtt_ms", "one_way_ms"]
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertEqual(case["metrics"]["rtt_ms"]["mean"], 200)
            self.assertEqual(case["unavailable_metrics"], {"one_way_ms": ["pilot-01"]})

    def test_native_count_expectations_cannot_disagree_with_nominal_duration(self):
        """Native series expectations are recomputed from the configured demand."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            # Rewrite both parsed/native-derived expectation metadata and its result hash.
            # All actual rows still have ten samples, but nominal demand now claims twenty.
            metadata_path = root / "bundle/measurement.json"
            metadata = json.loads(metadata_path.read_bytes())
            metadata["configured_demand"]["duration_seconds"] = 4
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
            manifest_path = root / "bundle/result.json"
            manifest = json.loads(manifest_path.read_bytes())
            manifest["artifacts"]["measurement.json"].update(
                size=metadata_path.stat().st_size,
                sha256="sha256:" + hashlib.sha256(metadata_path.read_bytes()).hexdigest())
            manifest["resolved_inputs"]["duration"] = 4
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            protocol = chosen["protocol"]
            protocol["configured_demand"]["duration_seconds"] = 4
            protocol["resolved_inputs"]["duration"] = 4
            chosen["protocol_sha256"] = hashlib.sha256(json.dumps(
                protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            run = chosen["runs"][0]
            run["result_sha256"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            evidence_path = root / run["evidence"]["path"]
            evidence = json.loads(evidence_path.read_bytes())
            evidence.update(protocol=protocol, result_sha256=run["result_sha256"])
            evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            run["evidence"]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertFalse(case.get("observations_complete", False))

    def test_receipt_links_and_changed_bytes_rejected(self):
        """Every supplemental receipt must have safe paths and exact selected bytes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "real.json").write_text("{}", encoding="utf-8")
            (root / "link.json").symlink_to("real.json")
            for path, sha in (("link.json", hashlib.sha256(b"{}").hexdigest()),
                              ("real.json", "0" * 64), ("../outside", "0" * 64)):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    self.analysis.pinned_json(root, {"path": path, "sha256": sha})

    def test_run_directory_is_contained_under_selection(self):
        """An absolute run directory cannot bypass project selection containment."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            chosen["runs"][0]["directory"] = str(root / "bundle")
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertFalse(case.get("observations_complete", False))

    def test_cli_emits_inventory_without_overwriting_and_has_no_plotting_mode(self):
        """The actual usable entrypoint writes an incomplete report with a clear exit."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / "selection.json"
            selection.write_text('{"schema_version":1,"cases":{}}', encoding="utf-8")
            output = root / "report.json"
            self.assertEqual(self.analysis.main([str(selection), str(output)]), 2)
            self.assertEqual(len(json.loads(output.read_bytes())["cases"]), 80)
            with self.assertRaises(FileExistsError):
                self.analysis.main([str(selection), str(output)])

    def test_http_case_replays_exact_closed_scientific_settings(self):
        """A valid lock can still describe a development case with the wrong VM budget."""
        case = next(row for row in self.analysis.catalog()['cases']
                    if row['case'] == 'r01-f07-knative-ep1-cpu2')
        settings = json.loads(prepared_case().serialized)['payload']['settings']
        experiment, environment, software = _intent(settings)
        for document, kind in ((experiment, 'Experiment'), (environment, 'Environment'),
                               (software, 'Software')):
            document.update(schema_version=1, kind='Continuum' + kind)
        experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
        experiment['infrastructure']['clusters'] = [
            {'id': name, 'tier': tier, 'resources': {'vms': {'count': 1, 'spec': {
                'cores': cpu, 'memory_gb': memory, 'cpu_quota': quota}}}}
            for name, tier, cpu, memory, quota in (
                ('controller', 'cloud', 2, 4, 1), ('worker', 'cloud', 2, 2, 1),
                ('publisher', 'endpoint', 1, 1, .5))]
        experiment['infrastructure']['network']['emulation'] = True
        environment['provider']['config'].update(netperf=True, delete_on_exit=True)
        experiment['benchmark']['config']['max_scale'] = 5
        observed_pins = copy.deepcopy(experiment['benchmark']['config']['image_pins'])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, value in (('experiment', experiment), ('environment', environment),
                                ('software', software)):
                (root / (name + '.yaml')).write_text(yaml.safe_dump(value))
            def check(*, reporting=False):
                prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                (root / 'experiment_lock.json').write_bytes(prepared.serialized)
                result = {'resolved_inputs': dict(prepared.experiment.benchmark.config),
                    'observed_images': [{'role': role, 'vm_id': vm_id,
                        'source_ref': observed_pins[role]['source_ref'],
                        'manifest_digest': observed_pins[role]['source_ref'].split('@')[1],
                        'config_digest': observed_pins[role]['config_digest']}
                        for role, vm_id in (('function', 3), ('publisher', 2))],
                    'placements': [{'role': 'function', 'vm_id': 3},
                                   {'role': 'publisher', 'vm_id': 2}],
                    'lock_sha256': 'sha256:' + hashlib.sha256(
                    prepared.serialized).hexdigest(), 'artifacts': {'experiment.lock': {
                        'path': 'experiment_lock.json'}}}
                self.analysis._http_case_settings(root, result, case)
                if reporting:
                    result['run_id'] = 'run-http'
                    result['resolved_inputs'] = json.loads(prepared.serialized)[
                        'payload']['settings']['benchmark']['config']
                    raw = json.dumps(result).encode()
                    (root / 'result.json').write_bytes(raw)
                    protocol = {key: result[key] for key in (
                        'resolved_inputs', 'placements', 'observed_images')}
                    protocol['selected_protocol'] = case['selected_protocol']
                    evidence = {key: result[key] for key in ('run_id', 'lock_sha256')}
                    evidence.update(result_sha256=self.analysis.digest(raw), protocol=protocol)
                    evidence_raw = json.dumps(evidence).encode()
                    (root / 'evidence.json').write_bytes(evidence_raw)
                    selected = {'directory': root.name, 'result_sha256': self.analysis.digest(raw),
                        'run_id': result['run_id'], 'producers': {}, 'evidence': {
                            'path': root.name + '/evidence.json',
                            'sha256': self.analysis.digest(evidence_raw)}}
                    measured = {'publishers': {'2': {'round_trip_ns': [2_000_000] * 150,
                        'service_duration_ns': [1_000_000] * 150, 'matched': 150,
                        'elapsed_ns': 30_000_000_000, 'achieved_rate_hz': 5}},
                        'controller_elapsed_ns': 31_000_000_000}
                    with mock.patch.object(self.analysis, 'read_knative_measurements',
                                           return_value=(result, measured)) as native, \
                         mock.patch.object(self.analysis, 'producer_binding', return_value={}), \
                         mock.patch.object(self.analysis, 'read_measurements') as mqtt:
                        observed = self.analysis._run(root.parent, selected, protocol,
                                                      ['http_round_trip_ms'], case)
                    native.assert_called_once()
                    mqtt.assert_not_called()
                    self.assertEqual(observed['metrics']['http_round_trip_ms'], 2)
            check(reporting=True)
            spec = experiment['infrastructure']['clusters'][1]['resources']['vms']['spec']
            for field, wrong in (('cores', 4), ('memory_gb', 4), ('cpu_quota', .5)):
                original = spec[field]
                spec[field] = wrong
                (root / 'experiment.yaml').write_text(yaml.safe_dump(experiment))
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'budget'):
                    check()
                spec[field] = original
            config = experiment['benchmark']['config']
            for key, wrong in (('count', 149), ('frequency_hz', 4), ('threads', 2),
                               ('max_scale', 1), ('application_worker_cpu', 2)):
                original = config[key]
                config[key] = wrong
                (root / 'experiment.yaml').write_text(yaml.safe_dump(experiment))
                with self.subTest(option=key), self.assertRaisesRegex(ValueError, 'settings'):
                    check()
                config[key] = original
            (root / 'experiment.yaml').write_text(yaml.safe_dump(experiment))
            for key, wrong in (('netperf', False), ('delete_on_exit', False)):
                environment['provider']['config'][key] = wrong
                (root / 'environment.yaml').write_text(yaml.safe_dump(environment))
                with self.subTest(provider=key), self.assertRaisesRegex(ValueError, 'fresh'):
                    check()
                environment['provider']['config'][key] = True
            (root / 'environment.yaml').write_text(yaml.safe_dump(environment))
            pin = config['image_pins']['function']
            for field, wrong in (('source_ref', 'docker.io/example/function@sha256:' + 'e' * 64),
                                 ('config_digest', 'sha256:' + 'f' * 64)):
                original = pin[field]
                pin[field] = wrong
                (root / 'experiment.yaml').write_text(yaml.safe_dump(experiment))
                with self.subTest(pin=field), self.assertRaisesRegex(ValueError, 'image'):
                    check()
                pin[field] = original
            experiment['infrastructure']['network']['emulation'] = False
            (root / 'experiment.yaml').write_text(yaml.safe_dump(experiment))
            with self.assertRaisesRegex(ValueError, 'network'):
                check()

    def test_http_intervals_trim_before_conversion_and_keep_rate_windows_separate(self):
        """Known unequal endpoint samples expose pooling, rounding and rate mistakes."""
        measured = {'publishers': {
            '2': {'round_trip_ns': [i * 1000000 + 7 for i in range(20)],
                  'service_duration_ns': [i * 100000 + 3 for i in range(20)],
                  'elapsed_ns': 10_000_000_000, 'achieved_rate_hz': 2, 'matched': 20},
            '3': {'round_trip_ns': [i * 2000000 + 9 for i in range(20)],
                  'service_duration_ns': [i * 200000 + 5 for i in range(20)],
                  'elapsed_ns': 20_000_000_000, 'achieved_rate_hz': 1, 'matched': 20}},
            'controller_elapsed_ns': 40_000_000_000}
        result = self.analysis._http_observations(measured, self.analysis.HTTP_METRICS, {})
        self.assertAlmostEqual(result['metrics']['http_round_trip_ms'], 13.500008)
        self.assertAlmostEqual(result['metrics']['service_ms'], 1.350004)
        self.assertEqual(result['metrics']['endpoint_achieved_hz_mean'], 1.5)
        self.assertEqual(result['metrics']['controller_group_achieved_hz'], 1)
        self.assertEqual(result['series']['2']['service_ms']['retained_count'], 17)
        self.assertEqual(result['recorder_windows']['3']['elapsed_ns'], 20_000_000_000)
        with self.assertRaisesRegex(ValueError, 'metric family'):
            self.analysis._http_observations(measured, ['rtt_ms'], {})

    def test_http_report_keeps_family_cohorts_and_single_deployment_limits(self):
        """The reporting seam cannot promote numerical HTTP data to whole-case evidence."""
        catalog = self.analysis.catalog()
        cases = [next(row for row in catalog['cases'] if row['case'] == identity)
                 for identity in ('r01-f05-cloud-ep1', 'r01-f07-knative-ep1-cpu2')]
        selection = {'schema_version': 1, 'cases': {}}
        for index, case in enumerate(cases):
            protocol = {'case': case['case'], 'source_sha256': case['current_source_SHA256'],
                        'decisions': case['required_decisions']}
            selection['cases'][case['case']] = {'protocol': protocol, 'protocol_sha256':
                self.analysis.digest(json.dumps(protocol, sort_keys=True,
                                                separators=(',', ':')).encode()),
                'repetitions': 1, 'metrics': ['service_ms'], 'runs': [{
                    'run_id': f'run-{index}', 'directory': 'bundle', 'result_sha256': 'a' * 64,
                    'evidence': {'path': 'proof', 'sha256': 'b' * 64}}]}
        def observed(_root, _run, _protocol, _metrics, case):
            family = case.get('backend', 'mqtt')
            return {'metrics': {'service_ms': 1}, 'unavailable': {}, 'series': {},
                    'recorder_windows': {}, 'limitations': ['point observations only'],
                    'input_identity': {'family': family}}
        with mock.patch.object(self.analysis, '_run', side_effect=observed):
            report = self.analysis.analyze(selection, Path('/unused'),
                                          case_catalog={**catalog, 'cases': cases})
        self.assertEqual(set(report['input_cohorts']), {'http', 'mqtt'})
        self.assertIsNone(report['input_cohort'])
        http = report['cases'][1]
        self.assertTrue(http['observations_complete'])
        self.assertEqual(http['status'], 'incomplete')
        self.assertIn('whole_case_backend_and_effective_policy_qualification_held', http['reasons'])
        self.assertIsNone(http['metrics']['service_ms']['std_ddof0'])
        self.assertIn('unavailable', http['between_run_variance'])
        self.assertEqual(report['cases'][0]['metrics']['service_ms']['std_ddof0'], 0)
        for field, wrong in (('repetitions', 2), ('metrics', ['rtt_ms'])):
            chosen = copy.deepcopy(selection)
            chosen['cases'][cases[1]['case']][field] = wrong
            with mock.patch.object(self.analysis, '_run', side_effect=observed) as read:
                invalid = self.analysis.analyze(chosen, Path('/unused'),
                                               case_catalog={**catalog, 'cases': cases})
            self.assertEqual(read.call_count, 1)  # Only the MQTT comparison reaches its reader.
            self.assertFalse(invalid['cases'][1]['metrics'])
