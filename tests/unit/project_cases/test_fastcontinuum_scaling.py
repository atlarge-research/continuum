"""Exercise FAST and CCGRID scaling inputs and rendering with synthetic observations."""

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from tests.unit.fast_fixtures import ROOT, load_project, prepare_documents, scaling_documents


class EndpointScalingRenderTests(unittest.TestCase):
    """Synthetic observations exercise shared plots, never scientific qualification."""

    def report(self, project, *, breakdown=False):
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
        figure_id = 4 if breakdown else 5 if project == 'fastcontinuum-2023' else 7
        for case in analysis.catalog()['cases']:
            if case['figure'] != figure_id or case.get('backend') == 'knative':
                continue
            protocol = {'case': case['case'], 'source_sha256': case['current_source_SHA256'],
                'decisions': case['required_decisions'], 'worker_processes': 3,
                'resolved_inputs': {'application_worker_cpu': 3.5},
                'local_policy': {'application_cpu_millicores': 500, 'frequency_hz': 5,
                                 'vm_cores': 1, 'vm_cpu_quota': 0.5}}
            metrics = (['local_latency_ms'] if case.get('backend') == 'local_combined'
                       else ['rtt_ms', 'load_percent'])
            if breakdown:
                metrics = (['local_latency_ms', 'local_processing_ms']
                           if case.get('backend') == 'local_combined'
                           else ['rtt_ms', 'service_ms', 'queue_ms'])
            selection['cases'][case['case']] = {'protocol': protocol,
                'protocol_sha256': reader.digest(json.dumps(protocol, sort_keys=True,
                    separators=(',', ':')).encode()), 'repetitions': 2,
                'metrics': metrics,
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
            if breakdown:
                metrics = ({'local_latency_ms': 52, 'local_processing_ms': 40} if local else
                           {'rtt_ms': 43, 'service_ms': 40, 'queue_ms': 5})
            return {'metrics': metrics, 'unavailable': {},
                'series': {'combined': {'local_processing_ms': {'mean': processing}}},
                'recorder_windows': {}, 'limitations': ['synthetic native seam'],
                'input_identity': local_inputs if local else mqtt_inputs}
        with mock.patch.object(reader, '_run', side_effect=observed):
            report = analysis.analyze(selection, Path('/unused'))
        return analysis, reader, report

    def test_figure4_signed_communication_and_local_queue(self):
        """Signed unpaired residuals stay visible, and the local case has no network."""
        analysis, _, report = self.report('fastcontinuum-2023', breakdown=True)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'selection.json'
            source.write_text('{}')
            output = root / 'figure4'
            with mock.patch.object(analysis, 'analyze', return_value=report):
                self.assertEqual(analysis.main([str(source), str(root / 'report.json'),
                                                '--figure4-dir', str(output)]), 0)
            self.assertTrue((output / 'figure4.pdf').read_bytes().startswith(b'%PDF'))
            rows = json.loads((output / 'figure4-values.json').read_bytes())['cases']
            self.assertEqual(len(rows), 4)
            for row in rows:
                local = row['case'].endswith('-endpoint')
                self.assertEqual(row['mean_ms'], {
                    'processing': 40, 'communication': 0 if local else -2,
                    'queue': 12 if local else 5, 'end_to_end': 52 if local else 43})
            with self.assertRaises(ValueError):
                analysis.render_breakdown(analysis.analyze({'schema_version': 1, 'cases': {}},
                                                           root), root / 'empty')
            report['input_cohorts']['mqtt']['input_set'] = 'mismatched'
            with self.assertRaises(ValueError):
                analysis.render_breakdown(report, root / 'mismatch')
            self.assertFalse((root / 'mismatch').exists())

    def test_both_studies_pdf_provenance_and_local_equal_run_load(self):
        """Shared plots fit all observations and retain distinct measurement families."""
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
                self.assertEqual(local['analysis']['status'], 'complete')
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
        unverified = copy.deepcopy(report)
        unverified['cases'][index].pop('configured_case_lock_replayed', None)
        variants.append(unverified)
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
            for index, variant in enumerate(variants):
                output = Path(temporary) / f'invalid-{index}'
                with self.subTest(variant=index):
                    with self.assertRaises((ValueError, KeyError)):
                        reader.render_endpoint_scaling(variant, output,
                                                       case_catalog=analysis.catalog())
                    self.assertFalse(output.exists())

    def test_optional_cli_routes_and_report_overlap(self):
        """Both CLIs accept complete scaling cases and require fresh, disjoint outputs."""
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
                        '--endpoint-scaling-dir', str(plots)]), 0)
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
    """Synthetic 55-cell RTT artifacts preserve source and unavailable queue metrics."""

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

    def test_pdf_55_cells_five_series_and_missing_queue_provenance(self):
        """All RTT observations fit log axes even when queue metrics are unavailable."""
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
        """Missing queue observations leave exit 2 even when the RTT plot succeeds."""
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
        """Use real selection and aggregation with synthetic HTTP measurements."""
        with mock.patch.object(self.analysis, '_run', side_effect=self.observed):
            return self.analysis.analyze(self.selection, Path('/unused'))

    def test_grid_pdf_table_and_provenance(self):
        """Each point identifies the original input and selected run protocol."""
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
                self.assertEqual(row['analysis']['status'], 'complete')
                self.assertEqual(row['analysis']['selected_runs'][0]['run_id'], row['case'])
                chosen = self.selection['cases'][row['case']]
                self.assertEqual(row['analysis']['protocol_sha256'], chosen['protocol_sha256'])
                self.assertEqual(row['current_source_SHA256'], chosen['protocol']['source_sha256'])
                self.assertEqual(row['required_decisions'], chosen['protocol']['decisions'])
                self.assertEqual(row['analysis']['between_run_variance'],
                                 row['selected_protocol']['between_run_variance'])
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

    def test_cli_completes_requested_figure_and_reports_other_gaps(self):
        """A complete HTTP grid succeeds while all other cases remain visibly missing."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / 'selection.json'
            selection.write_text(json.dumps(self.selection), encoding='utf-8')
            with mock.patch.object(self.analysis, '_run', side_effect=self.observed):
                status = self.analysis.main([str(selection), str(root / 'report.json'),
                                             '--figure7-dir', str(root / 'figure7')])
            self.assertEqual(status, 0)
            report = json.loads((root / 'report.json').read_bytes())
            self.assertEqual(len(report['cases']), len(self.analysis.catalog()['cases']))
            for row in report['cases']:
                self.assertEqual(row['status'], 'complete' if row['figure'] == 7 else 'missing')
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
                        with self.assertRaisesRegex(ValueError, 'conflict'):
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

    @staticmethod
    def locked_result(root, prepared, config, images):
        """Use the closed lock and its declared participants to isolate policy checks."""
        lock = root / 'experiment.lock'
        lock.write_bytes(prepared.serialized)
        result = {'procedure_id': 'image_classification',
            'artifacts': {'experiment.lock': {'path': lock.name}},
            'lock_sha256': 'sha256:' + hashlib.sha256(lock.read_bytes()).hexdigest(),
            'resolved_inputs': {key: value for key, value in config.items()
                                if key != 'image_pins'},
            'observed_images': [{'role': role, 'vm_id': vm_id,
                'source_ref': image.source_ref, 'manifest_digest': image.source_digest,
                'config_digest': image.expected_config_digest}
                for role, image in images.items() for vm_id in image.target_vm_ids]}
        return lock, result

    def test_figure4_grouped_locks(self):
        """Read the selected two-worker deployments, including Mist's explicit pair links."""
        # pylint: disable=protected-access
        analysis = load_project('fastcontinuum-2023')
        counts = {'cloud': 6, 'edge': 2, 'mist': 4}
        cases = {case['case']: case for case in analysis.catalog()['cases']}
        for shape, processes in counts.items():
            with self.subTest(shape=shape), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                case = cases['r01-f04-qemu-' + shape]
                docs = scaling_documents(case['case'])
                prepared = prepare_documents(root, docs)
                images = {image.role: image for image in prepared.plan.phases[-1].images}
                _, result = self.locked_result(
                    root, prepared, docs[0]['benchmark']['config'], images)
                policy = {'worker_processes': processes}
                analysis._configured_case_lock(root, result, case, policy)
                result['observed_images'][0]['vm_id'] = 999
                with self.assertRaisesRegex(ValueError, 'participants'):
                    analysis._configured_case_lock(root, result, case, policy)

    def test_figure6_grid_resources_and_owned_plans(self):
        """Check all 55 CPU and delay combinations through the benchmark plan."""
        # Synthetic pins and guest addresses only; this performs no deployment or probes.
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        from infrastructure.directed_links import LinkProfile, plan_static_links
        from modules.benchmarks.image_classification import runtime
        from modules.infrastructure.qemu.deployment_state import GuestAllocation
        from tests.unit.test_distributed_classification import prepared_case as stock_case
        analysis = load_project('fastcontinuum-2023')
        catalog = analysis.catalog()
        cases = [row for row in catalog['cases'] if row['figure'] == 6]
        grid = {f'r01-f06-lat{latency:03d}-cpu{cpu:03d}': (latency, cpu / 100)
                for latency in range(0, 101, 10) for cpu in (50, 100, 200, 400, 800)}
        self.assertEqual({case['case'] for case in cases}, grid.keys())
        baseline = _intent(json.loads(stock_case(1, 4).serialized)['payload']['settings'])
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                latency, cpu = grid[case['case']]
                experiment = yaml.safe_load(analysis.experiment_bytes(case['case']))
                self.assertEqual(experiment['benchmark']['id'], case['case'])
                self.assertEqual(experiment['benchmark']['assign_to'],
                                 {'match': {'cluster': 'cloud-1'}})
                config = experiment['benchmark']['config']
                self.assertEqual(config, {
                    'frequency': 5, 'duration': 300, 'applications_per_worker': 1,
                    'application_endpoint_cpu': 1, 'application_endpoint_memory': 1,
                    'application_worker_cpu': cpu, 'application_worker_memory': cpu})
                self.assertEqual(experiment['run'], {
                    'targets': ['infrastructure', 'software', 'benchmark'],
                    'registry_refresh': 'missing'})
                enabled = latency > 0
                jitter = latency / 10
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
                self.assertEqual(
                    [(vm.tier, vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota)
                     for vm in prepared.experiment.infrastructure.resources],
                    [('cloud', 9, 9, 1.0)] * 2 + [('endpoint', 1, 1, 0.5)] * 4)
                _owner, controller, groups, images, _options = runtime._planned_groups(
                    prepared.experiment, prepared.plan)
                self.assertEqual((controller, groups), (1, ((2, (3, 4, 5, 6)),)))
                self.assertEqual(images['subscriber'].target_vm_ids, (2,))
                self.assertEqual(images['publisher'].target_vm_ids, (3, 4, 5, 6))
                self.assertFalse(runtime._distributed_intent(prepared.experiment))
                lock, result = self.locked_result(root, prepared, config, images)
                protocol = {'worker_processes': max(1, int(config['application_worker_cpu']))}
                analysis._configured_case_lock(root, result, case, protocol)
                if case['case'] in ('r01-f06-lat000-cpu050', 'r01-f06-lat010-cpu050'):
                    with self.assertRaisesRegex(ValueError, 'interpreter count'):
                        analysis._configured_case_lock(root, result, case, {'worker_processes': 2})
                    bad = copy.deepcopy(result)
                    bad['observed_images'][0]['manifest_digest'] = 'sha256:' + 'f' * 64
                    with self.assertRaisesRegex(ValueError, 'image declaration'):
                        analysis._configured_case_lock(root, bad, case, protocol)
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
                            analysis._configured_case_lock(root, bad, case, protocol)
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

    def test_figure5_figure7_shared_inputs_and_owned_plans(self):
        """Both studies use the same cloud, edge and local scaling cases."""
        # Existing synthetic pins are only parser/planner fixtures, never native evidence.
        # pylint: disable=import-outside-toplevel,protected-access,too-many-locals
        from modules.benchmarks.image_classification import local_runtime, runtime
        analysis = load_project('fastcontinuum-2023')
        fast = json.loads((ROOT / 'projects/fastcontinuum-2023/cases.json').read_bytes())
        ccgrid = json.loads((ROOT / 'projects/ccgrid-2023/cases.json').read_bytes())
        cases = [row for row in fast['cases'] if row['figure'] == 5]
        grid = {f'r01-f05-{tier}-ep{count}': count
                for tier in ('cloud', 'edge') for count in (1, 2, 4, 8)}
        grid['r01-f05-endpoint-local'] = 1
        self.assertEqual({case['case'] for case in cases}, grid.keys())
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                counterpart = next(row for row in ccgrid['cases']
                                   if row['case'] == case['case'].replace('r01-f05', 'r02-f07'))
                for key in ('current_source_SHA256', 'source_declarations', 'target'):
                    self.assertEqual(case[key], counterpart[key])
                publishers = grid[case['case']]
                self.assertEqual(case['target']['publishers'], publishers)
                documents = scaling_documents(case['case'])
                experiment = documents[0]
                local = case['case'].endswith('-local')
                self.assertEqual(case.get('backend') == 'local_combined', local)
                edge = '-edge-' in case['case']
                config = experiment['benchmark']['config']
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
                root = Path(temporary)
                prepared = prepare_documents(root, documents)
                runtime.preflight(prepared)
                expected = [('endpoint', 1, 1, 0.5)] * publishers
                if not local:
                    worker = ('edge', 2, 2, 0.75) if edge else ('cloud', 4, 4, 1.0)
                    expected = [('cloud', 4, 4, 1.0), worker] + expected
                self.assertEqual(
                    [(vm.tier, vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota)
                     for vm in prepared.experiment.infrastructure.resources], expected)
                if local:
                    _owner, vm, images, _options = local_runtime.planned_scope(
                        prepared.experiment, prepared.plan)
                    self.assertEqual(vm, 1)
                    self.assertEqual(images['combined'].target_vm_ids, (1,))
                    self.assertFalse(prepared.experiment.infrastructure.network.endpoint_pairs)
                else:
                    _owner, controller, groups, images, _options = runtime._planned_groups(
                        prepared.experiment, prepared.plan)
                    endpoints = tuple(range(3, 3 + publishers))
                    self.assertEqual((controller, groups), (1, ((2, endpoints),)))
                    self.assertEqual(images['subscriber'].target_vm_ids, (2,))
                    self.assertEqual(images['publisher'].target_vm_ids, endpoints)
                    self.assertFalse(runtime._distributed_intent(prepared.experiment))
                lock, result = self.locked_result(root, prepared, config, images)
                for source in (case, counterpart):
                    replayed, _plan = analysis._configured_case_lock(root, result, source, {})
                    self.assertEqual(replayed.benchmark.id, case['case'])
                if local or case['case'] == 'r01-f05-cloud-ep1':
                    if local:
                        experiment['benchmark']['id'] = counterpart['case']
                    else:
                        experiment['benchmark']['assign_to']['match']['role'] = 'worker'
                    lock.write_bytes(prepare_documents(root, documents).serialized)
                    result['lock_sha256'] = 'sha256:' + analysis.digest(lock.read_bytes())
                    with self.assertRaisesRegex(ValueError, 'Endpoint scaling'):
                        analysis._configured_case_lock(root, result, counterpart, {})
                else:
                    for key, wrong in (('vm_id', 99), ('source_ref', 'different'),
                                       ('config_digest', 'sha256:' + 'f' * 64)):
                        bad = copy.deepcopy(result)
                        bad['observed_images'][0][key] = wrong
                        with self.subTest(field=key), self.assertRaisesRegex(
                                ValueError, 'native image'):
                            analysis._configured_case_lock(root, bad, counterpart, {})
