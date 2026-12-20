"""Exact source-selected local clock witness and private artifact admission."""

import copy
import json
from pathlib import Path
import unittest
from unittest import mock

from modules.benchmarks.empty_kata import clock_replay, clock_witness, descriptor, runtime
from modules.software.kube_kata import artifact

BOOT = '2ce7335e-6c46-4d21-8786-a64532427d56'
NONCE = 'a'*32
SID = 'b'*64
CID = 'c'*64
TIME = 1_796_052_002_000_000_000


def fixture():
    """Include one source span shared by a selected Start and an End."""
    identity = f'{NONCE},{BOOT},72,2048,{SID}'
    proof = {'current': {'container_id': CID, 'sandbox_id': SID}, 'processes': {
        'boot_id': BOOT, 'shim': {'pid': 72, 'start_ticks': 2048,
            'executable': artifact.WITNESS_EXECUTABLE,
            'executable_sha256': artifact.WITNESS_SHA256}}}
    result, operands = [], {}
    rows = {'T0': ('rootSpan', 'start', 0), 'T1': ('StartVM', 'start', 5000),
            'T2': ('StartVM', 'end', 5000), 'T3': ('connect', 'end', 10000),
            'T4': ('ttrpc.StartContainer', 'end', 15000)}
    for key, (name, edge, delta) in rows.items():
        span_id = 'b'*15+str(delta//5000)
        start, duration, mono = TIME+delta, 1327, 100000+delta
        operands[key] = {'span_id': span_id, 'operation': name, 'edge': edge,
                         'start_time_us': start//1000, 'duration_us': duration//1000,
                         'timestamp_us': start//1000+(duration//1000 if edge=='end' else 0)}
        if key == 'T2':
            continue
        values = {'version': '1', 'identity': identity, 'start_ns': start,
                  'end_ns': start+duration, 'duration_ns': duration,
                  'start_bracket': f'{mono-10},{mono},{start-10},{start+10},{mono+10},{mono+20}',
                  'end_bracket': f'{mono+1310},{mono+1320},{start+2000},{start+2010},'
                                 f'{mono+1340},{mono+1350}'}
        if key == 'T4':
            values['start_request_cid'] = CID
        tags = [{'key': 'r04.witness.'+field, 'type': 'int64' if isinstance(value, int)
                 else 'string', 'value': str(value) if isinstance(value, int)
                 and value > 2**53-1 else value} for field, value in values.items()]
        result.append({'spanID': span_id, 'operationName': name, 'tags': tags})
    return {'data': [{'traceID': 'd'*32, 'spans': result}]}, operands, proof


class ShimClockWitnessTests(unittest.TestCase):
    """Join the exact source bracket to previously authenticated native Kata identities."""

    def test_end_witness_preserves_synthesized_end_and_separate_realtime(self):
        """Use the exact original Go duration alongside independently sampled wall clocks."""
        raw, operands, proof = fixture()
        report = clock_witness.verify(raw, operands, proof, NONCE)
        self.assertEqual(report['kind'], 'R04KataLocalShimClockWitness')
        self.assertEqual(report['shim']['pid'], 72)
        end = report['operands']['T4']
        self.assertEqual(end['sdk_timestamp_ns'], TIME+15000+1327)
        self.assertEqual(end['witness_realtime_ns'], [TIME+17000, TIME+17010])
        self.assertTrue(end['sdk_timestamp_ns'] < end['witness_realtime_ns'][0])

    def test_wrong_rpc_clock_or_process_cannot_qualify(self):
        """Reject changed provenance, wrong request IDs and noncanonical Jaeger tag framing."""
        source, operands, proof = fixture()
        for key, value in (('start_request_cid', SID), ('start_ns', TIME), ('duration_ns', True),
                           ('start_ns', '0'+str(TIME+15000)), ('duration_ns', '1327'),
                           ('identity', f'{NONCE},{BOOT},73,2048,{SID}'),
                           ('end_bracket', '1,2,3,4,5,6')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                raw = copy.deepcopy(source)
                target = raw['data'][0]['spans'][-1]['tags']
                next(row for row in target if row['key'] == 'r04.witness.'+key)['value'] = value
                clock_witness.verify(raw, operands, proof, NONCE)
        with self.assertRaises(ValueError):
            clock_witness.verify(source, operands, proof, 'e'*32)
        with self.assertRaises(ValueError):
            target = source['data'][0]['spans'][-1]['tags']
            target.append(target[0])
            clock_witness.verify(source, operands, proof, NONCE)

    def test_exact_clock_asset_is_opt_in(self):
        """Keep private artifact admission on the exact immutable variant."""
        selected = {'path': '/operator/kata-shim-clock-witness', 'sha256': artifact.WITNESS_SHA256}
        self.assertEqual(artifact.resolve_clock_witness(selected), selected)
        for bad in ({**selected, 'sha256': '0'*64}, {**selected, 'path': '/a/../b'},
                    {**selected, 'path': './file'}, {**selected, 'nonce': NONCE}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                artifact.resolve_clock_witness(bad)

    def test_hundred_witness_holds_bad_or_reused_shim_and_retains_good_pods(self):
        """A malformed witness should leave unrelated raw anchors and evidence available."""
        run = runtime._Run(  # pylint: disable=protected-access
            Path(NONCE), None, None, None, '', '', {}, '', '',
            shim_path=artifact.WITNESS_EXECUTABLE)
        run.proofs = {str(index): {'current': {'container_id': str(index),
                      'sandbox_id': str(index+100)}, 'index': index} for index in range(100)}
        evidence = {}

        def documents(paths):
            return [{'data': [path]} for path in paths]

        def anchor(_document, cid, sid):
            return {'trace_id': f'{int(cid):032x}', 'span_id': 'a'*16,
                    'container_id': cid, 'sandbox_id': sid}

        def verify(_document, _operands, proof, nonce):
            self.assertEqual(nonce, NONCE)
            index = proof['index']
            if index == 0:
                raise ValueError('Kata StartContainer request CID differs')
            return {'boot_id': BOOT, 'trace_id': f'{index:032x}',
                    'shim': {'pid': max(0, index-2)+72, 'start_ticks': 2048}}

        def save(name, raw):
            evidence[name] = json.loads(raw)

        with (mock.patch.object(run, 'collector') as collector,
              mock.patch.object(run, 'trace_documents', side_effect=documents),
              mock.patch.object(run, 'save', side_effect=save),
              mock.patch.object(runtime.trace, 'anchor', side_effect=anchor),
              mock.patch.object(runtime.trace, 'kata_startup_operands', return_value={}),
              mock.patch.object(clock_witness, 'verify', side_effect=verify) as witness,
              self.assertRaisesRegex(ValueError, 'Incomplete hundred-Pod')):
            run.traces_hundred()
        self.assertEqual(witness.call_count, 100)
        self.assertEqual(collector.call_count, 2)
        self.assertEqual(run.trace_count, 100)
        self.assertEqual(set(evidence['trace-proof.json']['pods']), set(run.proofs))
        captured = evidence['clock-witness.json']
        self.assertEqual(set(captured['pods']), set(run.proofs)-{'0', '2'})
        self.assertEqual(set(captured['failures']), {'0', '2'})
        self.assertFalse(captured['owner_clock_aligned'])

    def test_hundred_witness_keeps_partial_evidence_on_raw_read_failure(self):
        """Earlier accepted rows should survive a later timeout in the same trace collection."""
        run = runtime._Run(  # pylint: disable=protected-access
            Path(NONCE), None, None, None, '', '', {}, '', '',
            shim_path=artifact.WITNESS_EXECUTABLE)
        run.proofs = {str(index): {'current': {'container_id': str(index),
                      'sandbox_id': str(index+100)}} for index in range(100)}
        selected = {'trace_id': 'd'*32, 'span_id': 'a'*16,
                    'container_id': '0', 'sandbox_id': '100'}
        witness = {'boot_id': BOOT, 'trace_id': selected['trace_id'],
                   'shim': {'pid': 72, 'start_ticks': 2048}}
        evidence = {}

        def save(name, raw):
            evidence[name] = json.loads(raw)

        with (mock.patch.object(run, 'collector'),
              mock.patch.object(run, 'trace_documents', side_effect=[
                  [{'data': [{}]}, *[{'data': []} for _ in range(99)]],
                  [{'data': [{}]}], TimeoutError('raw trace timed out')]),
              mock.patch.object(run, 'save', side_effect=save),
              mock.patch.object(runtime.time, 'sleep'),
              mock.patch.object(runtime.trace, 'anchor', return_value=selected),
              mock.patch.object(runtime.trace, 'kata_startup_operands', return_value={}),
              mock.patch.object(clock_witness, 'verify', return_value=witness),
              self.assertRaisesRegex(TimeoutError, 'raw trace timed out')):
            run.traces_hundred()
        self.assertEqual(run.trace_count, 1)
        self.assertEqual(evidence['trace-proof.json']['pods'], {'0': selected})
        self.assertEqual(evidence['clock-witness.json']['pods'], {'0': witness})
        self.assertEqual(set(evidence['clock-witness.json']['failures']), set(run.proofs)-{'0'})


class ClockReplayTests(unittest.TestCase):
    """Check finite witness projection without assuming synchronized wall clocks."""

    def setUp(self):
        raw, operands, proof = fixture()
        self.witness = clock_witness.verify(raw, operands, proof, NONCE)
        self.observers = {
            label: {'reference': {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner'},
                    'boot_id': BOOT, 'node_uid': 'worker', 'clock_id': 'node-2',
                    'samples': [
                        {'wall_ns': TIME-100, 'before_ns': left, 'after_ns': left+1},
                        {'wall_ns': TIME+20000, 'before_ns': right-1, 'after_ns': right}]}
            for label, left, right in [('causal', 10, 90), ('resource', 20, 100)]}

    def test_intersection_uses_observed_brackets_and_signed_raw_durations(self):
        """Keep SDK arithmetic separate, preserving uncertainty at both ends."""
        result = clock_replay.project(self.witness, self.observers)
        end = result['projection']['T4']
        self.assertFalse(end['sdk_in_observed_realtime_bracket'])
        self.assertEqual(end['owner_bounds_ns'], [20, 90])
        self.assertEqual(end['owner_enclosures']['causal']['lower_ns'], 10)
        self.assertEqual(end['owner_enclosures']['resource']['upper_ns'], 100)
        self.assertEqual(result['worker_monotonic_raw_edges']['T0→T1'],
                         {'lower_ns': 4970, 'upper_ns': 5030, 'strictly_ordered': True})
        self.witness['operands']['T1']['witness_monotonic_raw_ns'] = [99980, 100005]
        edge = clock_replay.project(self.witness, self.observers)['worker_monotonic_raw_edges']
        self.assertEqual(edge['T0→T1'],
                         {'lower_ns': -40, 'upper_ns': 15, 'strictly_ordered': False})

    def test_each_endpoint_must_be_observed_on_matching_clocks(self):
        """Reject conflicting sources and observations outside either finite window."""
        for key, value in [('boot_id', 'other'), ('node_uid', 'other'), ('clock_id', 'node-1'),
                           ('reference', {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'new'})]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                observers = copy.deepcopy(self.observers)
                observers['resource'][key] = value
                clock_replay.project(self.witness, observers)
        with self.assertRaises(ValueError):
            clock_replay.project(self.witness, {'causal': self.observers['causal']})
        self.observers['resource']['samples'][0]['before_ns'] = 91
        self.observers['resource']['samples'][0]['after_ns'] = 92
        with self.assertRaisesRegex(ValueError, 'disjoint'):
            clock_replay.project(self.witness, self.observers)
        self.observers['resource']['samples'][0]['wall_ns'] = TIME
        with self.assertRaisesRegex(ValueError, 'outside'):
            clock_replay.project(self.witness, self.observers)

    def test_reused_shim_or_changed_witness_is_rejected(self):
        """Bind one native process generation per sandbox and rederive every field."""
        seen = set()
        clock_replay.check_record(self.witness, self.witness, seen)
        with self.assertRaisesRegex(ValueError, 'reused'):
            clock_replay.check_record(self.witness, self.witness, seen)
        changed = copy.deepcopy(self.witness)
        changed['operands']['T0']['sdk_timestamp_ns'] += 1
        with self.assertRaisesRegex(ValueError, 'differs'):
            clock_replay.check_record(self.witness, changed, set())

    def test_missing_portable_result_is_held(self):
        """A missing invocation never becomes a calibrated observation."""
        report = clock_replay.replay(Path(__file__)/'absent')
        self.assertEqual(report['status'], 'held')
        self.assertTrue(report['holds'])
        self.assertFalse(report['scientific_qualified'])

    def test_native_batches_bind_exact_worker_commands_and_unique_pids(self):
        """One process record per measured VMM is required before projecting clocks."""
        ledger, files = {}, {}
        for index in range(10):
            name = f'command-{index:04d}'
            ledger[name] = {
                'vm_id': 2, 'returncode': 0,
                'argv': ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', runtime.trace.NATIVE]}
            pids = list(range(100+index*10, 110+index*10))
            files[name+'.stdin'] = {'pids': pids}
            files[name+'.stdout'] = [{'vmm': {'pid': pid}} for pid in pids]
        inputs = mock.Mock()
        inputs.document.side_effect = files.__getitem__
        inputs.read.return_value = b''
        processes = clock_replay._processes  # pylint: disable=protected-access
        self.assertEqual(set(processes(inputs, ledger, 2)), set(range(100, 200)))
        for key, value in [('vm_id', 1), ('returncode', False), ('argv', ['other'])]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                altered = copy.deepcopy(ledger)
                altered['command-0000'][key] = value
                processes(inputs, altered, 2)
        files['command-0001.stdin']['pids'][0] = 100
        with self.assertRaisesRegex(ValueError, 'response differs'):
            processes(inputs, ledger, 2)
        files['command-0001.stdout'][0]['vmm']['pid'] = 100
        with self.assertRaisesRegex(ValueError, 'PID reused'):
            processes(inputs, ledger, 2)

    def test_conflicting_endpoint_holds_even_if_whole_windows_overlap(self):
        """A narrow exact sample at either edge can disprove a wider enclosure."""
        for index, stamp in enumerate(self.witness['operands']['T0']['witness_realtime_ns']):
            with self.subTest(edge=index), self.assertRaisesRegex(ValueError, 'disjoint'):
                clocks = copy.deepcopy(self.observers)
                for label, start in [('causal', 30), ('resource', 50)]:
                    clocks[label]['samples'].insert(
                        1, {'wall_ns': stamp, 'before_ns': start, 'after_ns': start+1})
                clock_replay.project(self.witness, clocks)

    def test_worker_observation_matches_the_locked_workload(self):
        """Reject a substituted repository even if its image has the same digest."""
        config = {'kata_artifact': {'archive': '/archive', 'sha256': artifact.RELEASE_SHA256}}
        software = {'modules': [{'config': config}]}
        inputs = mock.Mock()
        inputs.lock.return_value = json.dumps({'payload': {'settings': {'software': software}}})
        inputs.document.side_effect = {
            'measured.completed.json': {'pods': [{'pod': {'spec': {'nodeName': 'worker'}}}]},
            'runtime-proof.json': {'pods': [{'current': {'pod_uid': 'pod'}}]}}.__getitem__
        pin = descriptor.IMAGE_PIN
        image = {**pin, 'role': 'worker', 'vm_id': 2, 'observed_image_id': pin['config_digest']}
        inputs.receipt = {'observed_images': [image]}
        verify = clock_replay._worker_proofs  # pylint: disable=protected-access
        self.assertIn('pod', verify(inputs, 2, 'worker'))
        other = 'example.com/other@'+pin['source_ref'].split('@')[1]
        for key, value in [('source_ref', other), ('config_digest', 'sha256:'+'1'*64),
                           ('observed_image_id', 'sha256:'+'2'*64)]:
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, 'image'):
                inputs.receipt['observed_images'] = [{**image, key: value}]
                verify(inputs, 2, 'worker')
