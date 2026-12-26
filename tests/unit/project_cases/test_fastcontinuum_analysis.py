"""Check study selection, native integrity and refusal using synthetic FAST observations."""

import copy
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from tests.unit.fast_fixtures import (
    ROOT, combined_producer_fixture, fixture, http_fixture, http_producer_fixture, load_project,
    local_selection_fixture, prefix_run, prepare_documents, repin_producer, scaling_documents,
    selection_fixture, substitute_lock_on_hash,
)
from tests.unit.test_knative_classification_contract import prepared_case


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

    @staticmethod
    def direct_selection(identity, run):
        """Select saved files by path without copying protocol data or receipt hashes."""
        producers = run['producers']
        return {'schema_version': 2, 'cases': {identity: [run['directory']]},
                'asset_manifest': next(iter(producers.values()))['asset_manifest']['path'],
                'producers': {role: {kind: refs[kind]['path'] for kind in ('expected', 'observed')}
                              for role, refs in producers.items()}}

    def test_direct_selection_replays_local_and_mqtt_observations(self):
        """The saved bundles and build receipts reproduce both original metric sets."""
        for identity in ('r01-f04-qemu-endpoint', 'r01-f05-cloud-ep1'):
            with self.subTest(case=identity), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                if identity.endswith('-endpoint'):
                    legacy, chosen, _ = local_selection_fixture(
                        root, self.analysis, case_id=identity)
                else:
                    legacy, chosen = selection_fixture(root, self.analysis, flower=True,
                                                       case_id=identity)
                original = self.analysis.analyze(legacy, root)
                reference = next(row for row in original['cases'] if row['case'] == identity)
                run, = chosen['runs']
                (root / run['evidence']['path']).unlink()
                selection = self.direct_selection(identity, run)
                report = self.analysis.analyze(selection, root)
                record = next(row for row in report['cases'] if row['case'] == identity)
                self.assertEqual(record['status'], 'complete', record['reasons'])
                self.assertEqual(record['metrics'], reference['metrics'])
                selected, = record['selected_runs']
                self.assertEqual(selected['result_sha256'], run['result_sha256'])
                result = json.loads((root / run['directory'] / 'result.json').read_bytes())
                evidence = selected['evidence']
                self.assertEqual(evidence['lock_sha256'], result['lock_sha256'])
                for role, refs in run['producers'].items():
                    for kind in ('expected', 'observed'):
                        self.assertEqual(evidence['producers'][role][kind], refs[kind])

    def test_direct_selection_keeps_invalid_runs_visible(self):
        """A missing file, mismatched producer or repeated run ID leaves a visible gap."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _, chosen = selection_fixture(root, self.analysis, flower=True)
            identity = chosen['protocol']['case']
            run, = chosen['runs']
            selection = self.direct_selection(identity, run)
            bundle = root / run['directory']

            def check_incomplete():
                report = self.analysis.analyze(selection, root)
                record = next(row for row in report['cases'] if row['case'] == identity)
                self.assertEqual(record['status'], 'incomplete')
                self.assertTrue(record['reasons'])
                self.assertFalse(record['metrics'])

            shutil.copytree(bundle, root / 'copy')
            selection['cases'][identity].append('copy')
            check_incomplete()
            selection['cases'][identity].pop()
            original_open = Path.open
            saved = root / 'saved.json'

            def checked_open(path, *args, **kwargs):
                self.assertNotEqual(path.resolve(), saved)
                return original_open(path, *args, **kwargs)

            for path in (root / selection['producers']['publisher']['observed'],
                         bundle / 'samples.csv', bundle / 'result.json'):
                with self.subTest(missing=path.name):
                    path.rename(saved)
                    try:
                        check_incomplete()
                        if path.name == 'result.json':
                            path.symlink_to(saved)
                            with mock.patch.object(Path, 'open', checked_open):
                                check_incomplete()
                    finally:
                        saved.replace(path)
            repin_producer(root, run, 'publisher', lambda _value: None,
                lambda value: value['image'].update(config_digest='sha256:' + '0' * 64))
            check_incomplete()

    def test_each_producer_checks_its_own_manifest_copy(self):
        """The same expected digest does not authenticate a second file."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _, chosen = selection_fixture(root, self.analysis, flower=True)
            producers = chosen['runs'][0]['producers']
            images = chosen['protocol']['observed_images']
            expected = self.analysis.producer_binding(root, producers, images)
            separate = root / 'subscriber-inputs.json'
            separate.write_bytes((root / 'asset-manifest.json').read_bytes())
            producers['subscriber']['asset_manifest']['path'] = separate.name
            self.assertEqual(self.analysis.producer_binding(root, producers, images), expected)
            separate.write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'Receipt SHA-256'):
                self.analysis.producer_binding(root, producers, images)

    def test_combined_producer_binds_both_asset_families_and_all_notices(self):
        """One combined producer must carry sixty photos, two model inputs and seven notices."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, images = combined_producer_fixture(root)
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
                    run, images = combined_producer_fixture(root)
                    repin_producer(root, run, 'combined', change)
                    with self.assertRaises(ValueError):
                        self.analysis.producer_binding(root, run['producers'], images)

    def test_combined_rejects_mixed_duplicate_and_wrong_observed_images(self):
        """The separate local producer family contains exactly one matching native image."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, images = combined_producer_fixture(root)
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
            self.assertTrue(record.get('configured_case_lock_replayed'))
            self.assertEqual(record['status'], 'complete')
            self.assertEqual(record['measurement_family'], 'local_combined')
            self.assertEqual(set(record['metrics']), {'local_processing_ms','local_latency_ms'})
            self.assertEqual(record['protocol'], chosen['protocol'])
            run_id = chosen['runs'][0]['run_id']
            self.assertEqual(record['run_metrics'][run_id]['local_latency_ms'], 0.0001)
            for summary in record['metrics'].values():
                self.assertEqual(summary['mean'], 0.0001)
                self.assertIsNone(summary['std_ddof0'])
            self.assertEqual(record['reasons'], [])
            self.assertIn('selected observations', report['scope'])
            (root / 'selection.json').write_text(json.dumps(selection), encoding='utf-8')
            self.assertEqual(self.analysis.main([str(root / 'selection.json'),
                                                 str(root / 'report.json')]), 2)

    def test_figure4_endpoint_replays_combined_measurements(self):
        """One unpinned endpoint supplies distinct local series, with qualification held."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            identity = 'r01-f04-qemu-endpoint'
            selection, chosen, _directory = local_selection_fixture(
                root, self.analysis, case_id=identity)
            report = self.analysis.analyze(selection, root)
            record = next(row for row in report['cases'] if row['case'] == identity)
            self.assertTrue(record.get('observations_complete'), record['reasons'])
            self.assertTrue(record['configured_case_lock_replayed'])
            self.assertEqual(record['measurement_family'], 'local_combined')
            self.assertEqual(record['status'], 'complete')
            self.assertEqual(record['protocol']['local_policy'], {
                'vm_cores': 2, 'vm_memory_gib': 4.0, 'vm_cpu_quota': 0.5,
                'application_cpu_millicores': 2000, 'application_memory_bytes': 4 * 2**30,
                'cpu_pin': False, 'guest_release': '22.04', 'network_emulation': False,
                'wireless_preset': '4g', 'netperf': False, 'frequency_hz': 3,
                'duration_seconds': 300})
            run_id = chosen['runs'][0]['run_id']
            self.assertEqual(set(record['metrics']), {'local_processing_ms', 'local_latency_ms'})
            for metric, summary in record['metrics'].items():
                series = record['native_series'][run_id]['combined'][metric]
                self.assertEqual((series['raw_count'], series['retained_count']), (900, 765))
                self.assertEqual(summary['mean'], 0.0001)
                self.assertIsNone(summary['std_ddof0'])

    def test_local_source_policy_differences_cannot_inherit_development_acceptance(self):
        """Figures 4 and 5 require their own case, pinning, emulation and VM budgets."""
        endpoint = 'r01-f04-qemu-endpoint'
        changes = ({'pin':False}, {'emulation':False}, {'memory':2.0}, {'quota':1.0},
                   {'case_id': endpoint, 'pin': True}, {'case_id': endpoint, 'emulation': True},
                   {'case_id': endpoint, 'benchmark_id': 'r01-f05-endpoint-local'})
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
                    self.assertFalse(record['metrics'])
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
                    self.assertEqual(record['status'], 'complete')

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
                    self.rebind_selection(root, chosen)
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
            run, images = http_producer_fixture(root)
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
                    run, images = http_producer_fixture(root)
                    repin_producer(root, run, 'function', change)
                    with self.assertRaises(ValueError):
                        self.analysis.producer_binding(root, run['producers'], images)
            for extra in ('subscriber', 'unknown-provider'):
                root = Path(temporary) / extra
                root.mkdir()
                run, images = http_producer_fixture(root)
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
            self.assertEqual(selected["status"], "complete")
            self.assertEqual(selected["reasons"], [])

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

    def test_actual_ccgrid_cli_delegates_flower_binding_and_reports_observations(self):
        """One valid scaling case still leaves other CCGRID cases missing."""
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
            self.assertEqual(selected["status"], "complete")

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
        """All selected cases have maintained inputs and the Knative grid keeps its protocol."""
        catalog = self.analysis.catalog()
        self.assertEqual(len(catalog["cases"]), 80)
        self.assertEqual({f: sum(c["figure"] == f for c in catalog["cases"])
                          for f in (4, 5, 6, 7)}, {4: 4, 5: 9, 6: 55, 7: 12})
        project = ROOT / 'projects/fastcontinuum-2023'
        installed = {case['case'] for case in catalog['cases'] if case['figure'] in (4, 5)}
        self.assertEqual({path.stem for path in project.glob('r01-*.yaml')}, installed)

        cells = [case for case in catalog['cases'] if case['figure'] == 7]
        for case in cells:
            target, declarations = case['target'], case['source_declarations']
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

    def test_scaling_load_requires_the_configured_interpreter_count(self):
        """Keep valid timings when the claimed capacity is invalid or belongs to another VM."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            for invalid in (0.5, 2.0, True, 4):
                with self.subTest(invalid=invalid):
                    chosen["protocol"]["worker_processes"] = invalid
                    self.rebind_selection(root, chosen)
                    report = self.analysis.analyze(selection, root)
                    case = next(c for c in report["cases"] if c["case"] in selection["cases"])
                    self.assertFalse(case["observations_complete"])
                    self.assertFalse(case.get("configured_case_lock_replayed"))
                    self.assertEqual(case["metrics"]["rtt_ms"]["mean"], 200)
                    self.assertEqual(case["metrics"]["service_ms"]["mean"], 100)
                    self.assertEqual(case["unavailable_metrics"], {"load_percent": ["pilot-01"]})

    @staticmethod
    def rebind_selection(root, chosen):
        """Keep all outer digests consistent so admission must verify the selected case."""
        protocol = chosen["protocol"]
        chosen["protocol_sha256"] = hashlib.sha256(json.dumps(
            protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        run, = chosen["runs"]
        result = (root / run["directory"] / "result.json").read_bytes()
        run["result_sha256"] = hashlib.sha256(result).hexdigest()
        evidence = root / run["evidence"]["path"]
        bound = {"run_id": run["run_id"], "lock_sha256": json.loads(result)["lock_sha256"],
                 "result_sha256": run["result_sha256"], "protocol": protocol}
        evidence.write_bytes(json.dumps(bound).encode())
        run["evidence"]["sha256"] = hashlib.sha256(evidence.read_bytes()).hexdigest()

    def test_scaling_admission_checks_rehashed_locks_and_results(self):
        """Neither a matching sample count nor a new lock digest proves the selected input."""
        ccgrid = load_project("ccgrid-2023")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, ccgrid, case_id="r02-f07-edge-ep1")
            manifest = root / "bundle/result.json"
            original = json.loads(manifest.read_bytes())
            original_protocol = copy.deepcopy(chosen["protocol"])
            for field in ("control", "missing", "swap", "link", "refresh", "procedure", "typed",
                          "storage_read_mbps", "storage_write_mbps", "collision", "node_swap"):
                chosen["protocol"] = copy.deepcopy(original_protocol)
                with self.subTest(field=field):
                    result = copy.deepcopy(original)
                    documents = scaling_documents("r01-f05-edge-ep1")
                    experiment = documents[0]
                    if field == "swap":
                        experiment["benchmark"]["id"] = "r01-f05-cloud-ep1"
                    if field == "link":
                        experiment["infrastructure"]["network"]["overrides"] = {
                            "edge_endpoint_throughput": 8}
                    if field.startswith("storage_"):
                        endpoint = experiment["infrastructure"]["clusters"][-1]
                        endpoint["resources"]["vms"]["spec"][field] = 1
                    if field in ("collision", "node_swap"):
                        first, second = result["placements"]
                        if field == "collision":
                            second.update(guest_name=first["guest_name"],
                                          runtime_node=first["runtime_node"])
                        else:
                            first["runtime_node"], second["runtime_node"] = (
                                second["runtime_node"], first["runtime_node"])
                        chosen["protocol"]["placements"] = result["placements"]
                    if field == "refresh":
                        experiment["run"]["registry_refresh"] = "all"
                    if field == "procedure":
                        result["procedure_id"] = "other"
                    if field == "typed":
                        chosen["protocol"]["resolved_inputs"]["applications_per_worker"] = True
                    locked = prepare_documents(root, documents).serialized
                    artifact = result["artifacts"]["experiment.lock"]
                    (manifest.parent / artifact["path"]).write_bytes(locked)
                    result["lock_sha256"] = "sha256:" + hashlib.sha256(locked).hexdigest()
                    artifact.update(sha256=result["lock_sha256"], size=len(locked))
                    if field == "missing":
                        del result["artifacts"]["experiment.lock"]
                        result["expected_artifact_roles"].remove("experiment.lock")
                    manifest.write_bytes(json.dumps(result).encode())
                    self.rebind_selection(root, chosen)
                    report = ccgrid.analyze(selection, root)
                    row = next(c for c in report["cases"] if c["case"] in selection["cases"])
                    if field == "control":
                        self.assertTrue(row.get("observations_complete"), row["reasons"])
                        self.assertTrue(row.get("configured_case_lock_replayed"))
                        self.assertEqual(row["protocol"]["case"], "r02-f07-edge-ep1")
                    else:
                        self.assertFalse(row.get("observations_complete"), row["reasons"])
                        self.assertFalse(row["metrics"])
                        if field == "missing":
                            self.assertIn("Selected case requires its experiment lock",
                                          row["reasons"])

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

    def test_metric_complete_source_bound_packet_reports_observations(self):
        """A complete report covers the selected measurements in the requested catalog."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, _ = selection_fixture(root, self.analysis)
            catalog = self.analysis.catalog()
            catalog["cases"] = [c for c in catalog["cases"] if c["case"] in selection["cases"]]
            source, output = root / "selection.json", root / "report.json"
            source.write_text(json.dumps(selection))
            status = self.analysis.main([str(source), str(output)], case_catalog=catalog)
            self.assertEqual(status, 0)
            selected, = json.loads(output.read_bytes())["cases"]
            self.assertTrue(selected["observations_complete"])
            self.assertTrue(selected.get("configured_case_lock_replayed"))
            self.assertEqual(selected["metrics"]["rtt_ms"]["mean"], 200)
            self.assertEqual(selected["status"], "complete")
            self.assertEqual(selected["reasons"], [])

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
            self.assertEqual(case["status"], "incomplete")
            self.assertEqual(case["reasons"], ["selected_metrics_incomplete"])

    def test_native_count_expectations_cannot_disagree_with_nominal_duration(self):
        """Native series expectations are recomputed from the configured demand."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Keep the real 300-second lock, measurements and 1,500 observations per component.
            selection, _chosen = selection_fixture(
                root, self.analysis, expected_counts={"subscriber": 20, "publisher.3": 20})
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertFalse(case.get("observations_complete", False))
            self.assertIn("Native count expectations differ from nominal demand/duration",
                          case["reasons"])

    def test_rehashed_nominal_demand_cannot_become_a_measured_rate(self):
        """Keep nominal demand distinct even if metadata and protocol agree exactly."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            chosen["metrics"] = ["rtt_ms"]
            metadata_path = root / "bundle/measurement.json"
            metadata = json.loads(metadata_path.read_bytes())
            demand = metadata["configured_demand"]
            result_path = root / "bundle/result.json"
            result = json.loads(result_path.read_bytes())
            for key, value in (("kind", "observed_offer_rate"), ("publisher_count", True),
                               ("publisher_count", 1.0)):
                with self.subTest(key=key, value=value):
                    changed = {**demand, key: value}
                    chosen["protocol"]["configured_demand"] = changed
                    raw = json.dumps({**metadata, "configured_demand": changed}).encode()
                    metadata_path.write_bytes(raw)
                    result["artifacts"]["measurement.json"].update(
                        size=len(raw), sha256="sha256:" + self.analysis.digest(raw))
                    result_path.write_bytes(json.dumps(result).encode())
                    self.rebind_selection(root, chosen)
                    report = self.analysis.analyze(selection, root)
                    case = next(c for c in report["cases"] if c["case"] in selection["cases"])
                    self.assertIn("Invalid nominal publisher demand", case["reasons"])
                    self.assertFalse(case["metrics"])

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
            root = Path(temporary) / 'bundle'
            root.mkdir()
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
                    run, _ = http_producer_fixture(root.parent)
                    for image in result['observed_images']:
                        repin_producer(root.parent, run, image['role'], lambda _value: None,
                            lambda value, image=image: value.update(image={
                                key: image[key] for key in ('manifest_digest', 'config_digest')}))
                    selected = {'directory': root.name, 'result_sha256': self.analysis.digest(raw),
                        'run_id': result['run_id'], 'producers': run['producers'], 'evidence': {
                            'path': root.name + '/evidence.json',
                            'sha256': self.analysis.digest(evidence_raw)}}
                    measured = {'publishers': {'2': {'round_trip_ns': [2_000_000] * 150,
                        'service_duration_ns': [1_000_000] * 150, 'matched': 150,
                        'elapsed_ns': 30_000_000_000, 'achieved_rate_hz': 5}},
                        'controller_elapsed_ns': 31_000_000_000}
                    with mock.patch.object(self.analysis, 'read_knative_measurements',
                                           return_value=(result, measured)) as native, \
                         mock.patch.object(self.analysis, 'read_measurements') as mqtt:
                        observed = self.analysis._run(root.parent, selected, protocol,
                                                      ['http_round_trip_ms'], case)
                        native.assert_called_once()
                        direct = self.direct_selection(case['case'], selected)
                        producers = direct['producers']
                        producers['http_publisher'] = producers.pop('publisher')
                        report = self.analysis.analyze(direct, root.parent)
                    mqtt.assert_not_called()
                    self.assertEqual(observed['metrics']['http_round_trip_ms'], 2)
                    row = next(row for row in report['cases'] if row['case'] == case['case'])
                    self.assertEqual(row['status'], 'complete', row['reasons'])
                    self.assertEqual(set(row['metrics']), self.analysis.HTTP_METRICS)
                    self.assertEqual(row['metrics']['http_round_trip_ms']['mean'], 2)
                    self.assertIn('publisher', row['selected_runs'][0]['evidence']['producers'])
            check(reporting=True)
            path = root / 'experiment_lock.json'
            original_lock = path.read_bytes()

            spec = experiment['infrastructure']['clusters'][1]['resources']['vms']['spec']
            for field, wrong in (('cores', 4), ('memory_gb', 4), ('cpu_quota', .5)):
                original = spec[field]
                spec[field] = wrong
                (root / 'experiment.yaml').write_text(yaml.safe_dump(experiment))
                with self.subTest(field=field), substitute_lock_on_hash(
                        self.analysis, path, original_lock):
                    with self.assertRaisesRegex(ValueError, 'budget'):
                        check()
                    self.assertEqual(path.read_bytes(), original_lock)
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
            if case['figure'] == 5:
                protocol.update(worker_processes=3, resolved_inputs={'application_worker_cpu': 3.5})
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
        self.assertEqual(http['status'], 'complete')
        self.assertEqual(http['reasons'], [])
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
