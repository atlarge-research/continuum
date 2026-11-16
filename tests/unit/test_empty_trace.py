"""R03 adapter tests use synthetic parser fixtures, never native evidence."""

# pylint: disable=missing-class-docstring,missing-function-docstring

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.unit.test_columbo_analysis import correlated_fixture
from modules.benchmarks.empty import trace


class EmptyTraceTests(unittest.TestCase):
    def test_current_chain_without_clock_evidence_is_retained_and_held(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof, _ = correlated_fixture(root)
            result = trace.annotate(root, manifest, {**proof, 'clocks': {}})
            self.assertFalse(result['analysis_complete'])
            self.assertFalse(result['qualified'])
            self.assertIn('correlation', result)
            self.assertEqual(len(result['events']), 9)
            self.assertTrue(all(row['offset_ns'] is None for row in result['timings']))
            self.assertIn('controller_read_workload (s)',
                          (root/'timings.csv').read_text())

    def test_adapter_uses_existing_result_chain_and_preserves_rejected_operands(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof, _ = correlated_fixture(root)
            original = (root/'controller.log').read_bytes()
            proof['current_cri']['sandbox_id'] = 'other-sandbox'
            result = trace.annotate(root, manifest, proof)
            self.assertFalse(result['analysis_complete'])
            self.assertEqual((root/'controller.log').read_bytes(), original)
            self.assertTrue(result['events'])
            self.assertTrue(result['holds'])

    def test_preexisting_clock_records_are_never_inferred_or_repaired(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof, _ = correlated_fixture(root)
            before = copy.deepcopy(proof['clocks'])
            result = trace.annotate(root, manifest, proof)
            self.assertTrue(result['analysis_complete'], result['holds'])
            self.assertFalse(result['qualified'])
            self.assertEqual(json.loads((root/'proof.json').read_bytes())['clocks'], before)

    def test_actual_assembler_uses_explicit_results_and_missing_clock_hold(self):
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof, _ = correlated_fixture(root)
                streams = {row['component']: {key: row[key] for key in
                           ('path', 'node_uid', 'boot_id', 'clock_id', 'source_sha256')}
                           for row in manifest['files']}
                processes = {row['component']: proof['processes'][row['path']]
                             for row in manifest['files']}
                if changed:
                    proof['current_cri']['sandbox_id'] = 'stale'
                result = trace.assemble(
                    root, run_id='synthetic-only', source={'commit': '1'*40,
                    'patch_sha256': trace.PATCH_SHA256}, current=proof['current'],
                    current_cri=proof['current_cri'], origin=proof['origin'],
                    streams=streams, processes=processes)
                self.assertEqual(len(result['events']), 9)
                self.assertFalse(result['analysis_complete'])
                self.assertFalse(result['qualified'])
                self.assertTrue(all(row['offset_ns'] is None for row in result['timings']))
                self.assertEqual('correlation' in result, not changed)
                persisted = json.loads((root/'proof.json').read_bytes())
                self.assertEqual(persisted['clocks'], {})
                self.assertEqual(len(persisted['associations']), 0 if changed else 9)

    def test_partial_collection_keeps_available_events_without_process_invention(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _proof, _ = correlated_fixture(root)
            row = manifest['files'][0]
            result = trace.assemble(root, run_id='synthetic-only',
                source={'commit': '1'*40, 'patch_sha256': trace.PATCH_SHA256},
                current={}, current_cri={}, origin={},
                streams={'controller-manager': {key: row[key] for key in
                    ('path', 'node_uid', 'boot_id', 'clock_id', 'source_sha256')}}, processes={})
            self.assertEqual(len(result['events']), 3)
            self.assertFalse(result['analysis_complete'])
            self.assertIsNone(result['events'][0]['process_pid'])
            self.assertTrue((root/'annotated.json').is_file())

    def test_native_process_helper_observes_actual_normal_user_process(self):
        result = subprocess.run([sys.executable, '-c', trace.NATIVE],
            input=json.dumps({'action': 'process', 'pid': os.getpid()}).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=10)
        record = json.loads(result.stdout)
        identity = trace.process_identity(record, boot=record['boot_id'])
        self.assertEqual(identity['host_pid'], os.getpid())
        self.assertGreater(identity['start_ticks'], 0)
        self.assertRegex(identity['executable_sha256'], '^[0-9a-f]{64}$')
        for change in ({'boot_id': 'stale'}, {'namespace_pid': True},
                       {'executable_sha256': 'missing'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                trace.process_identity({**record, **change}, boot=record['boot_id'])
        with self.assertRaises(ValueError):
            trace.process_identity(record, boot=record['boot_id'], executable_sha256='a'*64)

    def test_journal_receipt_rejects_changed_process_boot_or_incomplete_line(self):
        row = {'_BOOT_ID': 'aa-bb', '_PID': '123', 'MESSAGE': 'exact message'}
        raw = json.dumps(row).encode()+b'\n'
        self.assertEqual(trace.journal_messages(raw, 'aabb', 123), b'exact message\n')
        for data, boot, pid in ((raw, 'other', 123), (raw, 'aabb', 124),
                               (raw[:-1], 'aabb', 123), (b'x'*(trace.RAW_CAP+1), 'aabb', 123)):
            with self.assertRaises(ValueError):
                trace.journal_messages(data, boot, pid)

    def test_native_cri_projection_drives_actual_correlated_assembler(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof, _ = correlated_fixture(root)
            streams, processes = {}, {}
            for row in manifest['files']:
                component, path = row['component'], row['path']
                if component in ('controller-manager', 'scheduler'):
                    payloads = (root/path).read_bytes()
                    native = b''.join(b'1970-01-01T00:00:08.000000001Z stderr F '+line
                                      for line in payloads.splitlines(keepends=True))
                    (root/(path+'.cri')).write_bytes(native)
                    self.assertIn(b'stderr F', native)
                    projected = trace.cri_messages(native)
                    self.assertEqual(projected, payloads)
                    (root/path).write_bytes(projected)
                streams[component] = {key: row[key] for key in
                                      ('path', 'node_uid', 'boot_id', 'clock_id', 'source_sha256')}
                processes[component] = proof['processes'][path]
            result = trace.assemble(root, run_id='synthetic-only',
                source={'commit': '1'*40, 'patch_sha256': trace.PATCH_SHA256},
                current=proof['current'], current_cri=proof['current_cri'], origin=proof['origin'],
                streams=streams, processes=processes)
            self.assertIn('correlation', result)
            self.assertEqual(len(result['events']), 9)
            self.assertTrue(all(row['offset_ns'] is None for row in result['timings']))
            for raw in (native.replace(b' stderr F ', b' stderr P '), native[:-1],
                        native.replace(b' stderr F ', b' stdout F '), b'missing CRI frame\n'):
                with self.assertRaises(ValueError):
                    trace.cri_messages(raw)

    def test_actual_go_int64_wrapper_survives_native_cri_projection(self):
        for code, _column, _component in trace.analysis.FIELDS[:5]:
            payload = ('I1116 12:00:00.123456       1 source.go:32] '
                       '%!s(int64=1794826800123456789) [CONTINUUM] '+code+' observed\n').encode()
            native = b'2026-11-16T12:00:00.123456789Z stderr F '+payload
            projected = trace.cri_messages(native)
            self.assertEqual(projected, payload)
            event = trace.analysis.parse_event(projected.decode().rstrip('\n'))
            self.assertEqual(event['event'], code)
            self.assertEqual(event['timestamp_ns'], 1794826800123456789)
