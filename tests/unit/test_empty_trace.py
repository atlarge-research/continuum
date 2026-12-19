"""R03 collection and trace checks with lightweight synthetic fixtures."""

# pylint: disable=missing-class-docstring,missing-function-docstring

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.unit.empty_clock_fixtures import correlated_fixture
from modules.benchmarks.empty import runtime, trace


class R03ComponentIdentityTests(unittest.TestCase):
    def setUp(self):
        api_uid = '11111111-1111-4111-8111-111111111111'
        self.native_uid = 'a' * 32
        self.node_uid = '22222222-2222-4222-8222-222222222222'
        self.cid = 'b' * 64
        self.node = {'metadata': {'name': 'cloudcontroller', 'uid': self.node_uid}}
        self.component = 'kube-apiserver'
        image = 'registry:5000/kube-apiserver@sha256:' + 'c' * 64
        self.pod = {
            'metadata': {
                'uid': api_uid, 'namespace': 'kube-system',
                'name': self.component + '-cloudcontroller',
                'labels': {'component': self.component},
                'ownerReferences': [{'kind': 'Node', 'name': 'cloudcontroller',
                                     'uid': self.node_uid, 'controller': True}],
                'annotations': {'kubernetes.io/config.mirror': self.native_uid,
                                'kubernetes.io/config.hash': self.native_uid,
                                'kubernetes.io/config.source': 'file'},
            },
            'spec': {'nodeName': 'cloudcontroller', 'containers': [{'image': image}]},
            'status': {'containerStatuses': [{'containerID': 'containerd://' + self.cid,
                                              'restartCount': 0, 'ready': True}]},
        }
        self.native = {'status': {'id': self.cid, 'imageRef': image, 'logPath': '/native/log',
                                  'labels': {'io.kubernetes.pod.uid': self.native_uid},
                                  'metadata': {'attempt': 0}}, 'info': {'pid': 42}}
        guest = SimpleNamespace(name='cloud_controller', vm_id=1)
        staged = SimpleNamespace(immutable_ref=image, identity=SimpleNamespace(
            config_digest='sha256:' + 'd' * 64, manifest_digest='sha256:' + 'c' * 64))
        declaration = SimpleNamespace(local_name=image.split('/', 1)[1], source_ref='input')
        self.run = runtime._Run(  # pylint: disable=protected-access
            Path('/unused'), None, SimpleNamespace(registry=SimpleNamespace(
                guest_authority='registry:5000', destination=lambda image: image.local_name)),
            guest, None, {},
            {'apiserver': (declaration, staged)}, None, nodes={1: self.node})

    def observe(self, suffix):
        pods = json.dumps({'items': [self.pod]})
        with (patch.object(self.run, 'kube', return_value=pods),
              patch.object(self.run, 'inspect', return_value=self.native)):
            self.run.control_plane(suffix, only_role='apiserver')

    def test_static_pod_binds_distinct_api_and_native_uids_across_observations(self):
        self.observe('before')
        self.observe('after')
        self.pod['metadata']['uid'] = '33333333-3333-4333-8333-333333333333'
        with self.assertRaisesRegex(ValueError, 'Component identity changed'):
            self.observe('after')

    def test_static_pod_rejects_api_uid_used_as_its_cri_uid(self):
        self.native['status']['labels']['io.kubernetes.pod.uid'] = self.pod['metadata']['uid']
        with self.assertRaisesRegex(ValueError, 'CRI component identity differs'):
            self.observe('before')

    def test_static_pod_rejects_foreign_node_or_inconsistent_file_hash(self):
        self.pod['metadata']['ownerReferences'][0]['uid'] = 'another-node'
        with self.assertRaisesRegex(ValueError, 'Static Pod owner differs'):
            self.observe('before')
        self.pod['metadata']['ownerReferences'][0]['uid'] = self.node_uid
        self.pod['metadata']['annotations']['kubernetes.io/config.hash'] = 'f' * 32
        with self.assertRaisesRegex(ValueError, 'Static mirror Pod identity differs'):
            self.observe('before')

    def test_proxy_uses_the_api_uid(self):
        api_uid = self.pod['metadata']['uid']
        self.assertEqual(runtime._component_pod_uids(  # pylint: disable=protected-access
            self.pod, self.node, 'kube-proxy'), (api_uid, api_uid))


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

    def test_grouped_observation_retains_siblings_of_a_missing_process(self):
        def read(pids, *, check=True):
            return subprocess.run([sys.executable, '-I', '-B', '-c', trace.PROCESSES],
                input=json.dumps({'pids': pids}).encode(), capture_output=True,
                timeout=10, check=check)

        pid = os.getpid()
        with subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],
                              stdin=subprocess.PIPE) as child:
            first, missing, last = json.loads(read([pid, 2**31-1, child.pid]).stdout)
        self.assertEqual(missing['host_pid'], 2**31-1)
        self.assertEqual(missing['error'], 'FileNotFoundError')
        for record, expected in ((first, pid), (last, child.pid)):
            identity = trace.process_identity(record, boot=first['boot_id'])
            self.assertEqual(identity['host_pid'], expected)
        for request in ([], [pid, pid], [True], [1], [1.0], list(range(2, 23))):
            with self.subTest(request=request):
                self.assertNotEqual(read(request, check=False).returncode, 0)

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
