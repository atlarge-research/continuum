"""Exact source-selected local clock witness and private artifact admission."""

import copy
import unittest

from modules.benchmarks.empty_kata import clock_witness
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
