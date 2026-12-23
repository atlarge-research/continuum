"""Successor native identity joins keep timing and acceptance gates closed."""

# pylint: disable=protected-access,missing-function-docstring,too-many-locals
import base64
from copy import deepcopy
from functools import partial
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks import result_bundle
from modules.benchmarks.empty_kata import timing_inputs, trace
from tests.unit import test_kata_timing_inputs as fixtures
from tests.unit import test_kata_causal_coverage as causal_fixtures


class KataSuccessorCoverageTests(unittest.TestCase):
    """Replay authenticated successor records, including unrelated sync attempts."""

    def phase_trace(self, cid, sid, trace_id):
        operations = [('rootSpan', 1000, 1000), ('StartVM', 1100, 10),
                      ('StartVM', 1200, 20), ('CreateContainer', 1250, 10),
                      ('connect', 1300, 10), ('ttrpc.StartContainer', 1400, 10),
                      ('ttrpc.StartContainer', 1500, 10)]
        spans = []
        for index, (operation, start, duration) in enumerate(operations, 1):
            spans.append({'traceID': trace_id, 'spanID': f'{index:016x}',
                'operationName': operation, 'processID': 'p1', 'startTime': start,
                'duration': duration, 'references': [] if index == 1 else [{
                    'refType': 'CHILD_OF', 'traceID': trace_id, 'spanID': f'{1:016x}'}],
                'tags': [] if operation != 'CreateContainer' else [
                    {'key': key, 'type': 'string', 'value': value} for key, value in {
                        'container_id': cid, 'sandbox_id': sid, 'source': 'runtime',
                        'package': 'katautils', 'subsystem': 'sandbox'}.items()]})
        return {'data': [{'traceID': trace_id, 'spans': spans,
                          'processes': {'p1': {'serviceName': 'kata'}}}]}

    def phase_fixture(self, root, fault=None, *, extra_commands=()):
        result, paths = fixtures.KataOfflineCoverageTests().bundle_fixture(root)
        completed = json.loads((root/paths['measured.completed.json']).read_bytes())
        proofs, responses = {}, []
        for index, row in enumerate(completed['pods'], 1):
            current, uid = row['cri'], row['pod']['metadata']['uid']
            document = self.phase_trace(current['container_id'], current['sandbox_id'],
                                        f'{index:032x}')
            proofs[uid] = trace.anchor(document, current['container_id'], current['sandbox_id'])
            responses.append({'path': '/api/traces/'+proofs[uid]['trace_id'],
                              'body': base64.b64encode(json.dumps(document).encode()).decode()})
        command = {'receipt': 'command-9000', 'vm_id': 2, 'returncode': 0,
                   'argv': ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.TRACES]}
        documents = {'trace-proof.json': {'pods': proofs},
            'command-9000.stdin': {'paths': [row['path'] for row in responses]},
            'command-9000.stdout': {'responses': responses}, 'command-9000.stderr': b''}
        if fault:
            fault(documents, command)
        commands = (root/paths['commands.jsonl']).read_bytes()+json.dumps(command).encode()+b'\n'
        commands += b''.join(json.dumps(row).encode()+b'\n' for row in extra_commands)
        (root/paths['commands.jsonl']).write_bytes(commands)
        for role, value in documents.items():
            paths[role] = 'benchmark/'+role
            (root/paths[role]).write_bytes(value if isinstance(value, bytes) else
                                         json.dumps(value).encode())
        (root/'result.json').unlink()
        result_bundle.write_result_bundle(root, result=result, expected_artifact_roles=tuple(paths),
                                         artifact_paths=paths)

    def test_phase_operands_use_earliest_root_first_vm_and_second_container(self):
        document = self.phase_trace('a'*64, 'b'*64, 'c'*32)
        current = trace.anchor(document, 'a'*64, 'b'*64)
        operands = trace.kata_startup_operands(document, current)
        self.assertEqual([row['timestamp_us'] for row in operands.values()],
                         [1000, 1100, 1110, 1310, 1510])
        for change in ('missing', 'duplicate', 'tie', 'wrong-root', 'bool', 'foreign-ref'):
            changed = deepcopy(document)
            spans = changed['data'][0]['spans']
            if change == 'missing':
                spans.pop()
            elif change == 'duplicate':
                spans.append({**spans[-1], 'spanID': 'f'*16})
            elif change == 'tie':
                spans[-1]['startTime'] = spans[-2]['startTime']
            elif change == 'wrong-root':
                spans[0]['operationName'] = 'other'
            elif change == 'bool':
                spans[1]['duration'] = True
            else:
                spans[-1]['references'][0]['traceID'] = 'f'*32
            with self.subTest(change=change), self.assertRaises(ValueError):
                # Reauthenticate the new trace hash so the semantic check is exercised.
                proof = trace.anchor(changed, 'a'*64, 'b'*64)
                trace.kata_startup_operands(changed, proof)

    def test_phase_export_replays_exact_trace_custody_after_move_with_separate_cap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            self.phase_fixture(root)
            coverage = trace.r04_coverage(root)
            report = coverage['phase_export']
            self.assertEqual(report['cloud']['status'], 'held')
            self.assertEqual(report['kata']['status'], 'identity_verified')
            self.assertEqual(len(report['kata']['rows']), 100)
            row = report['kata']['rows'][0]
            self.assertEqual(row['slots']['kata_create_vm']['raw_delta_us'], 10)
            self.assertEqual(row['operands']['T4']['span_id'], f'{7:016x}')
            native = json.loads((root/row['source']['file']).read_bytes())
            body = base64.b64decode(native['responses'][row['source']['response_index']]['body'])
            self.assertEqual(row['source']['body_sha256'], hashlib.sha256(body).hexdigest())
            self.assertFalse(report['clock_qualified'])
            operands = causal_fixtures.KataCausalCoverageTests().staged()
            stages = trace._r04_adjacent_stages(**operands)
            stages['pods'] = [{**deepcopy(stages['pods'][0]), 'pod_uid': pod['pod_uid']}
                              for pod in coverage['pods']]
            stages['ordered_pods'] = 100
            projected = trace._r04_phase_export(trace._R04Inputs(root), coverage['pods'], 2,
                                                 {'stages': stages})
            cloud = projected['cloud']
            self.assertEqual(cloud['status'], 'identity_verified')
            self.assertEqual(len(cloud['rows']), 100)
            first = cloud['rows'][0]
            self.assertEqual(first['slots']['kubelet_created_cgroup']['code'], '0504')
            self.assertEqual(first['slots']['kubelet_applied_sandbox']['code'], '0514')
            cross = first['adjacent_intervals'][7]
            self.assertNotIn('elapsed_ns', cross)
            self.assertEqual((cross['elapsed_lower_ns'], cross['elapsed_upper_ns']), (98, 102))
            for stamp, status in ((1080, 'identity_verified'), (1070, 'held')):
                operands['staged']['one']['0500']['timestamp_ns'] = stamp
                uncertain = trace._r04_adjacent_stages(**operands)['pods'][0]
                stages['pods'][0] = {**uncertain, 'pod_uid': first['pod_uid']}
                stages.update(ordered_pods=99, held_pods=1)
                result = trace._r04_phase_export(trace._R04Inputs(root), coverage['pods'], 2,
                                                 {'stages': stages})['cloud']
                self.assertEqual(result['status'], status)
                if stamp == 1080:
                    interval = result['rows'][0]['adjacent_intervals'][7]
                    self.assertEqual(interval['status'], 'overlap')
                    self.assertLess(interval['elapsed_lower_ns'], 0)
                    self.assertGreater(interval['elapsed_upper_ns'], 0)
            with patch.object(trace, 'R04_PHASE_READ_CAP', 10000):
                held = trace.r04_coverage(root)
            self.assertEqual(held['applications'], 100)
            self.assertEqual(held['phase_export']['kata']['status'], 'held')
            moved = root.with_name('moved')
            root.rename(moved)
            self.assertEqual(trace.r04_coverage(moved), coverage)

    def test_rehashed_trace_proof_and_native_response_faults_hold_only_new_projection(self):
        def wrong_program(_documents, command):
            command['argv'][-1] = 'other'
        def non_object(documents, _command):
            documents['command-9000.stdout']['responses'][0]['body'] = (
                base64.b64encode(b'null').decode())
        def changed_body(documents, _command):
            response = documents['command-9000.stdout']['responses'][0]
            body = json.loads(base64.b64decode(response['body']))
            body['data'][0]['spans'][1]['duration'] += 1
            response['body'] = base64.b64encode(json.dumps(body).encode()).decode()
        faults = [lambda d, c: d['trace-proof.json']['pods'].pop('pod-1'),
                  lambda d, c: d['trace-proof.json']['pods']['pod-1'].update(container_id='f'*64),
                  lambda d, c: d['trace-proof.json']['pods']['pod-1'].update(trace_id='f'*32),
                  lambda d, c: d['command-9000.stdout']['responses'].pop(),
                  lambda d, c: d['command-9000.stdout']['responses'].append(
                      d['command-9000.stdout']['responses'][0]),
                  lambda d, c: c.update(returncode=1),
                  lambda d, c: c.update(vm_id=1),
                  lambda d, c: d['command-9000.stdin'].update(paths=[None]),
                  wrong_program, changed_body, non_object]
        for index, fault in enumerate(faults):
            with self.subTest(fault=index), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.phase_fixture(root, fault)
                coverage = trace.r04_coverage(root)
                self.assertEqual(coverage['applications'], 100)
                self.assertEqual(coverage['phase_export']['kata']['status'], 'held')
                self.assertEqual(coverage['phase_export']['kata']['rows'], [])

    def test_raw_query_requires_consistent_program_paths_and_trace_identity(self):
        for variant in ('raw', 'old_program', 'plain', 'mixed', 'wrong_query',
                        'escaped', 'wrong_response', 'duplicate_id', 'foreign_only'):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                extra_commands = []

                def change(documents, command, *, mode, extra):
                    command['argv'][-1] = (trace.TRACES if mode == 'old_program'
                                           else trace.R04_RAW_TRACES)
                    responses = documents['command-9000.stdout']['responses']
                    if mode == 'mixed':
                        response = responses.pop()
                        documents['command-9001.stdin'] = {'paths': [response['path']]}
                        documents['command-9001.stdout'] = {'responses': [response]}
                        documents['command-9001.stderr'] = b''
                        extra.append({**command, 'receipt': 'command-9001',
                                      'argv': [*command['argv'][:-1], trace.TRACES]})
                    if mode != 'plain':
                        for row in responses:
                            row['path'] += '?raw=true'
                    if mode == 'wrong_query':
                        responses[0]['path'] += '&other=1'
                    if mode == 'escaped':
                        responses[0]['path'] = responses[0]['path'].replace('traces/', 'traces%2F')
                    if mode == 'duplicate_id':
                        responses[0]['path'] = responses[1]['path']
                    documents['command-9000.stdin']['paths'] = [row['path'] for row in responses]
                    if mode == 'wrong_response':
                        responses[0]['path'] = responses[0]['path'].removesuffix('?raw=true')
                    if mode == 'foreign_only':
                        documents['command-9001.stdin'] = {'paths': ['//foreign.example']}
                        extra.append({**command, 'receipt': 'command-9001'})

                self.phase_fixture(root, partial(change, mode=variant, extra=extra_commands),
                                   extra_commands=extra_commands)
                coverage = trace.r04_coverage(root)
                report = coverage['phase_export']['kata']
                self.assertEqual(coverage['applications'], 100)
                if variant == 'raw':
                    self.assertEqual(report.get('jaeger_query'), 'raw')
                    self.assertEqual(len(report['rows']), 100)
                else:
                    self.assertEqual(report['status'], 'held')
                    self.assertEqual(report['rows'], [])
                    self.assertNotIn('jaeger_query', report)
                self.assertFalse(coverage['clock_qualified'])
                self.assertFalse(coverage['csv_families_qualified'])

    def fixture(self, root, fault=None, submission_fault=None):
        job_uid = '12345678-1234-4234-8234-123456789abc'
        result, paths = fixtures.KataOfflineCoverageTests().bundle_fixture(root, job_uid)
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
                'job_uid': job_uid}]
        kube = []
        for index in range(1, 101):
            pod = {'pod_uid': f'pod-{index}', 'pod_name': f'kata-fixture-measured-{index}'}
            for offset, code in enumerate(('0202', '0204')):
                request = index*2+offset
                api.append({**base, **pod, 'event': code, 'request_id': request,
                    'local_event_id': request, 'resource_version': str(request),
                    'owner_job_uid': job_uid, 'owner_kind': 'Job', 'owner_controller': True})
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
        commands = (root/paths['commands.jsonl']).read_bytes().splitlines()
        submit = json.loads(commands[-1])['receipt']
        response = json.loads((root/paths[submit+'.stdout']).read_bytes())
        response['metadata']['resourceVersion'] = '1'
        create = {'schema_version': 1, 'event': '0401', 'phase': 'pre_create',
                  'wall_ns': 1794826800123456790,
                  'component': 'kubectl', 'pid': 123, 'local_event_id': 1,
                  'namespace': 'default', 'job_name': 'kata-fixture-measured',
                  'job_uid': job_uid, 'resource_version': '1'}
        prefix = b'I1125 01:48:01.123456 123 '
        stderr = (prefix+b'kubectl.go:32] %!s(int64=1794826800123456789) [CONTINUUM] 0400\n'+
                  prefix+b'continuum_r04.go:46] [CONTINUUM-R04-CORRELATED-v1] '+
                  json.dumps(create).encode()+b'\n'+
                  prefix+b'kubectl.go:38] %!s(int64=1794826800123456791) [CONTINUUM] 0402\n')
        if submission_fault:
            stderr = submission_fault(stderr, response)
        (root/paths[submit+'.stdout']).write_text(json.dumps(response))
        (root/paths[submit+'.stderr']).write_bytes(stderr)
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
            self.assertEqual(coverage['unresolved_codes'], [])
            create = coverage['submission']['create']
            self.assertEqual(create['phase'], 'pre_create')
            self.assertEqual(create['line'], 2)
            self.assertEqual(create['process_pid'], 123)
            raw_line = (root/create['file']).read_bytes().splitlines()[1]
            self.assertEqual(create['raw_sha256'], hashlib.sha256(raw_line).hexdigest())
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

    def test_successor_requires_exact_atomic_create_stderr_and_response(self):
        def response_fault(stderr, response):
            response['metadata']['labels']['continuum.io/phase'] = 'warmup'
            return stderr
        faults = [lambda raw, response: b'',
                  lambda raw, response: raw.splitlines(keepends=True)[0],
                  lambda raw, response: raw+raw.splitlines(keepends=True)[1],
                  lambda raw, response: raw.replace(b'pre_create', b'post_create'),
                  lambda raw, response: raw.replace(b'"pid": 123', b'"pid": true'),
                  lambda raw, response: raw.replace(b'continuum_r04.go:46', b'other.go:46'),
                  lambda raw, response: raw.replace(b'"resource_version": "1"',
                                                   b'"resource_version": "2"'),
                  lambda raw, response: raw.replace(b'"job_uid": "12345678',
                                                   b'"job_uid": "22345678'),
                  response_fault]
        for index, fault in enumerate(faults):
            with self.subTest(fault=index), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.fixture(root, submission_fault=fault)
                with self.assertRaises(ValueError):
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
