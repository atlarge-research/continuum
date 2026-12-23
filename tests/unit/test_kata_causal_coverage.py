"""Optional offline causal integrity keeps all scientific qualification held."""

# pylint: disable=protected-access,missing-function-docstring,too-many-locals
import base64
from copy import deepcopy
import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks import result_bundle
from modules.benchmarks.empty_kata import resource_replay, trace
from modules.benchmarks.empty_kata.timing_inputs import START_LOG_BATCH, LEGACY_CODES
from modules.benchmarks import analysis
from tests.unit.empty_clock_fixtures import observation
from tests.unit import test_kata_timing_inputs as fixtures


class KataCausalCoverageTests(unittest.TestCase):
    """Authenticate native frame pins and both finite node observers after relocation."""

    def test_complete_export_uses_one_verified_run_for_all_four_csvs(self):
        with patch.object(trace, '_R04Inputs') as load, \
                patch.object(trace, '_r04_coverage') as replay, \
                patch.object(trace, '_r04_deployment_bounds_csv', return_value='deployment'), \
                patch.object(trace, '_r04_kata_operands_csv', return_value='kata'), \
                patch.object(resource_replay, 'metrics_resource_csv', return_value='metrics'), \
                patch.object(resource_replay, 'os_resource_csv', return_value='os') as system:
            inputs = load.return_value
            inputs.receipt = {'acceptance': {'passed': True},
                              'deployment_teardown': {'status': 'succeeded'}}
            self.assertEqual(trace.r04_csvs('run'), {
                'deployment-bounds.csv': 'deployment', 'kata-operands.csv': 'kata',
                'kubernetes-resource-operands.csv': 'metrics', 'os-resource-operands.csv': 'os'})
            load.assert_called_once_with('run')
            replay.assert_called_once_with(inputs)
            system.assert_called_once_with(replay.return_value, inputs.artifacts)
            system.side_effect = ValueError('missing OS observations')
            with self.assertRaisesRegex(ValueError, 'missing OS observations'):
                trace.r04_csvs('run')

    def test_complete_export_requires_acceptance_and_actual_teardown(self):
        for passed, status in ((False, 'succeeded'), (True, 'not_requested')):
            with self.subTest(passed=passed, status=status), \
                    patch.object(trace, '_R04Inputs') as load:
                load.return_value.receipt = {'acceptance': {'passed': passed},
                                             'deployment_teardown': {'status': status}}
                with self.assertRaisesRegex(ValueError, 'acceptance and teardown'):
                    trace.r04_csvs('run')

    def test_metrics_csv_operands_preserve_exact_units_and_encoded_end_uncertainty(self):
        text = '2026-11-26T16:58:44Z'
        stamp = analysis.timestamp(text)
        native = {'timestamp': text, 'timestamp_ns': stamp, 'window': '12.042s',
                  'usage': {'cpu': '1.25u', 'memory': '1.5Gi'}, 'advancing': False}
        self.assertEqual(resource_replay._metrics_export_values(native), (
            text, stamp, stamp+10**9-1, '12.042s', stamp-12_042_000_000, stamp+10**9-1,
            '1.25u', 1, 800, '1.5Gi', 1536, 1, 'false'))
        native['usage'] = {'cpu': '0n', 'memory': '0Ki'}
        self.assertEqual(resource_replay._metrics_export_values(native)[6:12],
                         ('0n', 0, 1, '0Ki', 0, 1))
        native['usage']['memory'] = '0unknown'
        with self.assertRaisesRegex(ValueError, 'quantity'):
            resource_replay._metrics_export_values(native)

    def staged(self):
        """Supply already-authenticated event shapes on two distinct raw-clock domains."""
        nodes = {'1': {'node_uid': 'controller', 'boot_id': 'controller-boot'},
                 '2': {'node_uid': 'worker', 'boot_id': 'worker-boot'}}
        selected_clocks = {'node-'+vm: {**node, 'clock_id': 'node-'+vm, 'samples': [
            {'wall_ns': value+(1000 if vm == '2' else 0), 'before_ns': value*10,
             'after_ns': value*10+2} for value in range(0, 201, 10)]}
            for vm, node in nodes.items()}
        reference = {'file': 'raw', 'file_sha256': 'a'*64, 'line': 1, 'raw_sha256': 'b'*64}
        submission = {**reference, 'vm_id': 1, 'timestamp_ns': 10,
                      'create': {**reference, 'timestamp_ns': 20}}
        events = {}
        for index, code in enumerate(LEGACY_CODES[2:], 3):
            worker = index >= 9
            events[code] = {**reference, 'component': 'kubelet' if worker else 'apiserver',
                **nodes['2' if worker else '1'], 'timestamp_ns': index*10+(1000 if worker else 0),
                'source_sha256': 'c'*64, 'process_pid': 10, 'event': code}
        start = {**reference, 'clock_id': 'node-2', **nodes['2'],
                 'interval': analysis.causal_event(1140, selected_clocks['node-2'])}
        return {'pods': [{'pod_uid': 'one'}, {'pod_uid': 'two'}],
                'starts': {'one': deepcopy(start), 'two': deepcopy(start)},
                'clocks': selected_clocks, 'nodes': nodes, 'worker': 2,
                'submission': submission, 'job_events': {'0200': events.pop('0200')},
                'staged': {'one': deepcopy(events), 'two': deepcopy(events)}}

    def test_adjacent_stages_preserve_fourteen_boundaries_raw_and_signed_intervals(self):
        operands = self.staged()
        report = trace._r04_adjacent_stages(**operands)
        self.assertEqual(report['ordered_pods'], 2)
        pod = report['pods'][0]
        self.assertEqual([point['code'] for point in pod['boundaries']],
                         [*LEGACY_CODES, 'application'])
        self.assertEqual(len(pod['intervals']), 13)
        self.assertEqual(pod['intervals'][0], {'before': '0400', 'after': '0401',
            'same_clock': True, 'elapsed_ns': 10, 'status': 'ordered'})
        self.assertEqual(pod['intervals'][7], {'before': '0204', 'after': '0500',
            'same_clock': False, 'elapsed_lower_ns': 98, 'elapsed_upper_ns': 102,
            'status': 'ordered'})
        self.assertEqual(pod['boundaries'][7]['source'],
                         trace._r04_ref(operands['staged']['one']['0204']))
        self.assertTrue(all(value is False for key, value in report.items()
                            if key.endswith('qualified') or key == 'calibrated'))

    def test_adjacent_holds_distinguish_overlap_reversal_enclosure_and_node_identity(self):
        for code, field, value, pair, status in (
                ('0500', 'timestamp_ns', 1080, 7, 'overlap'),
                ('0500', 'timestamp_ns', 1070, 7, 'reversed'),
                ('0504', 'timestamp_ns', 1085, 8, 'reversed'),
                ('0504', 'timestamp_ns', 1090, 8, 'overlap'),
                ('0500', 'timestamp_ns', 5000, 7, 'outside_enclosure'),
                ('0204', 'boot_id', 'foreign', 7, 'held_identity'),
                ('0204', 'node_uid', 'foreign', 7, 'held_identity'),
                ('0204', 'timestamp_ns', True, 7, 'held_identity')):
            with self.subTest(code=code, field=field, value=value):
                operands = self.staged()
                operands['staged']['one'][code][field] = value
                report = trace._r04_adjacent_stages(**operands)
                self.assertEqual((report['ordered_pods'], report['held_pods']), (1, 1))
                self.assertEqual(report['pods'][0]['intervals'][pair]['status'], status)
                self.assertEqual(len(report['pods'][0]['boundaries']), 14)
                self.assertEqual(len(report['pods'][0]['intervals']), 13)
                self.assertTrue(report['pods'][0]['holds'])
                self.assertEqual(report['pods'][1]['status'], 'ordered')

    def test_deployment_csv_keeps_origin_and_signed_owner_bounds(self):
        slots = dict(zip(trace.R04_CLOUD_SLOTS,
                         trace._r04_adjacent_stages(**self.staged())['pods'][0]['boundaries']))
        slots['kubectl_parsed']['interval'].update(lower_ns=99, upper_ns=105)
        rows = [{'pod_uid': str(index), 'pod_name': 'pod-'+str(index),
                 'container_id': f'{index+100:064x}', 'sandbox_id': f'{index+200:064x}',
                 'slots': deepcopy(slots)} for index in range(100)]
        report = {'run_id': 'fixture-run', 'causal': {'status': 'verified',
                  'reference': {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner-boot'}},
                  'phase_export': {'cloud': {'status': 'identity_verified',
                  'slot_order': list(trace.R04_CLOUD_SLOTS), 'rows': rows}}}
        bounds = list(csv.DictReader(trace._r04_deployment_bounds_csv(report).splitlines()))
        self.assertEqual(len(bounds), 1400)
        self.assertEqual((bounds[0]['marker'], bounds[0]['elapsed_lower_ns'],
                          bounds[0]['elapsed_upper_ns']), ('0400', '0', '0'))
        self.assertEqual((bounds[1]['elapsed_lower_ns'], bounds[1]['elapsed_upper_ns']),
                         ('-3', '5'))
        self.assertEqual(bounds[1]['event_file_sha256'], 'a'*64)
        self.assertEqual(bounds[1]['owner_boot_id'], 'owner-boot')
        self.assertEqual(bounds[1]['scientific_qualified'], 'false')
        rows[1]['slots']['kubectl_start']['interval']['upper_ns'] += 1
        with self.assertRaisesRegex(ValueError, 'common 0400 origin'):
            trace._r04_deployment_bounds_csv(report)
        rows[1]['slots']['kubectl_start']['interval']['upper_ns'] -= 1
        del rows[1]['slots']['started_application']
        with self.assertRaisesRegex(ValueError, 'slot set differs'):
            trace._r04_deployment_bounds_csv(report)

    def test_os_resource_csv_preserves_exact_operands_without_crossing_window_or_gap(self):
        second = 10**9
        submission = {'file': 'native-origin', 'file_sha256': 'a'*64, 'line': 1,
                      'raw_sha256': 'b'*64, 'timestamp_ns': 2*second, 'vm_id': 1}
        origin = {'status': 'enclosed', 'code': '0400', 'clock_id': 'node-1',
                  'node_uid': 'controller-uid', 'boot_id': 'controller-boot',
                  'timestamp_ns': 2*second, 'source': deepcopy(submission),
                  'interval': {'lower_ns': 2*second, 'upper_ns': 2*second+1, 'raw_ns': 2*second}}
        attempts = list(range(1, 8))
        samples, artifacts = [], {}

        def command(serial):
            label = f'command-{serial:04d}'
            path = f'benchmark/{label}.stdout'
            artifacts[label+'.stdout'] = {'path': path, 'sha256': 'sha256:'+'c'*64}
            return {'receipt': label, 'streams': {'stdout': path}}

        cutoff_command = command(100)
        for attempt, position in zip(attempts, (second+1, 3*second, 4*second, 4*second+100,
                                                5*second, 204*second-30, 204*second+5)):
            sample = {'owner_before_ns': position, 'owner_after_ns': position+20,
                      'commands': [command(attempt*10+index) for index in range(8)],
                      'identities': {'nodes': {}}}
            for role in ('controller', 'worker'):
                boot = role+'-boot'
                sample['identities']['nodes'][role] = {'node_uid': role+'-uid', 'boot_id': boot}
                sample[('worker_' if role == 'worker' else '')+'os_units'] = {
                    'clock_ticks_per_second': 100}
                sample[role+'_os'] = {'boot_id': boot, 'cpu_ticks': [
                    attempt, 0, 0, 4*attempt, attempt, 0, 0, 0, 2*attempt, 3*attempt],
                    'free_mem_row_bytes': [100, 2*attempt, 0, 0, 0, 0],
                    'read_brackets': {'stat': [10*attempt, 100*attempt, 100*attempt+1, 10*attempt+1],
                                      'free': [10*attempt+2, 100*attempt+2,
                                               100*attempt+3, 10*attempt+3]}}
            samples.append(sample)
        reference = {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner-boot'}
        identities = [{'pod_uid': str(index)} for index in range(100)]
        stages = [{**row, 'boundaries': [deepcopy(origin)]} for row in identities]
        coverage = {'run_id': 'fixture', 'pods': identities, 'submission': submission,
                    'causal': {'status': 'verified', 'reference': reference,
                        'stages': {'kind': 'KataR04AdjacentStageBounds', 'pods': stages,
                                   'ordered_pods': 98, 'held_pods': 2}},
                    'phase_export': {'cloud': {'status': 'held', 'rows': []}},
                    'resource_replay': {'status': 'observations_verified', 'samples': samples,
                        'sample_attempts': attempts, 'owner_clock': reference['clock'],
                        'owner_boot_id': reference['boot_id'], 'clock_window': {
                            'samples': [{'sample': i, 'owner_enclosed': True} for i in attempts],
                            'historical_cutoff': {'status': 'right_edge_observed',
                                'right_edge_attempt': 7, 'cutoff_begin_owner_ns': 204*second,
                                'cutoff_end_owner_ns': 204*second+4, 'candidate': {
                                    'command': cutoff_command['receipt'],
                                    'owner_before_ns': 4*second, 'owner_after_ns': 4*second+4}}}}}
        rows = list(csv.DictReader(resource_replay.os_resource_csv(coverage, artifacts).splitlines()))
        self.assertEqual(len(rows), 18)
        cpu = [row for row in rows if row['metric'] == 'cpu_nonidle_ticks']
        self.assertEqual({(row['start_attempt'], row['end_attempt']) for row in cpu},
                         {('2', '3'), ('3', '4'), ('4', '5'), ('5', '6')})
        self.assertTrue(all((row['numerator'], row['denominator']) == ('2', '6')
                            for row in cpu))
        memory = [row for row in rows if row['metric'] == 'free_used_bytes']
        self.assertEqual({row['end_attempt'] for row in memory}, {'2', '3', '4', '5', '6'})
        self.assertEqual((memory[0]['numerator'], memory[0]['denominator']), ('4', '100'))
        self.assertEqual(memory[0]['end_stdout_sha256'], 'c'*64)
        self.assertTrue(all(row['scientific_qualified'] == 'false' for row in rows))
        for failure in ('identity', 'absent', 'duplicate', 'interval', 'source', 'clock', 'time'):
            tampered = deepcopy(coverage)
            stage = tampered['causal']['stages']['pods'][1]
            point = stage['boundaries'][0]
            if failure == 'identity':
                stage['pod_uid'] = 'foreign'
            elif failure == 'absent':
                stage['boundaries'].clear()
            elif failure == 'duplicate':
                stage['boundaries'].append(deepcopy(point))
            elif failure == 'interval':
                point['interval']['upper_ns'] += 1
            elif failure == 'source':
                point['source']['raw_sha256'] = 'd'*64
            elif failure == 'clock':
                point['clock_id'] = 'node-2'
            else:
                tampered['submission']['timestamp_ns'] += 1
            with self.subTest(failure=failure), self.assertRaisesRegex(ValueError, '0400'):
                resource_replay.os_resource_csv(tampered, artifacts)
        replay = coverage['resource_replay']
        replay['owner_boot_id'] = 'other'
        with self.assertRaisesRegex(ValueError, 'owner clock'):
            resource_replay.os_resource_csv(coverage, artifacts)
        replay['owner_boot_id'] = reference['boot_id']
        cutoff = replay['clock_window'].pop('historical_cutoff')
        with self.assertRaisesRegex(ValueError, 'needs the V3 cutoff'):
            resource_replay.os_resource_csv(coverage, artifacts)
        replay['clock_window']['historical_cutoff'] = cutoff
        replay['status'] = 'observations_with_gaps'
        with self.assertRaisesRegex(ValueError, 'complete authenticated resource replay'):
            resource_replay._resource_export(coverage, artifacts)
        self.assertEqual(rows, list(csv.DictReader(
            resource_replay.os_resource_csv(coverage, artifacts).splitlines())))
        replay.update(status='held', timeout_gaps=[4])
        attempts.remove(4)
        del samples[3]
        del replay['clock_window']['samples'][3]
        with self.assertRaisesRegex(ValueError, 'complete authenticated resource replay'):
            resource_replay.os_resource_csv(coverage, artifacts)

    def test_kata_operands_csv_joins_reversed_trace_input_and_holds_the_span_clock(self):
        slots = dict(zip(trace.R04_CLOUD_SLOTS,
                         trace._r04_adjacent_stages(**self.staged())['pods'][0]['boundaries']))
        cloud_rows, kata_rows = [], []
        for index in range(100):
            identity = {'pod_uid': f'pod-{index:03}', 'pod_name': 'name-'+str(index),
                        'container_id': f'{index+100:064x}', 'sandbox_id': f'{index+200:064x}'}
            cloud_rows.append({**identity, 'slots': deepcopy(slots)})
            operands = {f'T{ordinal}': {
                'span_id': f'span-{index}-{ordinal}', 'operation': f'operation-{ordinal}',
                'edge': 'start', 'start_time_us': 100+ordinal, 'duration_us': 0,
                'timestamp_us': 100+ordinal} for ordinal in range(5)}
            kata_rows.append({**identity, 'trace_id': f'{index+1:032x}', 'operands': operands,
                'slots': {name: {'before': f'T{ordinal}', 'after': f'T{ordinal+1}', 'raw_delta_us': 1,
                                 'timestamp_us': 101+ordinal}
                          for ordinal, name in enumerate(trace.R04_KATA_SLOTS)},
                'source': {'file': 'native', 'file_sha256': '1'*64, 'response_index': index,
                           'body_sha256': '2'*64, 'trace_sha256': '3'*64, 'request_file': 'stdin',
                           'request_sha256': '4'*64, 'command_line': 10,
                           'command_raw_sha256': '5'*64, 'commands_file': 'commands.jsonl',
                           'commands_sha256': '6'*64}})
        kata_rows.reverse()
        report = {'run_id': 'fixture', 'causal': {'status': 'verified', 'reference': {
            'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner-boot'}}, 'phase_export': {
                'cloud': {'status': 'identity_verified', 'rows': cloud_rows,
                          'slot_order': list(trace.R04_CLOUD_SLOTS)},
                'kata': {'status': 'identity_verified', 'rows': kata_rows,
                         'slot_order': list(trace.R04_KATA_SLOTS), 'jaeger_query': 'raw'}}}
        rows = list(csv.DictReader(trace._r04_kata_operands_csv(report).splitlines()))
        self.assertEqual(len(rows), 800)
        self.assertEqual([row['slot'] for row in rows[:8]], [
            'kubelet_pod_received', 'kubelet_created_cgroup', 'kubelet_mounted_volume',
            *trace.R04_KATA_SLOTS, 'started_application'])
        self.assertEqual(rows[0]['origin_marker'], '0400')
        self.assertNotEqual(rows[0]['elapsed_lower_ns'], '')
        self.assertEqual(rows[3]['trace_id'], f'{1:032x}')
        self.assertEqual(rows[3]['before_span_id'], 'span-0-0')
        self.assertEqual(rows[3]['raw_delta_us'], '1')
        self.assertEqual(rows[3]['response_index'], '0')
        self.assertEqual(rows[3]['elapsed_lower_ns'], '')
        self.assertEqual(rows[3]['scientific_qualified'], 'false')
        kata_rows[0]['sandbox_id'] = 'foreign'
        with self.assertRaisesRegex(ValueError, 'Kata export Pod identity differs'):
            trace._r04_kata_operands_csv(report)
        report['phase_export']['kata'].pop('jaeger_query')
        with self.assertRaisesRegex(ValueError, 'raw Jaeger'):
            trace._r04_kata_operands_csv(report)

    def fixture(self, root, fault=None):
        result, paths = fixtures.KataOfflineCoverageTests().bundle_fixture(root)
        documents = {}
        def add(role, value):
            paths[role] = 'benchmark/timing-inputs/'+role
            documents[role] = value
            return paths[role]
        origin = analysis.timestamp('2026-11-24T00:00:00Z')
        pins = {}
        for vm_id, node, boot in ((1, 'controller-node', 'controller-boot'),
                                  (2, 'worker-node', 'worker-boot')):
            clock = observation('node-'+str(vm_id), node, boot)
            clock['run_id'] = 'fixture'
            for row in clock['samples']:
                reply = json.loads(row['response'])
                reply['wall_ns'] += origin
                row['response'] = json.dumps(reply)+'\n'
            for key in ('ready', 'final'):
                clock[key]['wall_ns'] += origin
                clock[key+'_raw'] = json.dumps(clock[key])+'\n'
            role = 'clock-node-'+str(vm_id)+'.json'
            path = add(role, clock)
            raw = analysis.encode(clock)
            pins['node-'+str(vm_id)] = {'path': path, 'bytes': len(raw),
                                        'sha256': analysis.sha(raw)}
        completed = json.loads((root/paths['measured.completed.json']).read_bytes())
        starts = {}
        for offset in range(0, 100, 16):
            batch = []
            role = 'start-batch-'+str(offset)+'.json'
            batch_path = add(role, {'boot_id': 'worker-boot', 'logs': batch})
            for row in completed['pods'][offset:offset+16]:
                metadata, current = row['pod']['metadata'], row['cri']
                uid = metadata['uid']
                raw = (root/paths['measured-'+uid+'.application.cri']).read_bytes()
                path = '/var/log/pods/default_'+metadata['name']+'_'+uid+'/empty/0.log'
                batch.append({'path': path, 'device': 1, 'inode': 2, 'bytes': len(raw),
                              'sha256': analysis.sha(raw),
                              'data': base64.b64encode(raw).decode()})
                file = add('start-'+uid+'.cri', raw)
                starts[uid] = {**current, 'path': path, 'line': 1, 'raw_sha256': analysis.sha(
                    raw.splitlines()[0]), 'file': file, 'file_sha256': analysis.sha(raw),
                    'native_read': {'file': batch_path},
                    'owner_before_ns': 7300000000, 'owner_after_ns': 7400000000}
            for row in starts.values():
                if row['native_read']['file'] == batch_path:
                    row['native_read']['file_sha256'] = analysis.sha(
                        analysis.encode(documents[role]))
        causal = {'kind': 'KataR04RawCausalInputs', 'complete': True, 'errors': [],
                  'starts': starts, 'clock_files': pins, 'read_bytes': 100*len(raw),
                  'attempts': dict.fromkeys(starts, 1), 'batch_commands': 7,
                  'clock_qualified': False, 'timing_qualified': False,
                  'fourteen_stages_qualified': False, 'csv_families_qualified': False}
        commands = [json.loads(line) for line in (root/paths['commands.jsonl']).read_bytes()
                    .splitlines()]
        for index, offset in enumerate(range(0, 100, 16), 2001):
            prefix = 'command-'+str(index)
            document = documents['start-batch-'+str(offset)+'.json']
            commands.append({'receipt': prefix, 'vm_id': 2, 'returncode': 0,
                'argv': ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', START_LOG_BATCH]})
            add(prefix+'.stdin', {'paths': [row['path'] for row in document['logs']]})
            add(prefix+'.stdout', analysis.encode(document))
            add(prefix+'.stderr', b'')
        documents['commands.jsonl'] = b''.join(analysis.encode(command) for command in commands)
        add('causal-inputs.json', causal)
        # The public role is independent of the portable path selected by the driver.
        paths['causal-inputs.json'] = 'benchmark/timing-inputs/causal-inputs.json'
        if fault:
            fault(causal, documents)
        for role, value in documents.items():
            raw = value if isinstance(value, bytes) else analysis.encode(value)
            (root/paths[role]).write_bytes(raw)
        (root/'result.json').unlink()
        result_bundle.write_result_bundle(root, result=result, expected_artifact_roles=tuple(paths),
                                         artifact_paths=paths)

    def test_native_causal_integrity_replays_after_move_without_scientific_claims(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            self.fixture(root)
            coverage = trace.r04_coverage(root)
            self.assertEqual(coverage['causal']['status'], 'verified')
            self.assertNotIn('stages', coverage['causal'])
            self.assertEqual(len(coverage['causal']['starts']), 100)
            self.assertEqual(coverage['causal']['starts'][0]['interval']['raw_ns'],
                             analysis.timestamp('2026-11-24T00:00:01Z'))
            for key in ('clock_qualified', 'timing_qualified', 'fourteen_stages_qualified',
                        'csv_families_qualified'):
                self.assertFalse(coverage[key])
            moved = root.with_name('moved')
            root.rename(moved)
            self.assertEqual(trace.r04_coverage(moved), coverage)

    def test_optional_causal_budget_holds_after_identity_coverage_is_authenticated(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            complete = trace.r04_coverage(root)
            with patch.object(trace, 'R04_READ_CAP', complete['selected_read_bytes']-100):
                held = trace.r04_coverage(root)
            self.assertEqual(held['applications'], 100)
            self.assertEqual(held['causal']['status'], 'held')
            self.assertIn('bound', held['causal']['errors'][0]['detail'])

    def test_rehashed_clock_native_batch_and_shared_reference_identity_are_verified(self):
        def clock_fault(field, value):
            def fault(causal, documents):
                document = documents['clock-node-1.json']
                document[field] = value
                if field == 'reference':
                    document['owner_boot_id_after'] = value['boot_id']
                raw = analysis.encode(document)
                causal['clock_files']['node-1'].update(bytes=len(raw), sha256=analysis.sha(raw))
            return fault
        def native_boot(causal, documents):
            document = documents['start-batch-0.json']
            document['boot_id'] = 'other'
            for start in causal['starts'].values():
                if start['native_read']['file'].endswith('/start-batch-0.json'):
                    start['native_read']['file_sha256'] = analysis.sha(analysis.encode(document))
        faults = [clock_fault('run_id', 'other'), clock_fault('node_uid', 'other'),
                  clock_fault('observer_source_sha256', 'f'*64),
                  clock_fault('reference', {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'other'}),
                  native_boot]
        for index, fault in enumerate(faults):
            with self.subTest(fault=index), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.fixture(root, fault)
                coverage = trace.r04_coverage(root)
                self.assertEqual(coverage['applications'], 100)
                self.assertEqual(coverage['causal']['status'], 'held')

    def test_authenticated_alias_substitution_and_changed_final_start_hash_are_held(self):
        def alias_fault(causal, documents):
            document = documents['start-batch-0.json']
            document['substituted'] = True
            for start in causal['starts'].values():
                if start['native_read']['file'].endswith('/start-batch-0.json'):
                    start['native_read']['file_sha256'] = analysis.sha(analysis.encode(document))
        def marker_fault(causal, documents):
            raw = b'2026-11-24T00:00:02Z stdout F Start the application\n'
            start = causal['starts']['pod-1']
            start.update(file_sha256=analysis.sha(raw), raw_sha256=analysis.sha(raw.rstrip(b'\n')))
            documents['start-pod-1.cri'] = raw
            document = documents['start-batch-0.json']
            document['logs'][0].update(bytes=len(raw), sha256=analysis.sha(raw),
                                        data=base64.b64encode(raw).decode())
            updated = analysis.encode(document)
            documents['command-2001.stdout'] = updated
            for row in causal['starts'].values():
                if row['native_read']['file'].endswith('/start-batch-0.json'):
                    row['native_read']['file_sha256'] = analysis.sha(updated)
        for fault in (alias_fault, marker_fault):
            with self.subTest(fault=fault.__name__), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.fixture(root, fault)
                coverage = trace.r04_coverage(root)
                self.assertEqual(coverage['applications'], 100)
                self.assertEqual(coverage['causal']['status'], 'held')

    def test_partial_and_rehashed_causal_faults_hold_without_losing_identity_coverage(self):
        faults = [lambda c, d: c.update(complete=False),
                  lambda c, d: c['errors'].append({'type': 'TimeoutError'}),
                  lambda c, d: c['starts'].pop('pod-1'),
                  lambda c, d: c['clock_files']['node-1'].update(sha256='f'*64),
                  lambda c, d: c['starts']['pod-1'].update(container_attempt=1),
                  lambda c, d: c['starts']['pod-1'].update(owner_after_ns=10000000000),
                  lambda c, d: c['starts']['pod-1'].update(owner_before_ns=True),
                  lambda c, d: c['starts']['pod-1']['native_read'].update(file_sha256='f'*64),
                  lambda c, d: c['starts']['pod-1'].update(raw_sha256='f'*64),
                  lambda c, d: c['starts']['pod-1'].update(line=2)]
        for index, fault in enumerate(faults):
            with self.subTest(fault=index), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.fixture(root, fault)
                coverage = trace.r04_coverage(root)
                self.assertEqual(coverage['applications'], 100)
                self.assertEqual(coverage['causal']['status'], 'held')
                self.assertTrue(coverage['causal']['errors'])
