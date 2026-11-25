"""Successor native identity joins keep timing and acceptance gates closed."""

# pylint: disable=protected-access,missing-function-docstring,too-many-locals
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from modules.benchmarks import result_bundle
from modules.benchmarks.empty_kata import timing_inputs, trace
from tests.unit import test_kata_timing_inputs as fixtures


class KataSuccessorCoverageTests(unittest.TestCase):
    """Replay authenticated successor records, including unrelated sync attempts."""

    def fixture(self, root, fault=None):
        result, paths = fixtures.KataOfflineCoverageTests().bundle_fixture(root)
        timing = json.loads((root/paths['timing-inputs.json']).read_bytes())
        timing['source'] = {'patch_sha256': timing_inputs.R04_PATCH_SHA256,
                            'commit': timing_inputs.R04_SOURCE_COMMIT}

        def write(role, raw):
            if role not in paths:
                paths[role] = 'benchmark/timing-inputs/'+role[7:]
            (root/paths[role]).write_bytes(raw)

        for role in list(paths):
            if role.startswith('timing.controller-manager.'):
                write(role.replace('controller-manager', 'apiserver'),
                      (root/paths[role]).read_bytes())
        timing['streams']['apiserver'] = {**timing['streams']['controller-manager'],
                                        'path': 'apiserver.log'}
        timing['processes']['apiserver'] = timing['processes']['controller-manager']
        base = {'schema_version': 1, 'component': 'apiserver', 'pid': 1,
                'namespace': 'default', 'wall_ns': 10, 'phase': 'apf_arrival',
                'local_event_id': 1, 'request_id': 1, 'resource_version': '1'}
        api = [{**base, 'event': '0200', 'job_name': 'kata-fixture-measured',
                'job_uid': 'fixture-job'}]
        kube = []
        for index in range(1, 101):
            pod = {'pod_uid': f'pod-{index}', 'pod_name': f'kata-fixture-measured-{index}'}
            for offset, code in enumerate(('0202', '0204')):
                request = index*2+offset
                api.append({**base, **pod, 'event': code, 'request_id': request,
                    'local_event_id': request, 'resource_version': str(request),
                    'owner_job_uid': 'fixture-job', 'owner_kind': 'Job', 'owner_controller': True})
            common = {**base, **pod, 'component': 'kubelet', 'pid': 4809,
                      'sync_id': index, 'local_event_id': index}
            del common['request_id']
            for sync in (index, index+1000):
                for code, phase in (('0504', 'make_pod_data_dirs'), ('0505', 'runtime_sync_pod')):
                    kube.append({**common, 'event': code, 'phase': phase,
                                 'sync_id': sync, 'local_event_id': sync})
            kube.append({**common, 'event': '0517', 'phase': 'pre_start_container',
                'container_id': 'containerd://'+f'{index:064x}', 'container_name': 'empty',
                'container_attempt': 0, 'sandbox_id': f'{index+100:064x}', 'sandbox_attempt': 0})
        if fault:
            fault(timing, api, kube)

        def line(record):
            source_line = 92 if record['component'] == 'apiserver' else (
                34 if record['event'] == '0517' else 35)
            return (f'I1125 01:48:01.123456 {record["pid"]} continuum_r04.go:{source_line}] '
                    '[CONTINUUM-R04-CORRELATED-v1] '+json.dumps(record)).encode()

        for component, records in (('apiserver', api), ('kubelet', kube)):
            role = 'timing.'+component
            raw = (b'' if component == 'apiserver' else (root/paths[role+'.log']).read_bytes())
            raw += b''.join(line(record)+b'\n' for record in records)
            write(role+'.log', raw)
            if component == 'apiserver':
                native = b''.join(b'2026-11-24T00:00:00Z stderr F '+part+b'\n'
                                  for part in raw.splitlines())
                write(role+'.cri', native)
                for suffix in ('before', 'after'):
                    capture_role = role+'.log.'+suffix+'.json'
                    capture = json.loads((root/paths[capture_role]).read_bytes())
                    capture.update(bytes=len(native), sha256=hashlib.sha256(native).hexdigest(),
                                   data=base64.b64encode(native).decode())
                    write(capture_role, json.dumps(capture).encode())
            else:
                journal = json.dumps({'__CURSOR': 'cursor'}).encode()+b'\n'
                journal += b''.join(json.dumps({'_BOOT_ID': 'worker-boot', '_PID': '4809',
                                   'MESSAGE': part.decode()}).encode()+b'\n'
                                    for part in raw.splitlines())
                write(role+'.journal.jsonl', journal)
                timing['streams']['kubelet']['projection']['native_sha256'] = (
                    hashlib.sha256(journal).hexdigest())
        (root/paths['timing-inputs.json']).write_text(json.dumps(timing))
        (root/'result.json').unlink()
        result_bundle.write_result_bundle(root, result=result, expected_artifact_roles=tuple(paths),
                                         artifact_paths=paths)

    def test_successor_replays_all_six_joins_after_move_with_holds(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            self.fixture(root)
            coverage = trace.r04_coverage(root)
            self.assertEqual(coverage['unresolved_codes'], ['0400', '0401'])
            self.assertEqual(set(coverage['events']), {'0200'})
            for pod in coverage['pods']:
                self.assertTrue({'0202', '0204', '0504', '0505', '0517'} <= set(pod['events']))
            for key in ('clock_qualified', 'timing_qualified', 'fourteen_stages_qualified',
                        'csv_families_qualified'):
                self.assertFalse(coverage[key])
            moved = root.with_name('moved')
            root.rename(moved)
            self.assertEqual(trace.r04_coverage(moved), coverage)

    def test_rehashed_successor_identity_ambiguity_and_source_faults_fail(self):
        faults = [lambda t, a, k: t['source'].update(commit='f'*40),
                  lambda t, a, k: a.append(dict(a[1])),
                  lambda t, a, k: a[1].update(owner_job_uid='other'),
                  lambda t, a, k: a[2].update(resource_version=a[1]['resource_version']),
                  lambda t, a, k: a[2].update(request_id=a[1]['request_id']),
                  lambda t, a, k: k.append(dict(k[0])),
                  lambda t, a, k: k.append({**k[0], 'pod_uid': 'other'}),
                  lambda t, a, k: k.append({**k[4], 'sync_id': 999, 'local_event_id': 999}),
                  lambda t, a, k: k[0].update(sync_id=999),
                  lambda t, a, k: k[4].update(container_attempt=1),
                  lambda t, a, k: k[4].update(container_id='containerd://'+'f'*64),
                  lambda t, a, k: k[4].update(sandbox_id='f'*64),
                  lambda t, a, k: k[4].update(sandbox_attempt=1),
                  lambda t, a, k: k[4].update(container_name='other'),
                  lambda t, a, k: a[0].update(job_uid='other'),
                  lambda t, a, k: a[1].update(pod_name='other'),
                  lambda t, a, k: a[1].update(pid=True),
                  lambda t, a, k: k[0].update(wall_ns=True),
                  lambda t, a, k: k[0].update(container_id='invented')]
        for index, fault in enumerate(faults):
            with self.subTest(fault=index), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.fixture(root, fault)
                with self.assertRaises((ValueError, KeyError)):
                    trace.r04_coverage(root)

    def test_separate_parser_rejects_malformed_framing_and_unbounded_fields(self):
        body = {'schema_version': 1, 'component': 'kubelet', 'event': '0504',
                'pid': 4809, 'wall_ns': 10, 'namespace': 'default', 'resource_version': '2',
                'pod_name': 'pod', 'pod_uid': 'uid', 'sync_id': 1, 'local_event_id': 1,
                'phase': 'make_pod_data_dirs'}
        prefix = 'I1125 01:48:01.123456 4809 continuum_r04.go:35] '
        marker = '[CONTINUUM-R04-CORRELATED-v1] '
        valid = prefix+marker+json.dumps(body)
        self.assertEqual(trace._r04_parse(valid)['event'], '0504')
        for raw in (marker+json.dumps(body), valid.replace('.go:35', '.go:34'),
                    valid+' trailing', valid.replace(' 4809 ', ' 4810 '),
                    prefix+marker+json.dumps({**body, 'wall_ns': 2**63}),
                    prefix+marker+json.dumps({**body, 'pod_uid': 'x'*513}),
                    prefix+marker+json.dumps({**body, 'phase': 'x'*8193}),
                    prefix+marker+json.dumps(body)[:-1]+',"sync_id":1}'):
            with self.subTest(raw=raw[:80]), self.assertRaises(ValueError):
                trace._r04_parse(raw)
