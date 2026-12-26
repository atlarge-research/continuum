"""Offline raw R04 collection: source custody is separate from timing qualification."""

# The concrete collectors deliberately reuse their sibling's native identity primitives.
# pylint: disable=protected-access,missing-class-docstring,missing-function-docstring
# Loop-local fake peers are fully consumed within each synchronous subtest.
# pylint: disable=cell-var-from-loop

import json
import base64
import hashlib
from pathlib import Path
import shlex
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks.empty_kata import runtime, timing_inputs
from modules.benchmarks.empty import runtime as r03, trace
from modules.benchmarks.empty_kata import trace as kata_trace
from modules.benchmarks import result_bundle
from modules.benchmarks.empty import analysis
from tests.unit.empty_clock_fixtures import correlated_fixture
from tests.unit.test_benchmark_result_bundle import _result


class KataOfflineCoverageTests(unittest.TestCase):
    """Identity selection never manufactures R03 application process proofs or clocks."""

    def typed_fixture(self, root):
        manifest, proof, _ = correlated_fixture(root)
        events = []
        for row in manifest['files']:
            if row['component'] == 'application':
                continue
            for number, line in enumerate((root/row['path']).read_text().splitlines(), 1):
                parsed = analysis.parse_event(line)
                if parsed is not None:
                    events.append({'file': row['path'], 'line': number, 'raw': line,
                                   'component': row['component'], **parsed,
                                   'process_pid': proof['processes'][row['path']]['pid']})
        return events, proof

    def bundle_fixture(self, root, job_uid='fixture-job'):
        """A synthetic hundred-Pod portable bundle using actual native receipt formats."""
        # pylint: disable=too-many-locals
        paths, commands, records, proofs, applications = {}, [], [], [], {}
        streams, processes, raw_artifacts = {}, {}, {}
        nodes = {'1': {'node_uid': 'controller-node', 'boot_id': 'controller-boot'},
                 '2': {'node_uid': 'worker-node', 'boot_id': 'worker-boot'}}
        source = 'e'*64
        image = 'registry:5000/empty@sha256:'+'a'*64
        job_name = 'kata-fixture-measured'

        def write(role, value):
            name = ('benchmark/timing-inputs/'+role[7:] if role.startswith('timing.')
                    else 'benchmark/'+role)
            path = root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            path.write_bytes(raw)
            paths[role] = name
            return raw

        def command(request, document, program):
            label = f'command-{len(commands)+1:04d}'
            commands.append({'receipt': label, 'vm_id': 2, 'returncode': 0,
                'argv': ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', program]})
            write(label+'.stdin', request)
            write(label+'.stdout', document)
            write(label+'.stderr', b'')

        component_events = {role: [] for role in ('controller-manager', 'scheduler', 'kubelet')}
        batches = []
        for index in range(1, 101):
            uid, cid, sid = f'pod-{index}', f'{index:064x}', f'{index+100:064x}'
            name = job_name+'-'+str(index)
            log = '/var/log/pods/default_'+name+'_'+uid+'/empty/0.log'
            current = {'pod_uid': uid, 'container_id': cid, 'sandbox_id': sid,
                       'container_attempt': 0, 'sandbox_attempt': 0}
            pod = {'metadata': {'uid': uid, 'name': name, 'namespace': 'default',
                    'ownerReferences': [{'kind': 'Job', 'name': job_name, 'uid': job_uid,
                                         'controller': True}]},
                   'status': {'containerStatuses': [{'containerID': 'containerd://'+cid,
                       'restartCount': 0, 'state': {'terminated': {'exitCode': 0}}}]}}
            records.append({'pod': pod, 'cri': current, 'seen_running': True})
            proofs.append({'current': current, 'job_uid': job_uid, 'nodes': nodes,
                           'processes': {'boot_id': 'worker-boot'}})
            inspect = {'status': {'id': cid, 'metadata': {'name': 'empty', 'attempt': 0},
                'labels': {'io.kubernetes.pod.uid': uid}, 'logPath': log, 'imageRef': image},
                'info': {'sandboxID': sid}}
            sandbox = {'status': {'id': sid, 'metadata': {'uid': uid, 'name': name,
                                                        'namespace': 'default', 'attempt': 0}}}
            native = []
            for verb, identity, document in [('inspect', cid, inspect), ('inspectp', sid, sandbox)]:
                native.append({'argv': ['crictl', verb, '-o', 'json', identity], 'returncode': 0,
                    'stdout': base64.b64encode(json.dumps(document).encode()).decode(),
                    'stderr': ''})
            batches.append({'cid': cid, 'sid': sid, 'commands': native+[{}, {}, {}, {}]})
            app = b'2026-11-24T00:00:01Z stdout F Start the application\n'
            app_role = 'measured-'+uid+'.application.cri'
            write(app_role, app)
            applications[app_role] = paths[app_role]
            command({'action': 'log', 'path': log}, {'path': log, 'boot_id': 'worker-boot',
                'bytes': len(app), 'sha256': hashlib.sha256(app).hexdigest(),
                'data': base64.b64encode(app).decode()}, trace.NATIVE)
            common = {'schema_version': 1, 'namespace': 'default', 'pod_name': name,
                      'pod_uid': uid, 'local_event_id': index, 'wall_ns': index*1000000000}
            controller = {**common, 'component': 'controller-manager', 'pid': 1,
                'job_uid': job_uid, 'job_name': job_name, 'reconcile_id': index, 'create_id': index}
            scheduler = {**common, 'component': 'scheduler', 'pid': 1,
                         'owner_job_uid': job_uid, 'queue_event_id': index}
            kubelet = {**common, 'component': 'kubelet', 'pid': 4809, 'sync_id': index}
            component_events['controller-manager'].extend([
                {**controller, 'event': '0028', 'pod_name': None, 'pod_uid': None},
                {**controller, 'event': '0277', 'pod_name': None, 'pod_uid': None,
                 'phase': 'pre_create'},
                {**controller, 'event': 'pod_create_result', 'success': True, 'stage': 'created',
                 'owner_job_uid': job_uid, 'owner_kind': 'Job', 'owner_controller': True}])
            component_events['scheduler'].extend([
                {**scheduler, 'event': '0124'},
                {**scheduler, 'event': 'queue_add_result', 'success': True}])
            component_events['kubelet'].extend([
                {**kubelet, 'event': '0500'},
                {**kubelet, 'event': '0514', 'phase': 'start_containers_stage',
                 'sandbox_id': sid, 'sandbox_attempt': 0},
                {**kubelet, 'event': 'container_start_result', 'success': True, 'stage': 'complete',
                 'container_id': 'containerd://'+cid, 'container_name': 'empty',
                 'container_attempt': 0, 'sandbox_id': sid, 'sandbox_attempt': 0}])
        for offset in range(0, 100, 16):
            batch = batches[offset:offset+16]
            command({'cids': [row['cid'] for row in batch]},
                    {'boot_id': 'worker-boot', 'containers': batch}, kata_trace.BINDINGS)
        for role, events in component_events.items():
            boot = 'worker-boot' if role == 'kubelet' else 'controller-boot'
            pid = 4809 if role == 'kubelet' else 1
            native = {'boot_id': boot, 'host_pid': pid, 'namespace_pid': pid,
                'start_ticks': 1, 'executable_sha256': source, 'cmdline_sha256': 'f'*64,
                'executable': '/binary', 'cgroup': '/containerd-'+'c'*64}
            container_id = None if role == 'kubelet' else 'containerd://'+'c'*64
            processes[role] = trace.process_identity(native, boot=boot, container_id=container_id)
            for suffix in ('before', 'after'):
                write('timing.'+role+'.process.'+suffix, native)
            lines = ['[CONTINUUM-R03-CORRELATED-v1] '+json.dumps(e) for e in events]
            raw = ('\n'.join(lines)+'\n').encode()
            write('timing.'+role+'.log', raw)
            streams[role] = {**nodes['2' if role == 'kubelet' else '1'],
                'path': role+'.log', 'source_sha256': source}
            if role == 'kubelet':
                journal = [json.dumps({'__CURSOR': 'cursor'})]
                journal.extend(json.dumps({'_BOOT_ID': boot, '_PID': str(pid), 'MESSAGE': line})
                               for line in lines)
                raw_journal = ('\n'.join(journal)+'\n').encode()
                write('timing.kubelet.journal.jsonl', raw_journal)
                write('timing.kubelet.cursor', b'-- cursor: cursor\n')
                streams[role]['projection'] = {
                    'native_sha256': hashlib.sha256(raw_journal).hexdigest()}
            else:
                cri = b''.join(b'2026-11-24T00:00:00Z stderr F '+line.encode()+b'\n'
                               for line in lines)
                write('timing.'+role+'.cri', cri)
                for suffix in ('before', 'after'):
                    write('timing.'+role+'.1.inspect.'+suffix+'.json', {'status': {
                        'id': 'c'*64, 'metadata': {'attempt': 0}, 'logPath': '/native/0.log',
                        'imageRef': 'registry/component@sha256:'+source}, 'info': {'pid': pid}})
                    write('timing.'+role+'.log.'+suffix+'.json', {'boot_id': boot,
                        'path': '/native/0.log', 'bytes': len(cri),
                        'sha256': hashlib.sha256(cri).hexdigest(),
                        'data': base64.b64encode(cri).decode(), 'device': 1, 'inode': 2})
        labels = {'continuum.io/run': 'fixture', 'continuum.io/phase': 'measured'}
        request = {'apiVersion': 'batch/v1', 'kind': 'Job',
                   'metadata': {'name': job_name, 'namespace': 'default', 'labels': labels},
                   'spec': {'completions': 100, 'parallelism': 100}}
        request_raw = write('measured.request.json', request)
        submit = f'command-{len(commands)+1:04d}'
        commands.append({'receipt': submit, 'vm_id': 1, 'returncode': 0,
            'argv': ['/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                     'create', '-f', '-', '-o', 'json']})
        write(submit+'.stdin', request_raw)
        write(submit+'.stdout', {**request, 'metadata': {**request['metadata'], 'uid': job_uid}})
        write(submit+'.stderr', b'')
        write('commands.jsonl', b''.join(json.dumps(c).encode()+b'\n' for c in commands))
        write('measured.completed.json', {'job': {'metadata': {'uid': job_uid, 'name': job_name,
            'namespace': 'default', 'labels': labels}}, 'applications_completed': 100,
            'pods': records})
        write('runtime-proof.json', {'nodes': nodes, 'pods': proofs})
        write('timing-inputs.json', {'kind': 'KataR04RawTimingInputs', 'raw_complete': True,
            'errors': [], 'source': {'patch_sha256': trace.PATCH_SHA256}, 'processes': processes,
            'streams': streams, 'streams_base': 'benchmark/timing-inputs',
            'applications': applications,
            'raw_artifacts': raw_artifacts})
        result = _result()
        result.update(run_id='fixture', procedure_id='empty_kata',
                      resolved_inputs={'applications_per_worker': 100},
                      counts={'applications.requested': 100, 'applications.completed': 100})
        result['observed_images'][0].update(role='worker', vm_id=2, staged_ref=image)
        lock = b'{"synthetic_identity_fixture":true}\n'
        (root/'experiment_lock.json').write_bytes(lock)
        result['lock_sha256'] = 'sha256:'+hashlib.sha256(lock).hexdigest()
        result_bundle.write_result_bundle(root, result=result, expected_artifact_roles=tuple(paths),
                                         artifact_paths=paths)
        return result, paths

    def test_complete_hundred_pod_bundle_replays_after_move_without_timing_claims(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            self.bundle_fixture(root)
            before = kata_trace.r04_coverage(root)
            moved = root.with_name('moved')
            root.rename(moved)
            self.assertEqual(kata_trace.r04_coverage(moved), before)
            self.assertEqual(before['applications'], 100)
            self.assertEqual(len(before['pods']), 100)
            self.assertEqual(len(before['proven_codes']), 5)
            self.assertFalse(before['timing_qualified'])
            self.assertFalse(before['csv_families_qualified'])
            self.assertFalse(before['fourteen_stages_qualified'])
            self.assertEqual(before['unresolved_codes'], list(kata_trace.R04_UNRESOLVED))
            application = before['pods'][0]['application']
            raw_line = b'2026-11-24T00:00:01Z stdout F Start the application'
            self.assertEqual(application['raw_sha256'], hashlib.sha256(raw_line).hexdigest())
            self.assertEqual(application['cri_timestamp'], '2026-11-24T00:00:01Z')

    def test_exact_measured_submit_marker_has_integer_and_movable_native_references(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            result, paths = self.bundle_fixture(root)
            commands = [json.loads(line) for line in (root/paths['commands.jsonl']).read_bytes()
                        .splitlines()]
            submit = commands[-1]['receipt']
            raw = (b'I1124 11:43:43.277588   22601 kubectl.go:32] '
                   b'%!s(int64=1795517023277576043) [CONTINUUM] 0400\n')
            (root/paths[submit+'.stderr']).write_bytes(raw)
            (root/'result.json').unlink()
            result_bundle.write_result_bundle(root, result=result,
                expected_artifact_roles=tuple(paths), artifact_paths=paths)
            coverage = kata_trace.r04_coverage(root)
            self.assertTrue('submission' in coverage)
            selected = coverage['submission']
            self.assertEqual(selected['timestamp_ns'], 1795517023277576043)
            self.assertIs(type(selected['timestamp_ns']), int)
            self.assertEqual(selected['file'], paths[submit+'.stderr'])
            self.assertEqual(selected['line'], 1)
            self.assertEqual(selected['raw_sha256'], hashlib.sha256(raw.rstrip(b'\n')).hexdigest())
            self.assertIn('0400', coverage['proven_codes'])
            self.assertNotIn('0400', coverage['unresolved_codes'])
            self.assertEqual(len(coverage['unresolved_codes']), 7)
            for flag in ('timing_qualified', 'clock_qualified', 'fourteen_stages_qualified',
                         'csv_families_qualified'):
                self.assertFalse(coverage[flag])
            moved = root.with_name('moved')
            root.rename(moved)
            self.assertEqual(kata_trace.r04_coverage(moved), coverage)

    def test_missing_submit_marker_or_legacy_request_keeps_0400_unresolved(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                result, paths = self.bundle_fixture(root)
                if legacy:
                    del paths['measured.request.json']
                    (root/'result.json').unlink()
                    result_bundle.write_result_bundle(root, result=result,
                        expected_artifact_roles=tuple(paths), artifact_paths=paths)
                coverage = kata_trace.r04_coverage(root)
                self.assertTrue('submission' in coverage)
                self.assertIsNone(coverage['submission'])
                self.assertEqual(len(coverage['proven_codes']), 5)
                self.assertIn('0400', coverage['unresolved_codes'])

    def test_rehashed_submit_binding_tamper_and_duplicates_fail(self):
        for fault in ('argv', 'controller', 'exit', 'boolean-exit', 'stdin', 'request-label',
                      'response-uid', 'response-label', 'response-kind', 'duplicate-command',
                      'duplicate-marker', 'invalid-marker', 'wrong-origin', 'wrong-line',
                      'bare-marker'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                result, paths = self.bundle_fixture(root)
                commands = [json.loads(line) for line in (root/paths['commands.jsonl']).read_bytes()
                            .splitlines()]
                command = commands[-1]
                submit = command['receipt']
                marker = (b'I1124 11:43:43.277588   22601 kubectl.go:32] '
                          b'%!s(int64=1795517023277576043) [CONTINUUM] 0400\n')
                (root/paths[submit+'.stderr']).write_bytes(marker)
                if fault == 'argv':
                    command['argv'][3] = 'apply'
                elif fault == 'controller':
                    command['vm_id'] = 2
                elif fault in ('exit', 'boolean-exit'):
                    command['returncode'] = 1 if fault == 'exit' else False
                elif fault == 'stdin':
                    (root/paths[submit+'.stdin']).write_bytes(b'{}')
                elif fault == 'request-label':
                    request = json.loads((root/paths['measured.request.json']).read_bytes())
                    request['metadata']['labels']['continuum.io/run'] = 'foreign'
                    raw = json.dumps(request).encode()
                    (root/paths['measured.request.json']).write_bytes(raw)
                    (root/paths[submit+'.stdin']).write_bytes(raw)
                elif fault.startswith('response-'):
                    response = json.loads((root/paths[submit+'.stdout']).read_bytes())
                    if fault == 'response-uid':
                        response['metadata']['uid'] = 'foreign'
                    elif fault == 'response-label':
                        response['metadata']['labels']['continuum.io/phase'] = 'warmup'
                    else:
                        response['kind'] = 'Pod'
                    (root/paths[submit+'.stdout']).write_text(json.dumps(response))
                elif fault == 'duplicate-command':
                    commands.append(command)
                elif fault == 'duplicate-marker':
                    (root/paths[submit+'.stderr']).write_bytes(marker+marker)
                elif fault == 'wrong-origin':
                    (root/paths[submit+'.stderr']).write_bytes(
                        marker.replace(b'kubectl.go:32', b'foreign.go:32'))
                elif fault == 'wrong-line':
                    (root/paths[submit+'.stderr']).write_bytes(
                        marker.replace(b'kubectl.go:32', b'kubectl.go:33'))
                elif fault == 'bare-marker':
                    (root/paths[submit+'.stderr']).write_bytes(marker.split(b'] ', 1)[1])
                else:
                    (root/paths[submit+'.stderr']).write_bytes(marker.replace(b'int64=', b'int64=1.'))
                (root/paths['commands.jsonl']).write_bytes(
                    b''.join(json.dumps(c).encode()+b'\n' for c in commands))
                (root/'result.json').unlink()
                result_bundle.write_result_bundle(root, result=result,
                    expected_artifact_roles=tuple(paths), artifact_paths=paths)
                with self.assertRaises(ValueError):
                    kata_trace.r04_coverage(root)

    def test_rehashed_identity_and_projection_substitutions_still_fail(self):
        for fault in ('pod', 'attempt', 'projection', 'process', 'log-path', 'partial-cri',
                      'typed-owner', 'typed-duplicate', 'typed-sync', 'stream-node', 'lock'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                result, paths = self.bundle_fixture(root)
                if fault in ('pod', 'attempt'):
                    path = root/paths['runtime-proof.json']
                    value = json.loads(path.read_bytes())
                    key = 'pod_uid' if fault == 'pod' else 'sandbox_attempt'
                    value['pods'][0]['current'][key] = 'foreign-pod' if fault == 'pod' else 1
                    path.write_text(json.dumps(value))
                elif fault == 'projection':
                    (root/paths['timing.kubelet.log']).write_bytes(b'changed\n')
                elif fault == 'process':
                    path = root/paths['timing.scheduler.process.after']
                    value = json.loads(path.read_bytes())
                    value['start_ticks'] += 1
                    path.write_text(json.dumps(value))
                elif fault.startswith('typed-'):
                    component = 'scheduler' if fault == 'typed-owner' else 'kubelet'
                    path = root/paths['timing.'+component+'.log']
                    lines = path.read_text().splitlines()
                    events = [json.loads(line.split('] ', 1)[1]) for line in lines]
                    if fault == 'typed-owner':
                        events[0]['owner_job_uid'] = 'foreign-job'
                    elif fault == 'typed-duplicate':
                        events.append(next(e for e in events
                                           if e['event'] == 'container_start_result'))
                    else:
                        next(e for e in events if e['event'] == '0514')['sync_id'] = 999
                    raw = ('\n'.join('[CONTINUUM-R03-CORRELATED-v1] '+json.dumps(e)
                                     for e in events)+'\n').encode()
                    path.write_bytes(raw)
                    if component == 'kubelet':
                        native = [{'__CURSOR': 'cursor'}]+[
                            {'_BOOT_ID': 'worker-boot', '_PID': '4809', 'MESSAGE': line}
                            for line in raw.decode().splitlines()]
                        journal = b''.join(json.dumps(r).encode()+b'\n' for r in native)
                        (root/paths['timing.kubelet.journal.jsonl']).write_bytes(journal)
                        timing_path = root/paths['timing-inputs.json']
                        value = json.loads(timing_path.read_bytes())
                        value['streams']['kubelet']['projection']['native_sha256'] = (
                            hashlib.sha256(journal).hexdigest())
                        timing_path.write_text(json.dumps(value))
                    else:
                        cri = b''.join(b'2026-11-24T00:00:00Z stderr F '+line+b'\n'
                                       for line in raw.splitlines())
                        (root/paths['timing.scheduler.cri']).write_bytes(cri)
                        for suffix in ('before', 'after'):
                            capture_path = root/paths['timing.scheduler.log.'+suffix+'.json']
                            value = json.loads(capture_path.read_bytes())
                            value.update(data=base64.b64encode(cri).decode(), bytes=len(cri),
                                         sha256=hashlib.sha256(cri).hexdigest())
                            capture_path.write_text(json.dumps(value))
                elif fault == 'stream-node':
                    path = root/paths['timing-inputs.json']
                    value = json.loads(path.read_bytes())
                    value['streams']['kubelet'].update(node_uid='controller-node',
                                                       boot_id='controller-boot')
                    path.write_text(json.dumps(value))
                elif fault == 'lock':
                    (root/'experiment_lock.json').write_bytes(b'changed lock\n')
                else:
                    path = root/paths['command-0001.stdout']
                    value = json.loads(path.read_bytes())
                    if fault == 'log-path':
                        value['path'] = '/var/log/pods/foreign/empty/0.log'
                    else:
                        raw = base64.b64decode(value['data']).replace(b' stdout F ', b' stdout P ')
                        value.update(data=base64.b64encode(raw).decode(), bytes=len(raw),
                                     sha256=hashlib.sha256(raw).hexdigest())
                        (root/paths['measured-pod-1.application.cri']).write_bytes(raw)
                    path.write_text(json.dumps(value))
                (root/'result.json').unlink()
                result_bundle.write_result_bundle(root, result=result,
                    expected_artifact_roles=tuple(paths), artifact_paths=paths)
                with self.assertRaises(ValueError):
                    kata_trace.r04_coverage(root)

    def test_shared_selector_returns_five_codes_without_application_association(self):
        with tempfile.TemporaryDirectory() as temporary:
            events, proof = self.typed_fixture(Path(temporary))
            selected, results = analysis.correlated_selection(
                events, proof['current'], proof['current_cri'])
            self.assertEqual(set(selected), {'0028', '0277', '0124', '0500', '0514'})
            self.assertEqual(set(results), {'create_result', 'container_result', 'queue_result'})
            self.assertNotIn('application', selected)

    def test_shared_selector_refuses_duplicate_or_wrong_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            events, proof = self.typed_fixture(Path(temporary))
            terminal = next(e for e in events if e['event'] == 'container_start_result')
            with self.assertRaisesRegex(ValueError, 'ambiguous|conflicting'):
                analysis.correlated_selection(events+[terminal], proof['current'],
                                              proof['current_cri'])
            proof['current_cri']['sandbox_attempt'] = 1
            with self.assertRaisesRegex(ValueError, 'sandbox_attempt'):
                analysis.correlated_selection(events, proof['current'], proof['current_cri'])

    def test_manifest_preflight_refuses_oversized_declarations_and_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root/'receipt'
            target.write_text('{}')
            (root/'result.json').symlink_to(target)
            with self.assertRaises((ValueError, OSError)):
                kata_trace.r04_coverage(root)
            (root/'result.json').unlink()
            (root/'result.json').write_text(json.dumps({'artifacts': {
                'large': {'size': kata_trace.R04_BUNDLE_CAP+1}}}))
            with self.assertRaisesRegex(ValueError, 'bound'):
                kata_trace.r04_coverage(root)

    def test_manifest_aggregate_cap_includes_real_pilot_size_but_remains_finite(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = {str(i): {'size': 32*1024*1024} for i in range(10)}
            for extra in (0, 1):
                with self.subTest(extra=extra):
                    declared = {'artifacts': {**artifacts, 'tail': {'size': extra}}}
                    (root/'result.json').write_text(json.dumps(declared))
                    with patch.object(result_bundle, 'load_result_bundle',
                                      return_value=declared) as authenticate:
                        if extra:
                            with self.assertRaisesRegex(ValueError, 'R04 bundle byte bound'):
                                kata_trace._R04Inputs(root)
                            authenticate.assert_not_called()
                        else:
                            self.assertEqual(kata_trace._R04Inputs(root).receipt, declared)
                            authenticate.assert_called_once_with(root)


class KataTimingCase(unittest.TestCase):
    """Give each test an isolated timing capture and its own guest identities."""

    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        (self.root/'benchmark').mkdir()
        controller = SimpleNamespace(vm_id=1, name='controller_user', ip='192.0.2.1')
        worker = SimpleNamespace(vm_id=2, name='worker_user', ip='192.0.2.2')
        deployment = SimpleNamespace(ssh_key=self.root/'key', known_hosts=self.root/'hosts')
        self.run = runtime._Run(self.root, deployment, controller, worker, 'image', 'config', {},
                                'jaeger', 'owner', applications=100)
        self.capture = timing_inputs.Capture(self.run, SimpleNamespace(config={}),
                                             None, (), None)
        self.capture.root.mkdir()


class KataTimingInputTests(KataTimingCase):
    """Check the inputs to startup and resource timing analysis."""

    def _successor_create(self, label='successor'):
        directory = self.root/label/('a'*32)
        (directory/'benchmark').mkdir(parents=True)
        run = runtime._Run(directory, self.run.deployment, self.run.controller, self.run.worker,
                           'image', 'config', {}, 'jaeger', 'owner', applications=100)
        artifact = SimpleNamespace(source={
            'commit': '1b4ffff113e941f5197a7161b86e04f85ce40795',
            'patch_sha256': 'bc36a71cd539ce07e1e6622d1d4e78c1427940355c35d6c49c1ce591594b2bc1'})
        capture = timing_inputs.Capture(run, SimpleNamespace(config={'node_artifact': {}}),
                                        None, (), None)
        with (patch.object(timing_inputs, 'read_node_manifest', return_value=artifact) as verify,
              patch.object(r03, 'software_images', return_value={})):
            capture.inputs()
        verify.assert_called_once_with({})
        name = 'kata-'+directory.name+'-measured'
        labels = {'continuum.io/run': directory.name, 'continuum.io/phase': 'measured'}
        request = runtime.job(name, labels, runtime.shared._hostname(run.worker), 'image',
                              applications=100)
        run.current = {'name': name, 'labels': labels, 'request': request, 'attempted': True,
                       'count': 100}
        response = {**request, 'metadata': {**request['metadata'],
            'uid': 'a0000000-0000-4000-8000-000000000001', 'resourceVersion': '42'}}
        record = {'schema_version': 1, 'event': '0401', 'phase': 'pre_create',
            'wall_ns': 1794826800123456790, 'component': 'kubectl', 'pid': 123,
            'local_event_id': 1, 'namespace': 'default', 'job_name': name,
            'job_uid': response['metadata']['uid'], 'resource_version': '42'}
        return run, artifact, request, response, record

    @staticmethod
    def _successor_stderr(record):
        return (b'I1116 12:00:00.123456       123 kubectl.go:32] '
                b'%!s(int64=1794826800123456789) [CONTINUUM] 0400\n'
                b'I1116 12:00:00.123457       123 continuum_r04.go:46] '
                b'[CONTINUUM-R04-CORRELATED-v1] '+json.dumps(record).encode()+b'\n'
                b'I1116 12:00:00.123458       123 kubectl.go:38] '
                b'%!s(int64=1794826800123456791) [CONTINUUM] 0402\n')

    def test_successor_exact_create_uses_once_verified_input_and_preserves_native_bytes(self):
        run, artifact, request, response, record = self._successor_create()
        stdout, stderr = json.dumps(response).encode(), self._successor_stderr(record)
        args = ('/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                'create', '-f', '-', '-o', 'json')
        with (patch.object(timing_inputs, 'read_node_manifest') as verify,
              patch.object(runtime.execution, 'capture', return_value=(0, stdout, stderr))):
            self.assertEqual(run.command(run.controller, args,
                payload=runtime.canonical_json(request)), stdout)
        verify.assert_not_called()
        self.assertIs(run.node_artifact, artifact)
        self.assertEqual((run.directory/'benchmark/command-0001.stderr').read_bytes(), stderr)
        self.assertEqual((run.directory/'benchmark/command-0001.stdout').read_bytes(), stdout)

    def test_successor_create_rejects_wrong_scope_identity_framing_and_extra_records(self):
        # Each mutation executes the real command policy and retains its raw receipt.
        # pylint: disable=too-many-branches,too-many-statements
        faults = ('uid', 'name', 'namespace', 'resource_version', 'pid', 'phase', 'event',
                  'schema_bool', 'wall_float', 'wall_order', 'local_event', 'extra_key',
                  'duplicate_key', 'duplicate_response_key', 'helper_line', 'outer_pid',
                  'extra_line', 'extra_marker', 'missing_marker', 'empty_stderr', 'nonzero',
                  'wrong_guest', 'wrong_argv', 'wrong_payload', 'warmup', 'count',
                  'wrong_cohort', 'no_capture', 'response_kind')
        for fault in faults:
            with self.subTest(fault=fault):
                run, artifact, request, response, record = self._successor_create(fault)
                args = ('/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                        'create', '-f', '-', '-o', 'json')
                guest, status = run.controller, 0
                if fault in ('uid', 'name', 'namespace'):
                    record[{'uid': 'job_uid', 'name': 'job_name'}.get(fault, fault)] = 'wrong'
                elif fault == 'resource_version':
                    record['resource_version'] = '43'
                elif fault == 'pid':
                    record['pid'] = 124
                elif fault in ('phase', 'event'):
                    record[fault] = 'wrong'
                elif fault == 'schema_bool':
                    record['schema_version'] = True
                elif fault == 'wall_float':
                    record['wall_ns'] = float(record['wall_ns'])
                elif fault == 'wall_order':
                    record['wall_ns'] = 1
                elif fault == 'local_event':
                    record['local_event_id'] = 2
                elif fault == 'extra_key':
                    record['unexpected'] = 'value'
                elif fault == 'nonzero':
                    status = 1
                elif fault == 'wrong_guest':
                    guest = run.worker
                elif fault == 'wrong_argv':
                    args = (*args[:3], 'apply', *args[4:])
                elif fault == 'warmup':
                    run.current['labels']['continuum.io/phase'] = 'warmup'
                elif fault == 'count':
                    run.current['count'] = 1
                elif fault == 'wrong_cohort':
                    artifact.source['commit'] = 'f'*40
                elif fault == 'no_capture':
                    run.node_artifact = None
                elif fault == 'response_kind':
                    response['kind'] = 'Pod'
                stdout, stderr = json.dumps(response).encode(), self._successor_stderr(record)
                payload = runtime.canonical_json(request)
                if fault == 'wrong_payload':
                    payload += b' '
                elif fault == 'duplicate_key':
                    stderr = stderr.replace(b'"event": "0401"', b'"event": "0401", "event": "0401"')
                elif fault == 'duplicate_response_key':
                    stdout = stdout.replace(b'"kind": "Job"', b'"kind": "Job", "kind": "Job"')
                elif fault == 'helper_line':
                    stderr = stderr.replace(b'continuum_r04.go:46', b'continuum_r04.go:47')
                elif fault == 'outer_pid':
                    stderr = stderr.replace(b'123 kubectl.go:38', b'124 kubectl.go:38')
                elif fault == 'extra_line':
                    stderr += b'unknown warning\n'
                elif fault == 'extra_marker':
                    stderr += stderr.splitlines(keepends=True)[1]
                elif fault == 'missing_marker':
                    stderr = b''.join(stderr.splitlines(keepends=True)[::2])
                elif fault == 'empty_stderr':
                    stderr = b''
                with (patch.object(runtime.execution, 'capture',
                                   return_value=(status, stdout, stderr)),
                      self.assertRaises(ValueError)):
                    run.command(guest, args, payload=payload)
                self.assertEqual((run.directory/'benchmark/command-0001.stderr').read_bytes(),
                                 stderr)

    def test_successor_inputs_publish_only_after_complete_existing_authentication(self):
        artifact = SimpleNamespace(source={
            'commit': '1b4ffff113e941f5197a7161b86e04f85ce40795',
            'patch_sha256': 'bc36a71cd539ce07e1e6622d1d4e78c1427940355c35d6c49c1ce591594b2bc1'})
        self.capture.selection.config['node_artifact'] = {}
        with (patch.object(timing_inputs, 'read_node_manifest', return_value=artifact),
              patch.object(r03, 'software_images', side_effect=ValueError('image identity')),
              self.assertRaisesRegex(ValueError, 'image identity')):
            self.capture.inputs()
        self.assertIsNone(self.run.node_artifact)

    def test_successor_requires_exact_source_commit_and_keeps_legacy_pair_policy(self):
        self.capture.selection.config['node_artifact'] = {}
        for source in (
                {'commit': 'f'*40, 'patch_sha256': timing_inputs.R04_PATCH_SHA256},
                {'commit': timing_inputs.R04_SOURCE_COMMIT, 'patch_sha256': 'f'*64}):
            with (self.subTest(source=source),
                  patch.object(timing_inputs, 'read_node_manifest',
                               return_value=SimpleNamespace(source=source)),
                  patch.object(r03, 'software_images') as images,
                  self.assertRaisesRegex(ValueError, 'Unrecognized')):
                self.capture.inputs()
            images.assert_not_called()
            self.assertIsNone(self.run.node_artifact)
        _, _, _, _, record = self._successor_create('legacy-pair')
        pair = b''.join(self._successor_stderr(record).splitlines(keepends=True)[::2])
        for artifact in (None, SimpleNamespace(source={'patch_sha256': trace.PATCH_SHA256})):
            with self.subTest(artifact=artifact):
                if artifact is not None:
                    with (patch.object(timing_inputs, 'read_node_manifest',
                                       return_value=artifact),
                          patch.object(r03, 'software_images', return_value={})):
                        self.capture.inputs()
                else:
                    self.run.node_artifact = None
                with patch.object(runtime.execution, 'capture', return_value=(0, b'{}', pair)):
                    self.assertEqual(self.run.command(self.run.controller,
                        ('/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                         'create', '-f', '-', '-o', 'json'), payload=b'current'), b'{}')

    def test_complete_raw_sources_use_current_components_and_keep_semantics_held(self):
        self.capture.root.rmdir()
        self.capture.forwards = SimpleNamespace(
            registry=SimpleNamespace(guest_authority='registry',
                destination=lambda declaration: declaration.local_name))
        artifact = SimpleNamespace(source={'patch_sha256': trace.PATCH_SHA256},
                                   member_hashes={'kubelet': 'e'*64})
        nodes, pods, images, records = [], [], {}, {}
        for guest in (self.run.controller, self.run.worker):
            node = {'metadata': {'name': guest.name.replace('_', ''),
                                'uid': f'a0000000-0000-0000-0000-{guest.vm_id:012d}'},
                    'status': {'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
                               'conditions': [{'type': 'Ready', 'status': 'True'}],
                               'nodeInfo': {'bootID': 'boot'+str(guest.vm_id)}}}
            nodes.append(node)
            self.run.node_identities[guest.vm_id] = {'node_uid': node['metadata']['uid'],
                                                   'boot_id': 'boot'+str(guest.vm_id)}
        for index, role in enumerate(timing_inputs.COMPONENTS, 1):
            cid, uid = f'{index:064x}', f'{index:032x}'
            alias = 'pinned-'+role
            image = SimpleNamespace(immutable_ref='registry/'+alias+'@sha256:'+'a'*64,
                identity=SimpleNamespace(config_digest='sha256:'+'d'*64,
                                         manifest_digest='sha256:'+'a'*64))
            images[role] = (SimpleNamespace(local_name=alias, source_ref='pinned-source'), image)
            log = '/var/log/pods/kube-system_'+role+'_'+uid+'/'+role+'/0.log'
            records[cid] = {'status': {'id': cid, 'metadata': {'attempt': 0},
                'labels': {'io.kubernetes.pod.uid': uid}, 'logPath': log,
                'imageRef': image.immutable_ref}, 'info': {'pid': index+10}}
            pods.append({'metadata': {'name': 'kube-'+role+'-controlleruser',
                'namespace': 'kube-system', 'uid': f'b0000000-0000-0000-0000-{index:012d}',
                'labels': {'component': 'kube-'+role}, 'annotations': {
                    'kubernetes.io/config.source': 'file', 'kubernetes.io/config.mirror': uid,
                    'kubernetes.io/config.hash': uid}, 'ownerReferences': [{
                    'kind': 'Node', 'controller': True, 'name': 'controlleruser',
                    'uid': nodes[0]['metadata']['uid']}]},
                'spec': {'nodeName': 'controlleruser',
                         'containers': [{'image': 'registry/'+alias}]},
                'status': {'containerStatuses': [{'containerID': 'containerd://'+cid,
                                                  'restartCount': 0, 'ready': True}]}})
        listings = []
        def capture(argv, payload, _timeout):
            args = shlex.split(argv[-1])
            if args[0] == '/usr/bin/kubectl':
                if 'pods' in args:
                    listings.append('pods')
                result = {'items': nodes if 'nodes' in args else pods}
            elif '/usr/bin/crictl' in args:
                result = records[args[-1]]
            elif args[0] == 'systemctl':
                return 0, b'41\n', b''
            elif 'journalctl' in args:
                raw = b'{"__CURSOR":"cursor"}\n'
                if '--show-cursor' in args:
                    raw += b'-- cursor: cursor\n'
                else:
                    raw += b'{"_BOOT_ID":"boot2","_PID":"41","MESSAGE":"native"}\n'
                return 0, raw, b''
            else:
                request = json.loads(payload)
                if request['action'] == 'process':
                    pid = request['pid']
                    cid = f'{pid-10:064x}' if pid != 41 else ''
                    result = {'boot_id': 'boot2' if pid == 41 else 'boot1', 'host_pid': pid,
                        'namespace_pid': pid if pid == 41 else 1, 'start_ticks': 100,
                        'executable_sha256': 'e'*64, 'cmdline_sha256': 'f'*64,
                        'executable': '/binary', 'cgroup': '/containerd-'+cid}
                else:
                    raw = b'2026-11-23T00:00:00Z stderr F native\n'
                    result = {'boot_id': 'boot1', 'bytes': len(raw), 'device': 1, 'inode': 2,
                              'sha256': hashlib.sha256(raw).hexdigest(),
                              'data': base64.b64encode(raw).decode()}
            return 0, json.dumps(result).encode(), b''
        with (patch.object(timing_inputs, 'read_node_manifest', return_value=artifact),
              patch.object(r03, 'software_images', return_value=images),
              patch.object(runtime.execution, 'capture', side_effect=capture)):
            self.capture.selection.config['node_artifact'] = {'explicit': 'node input'}
            self.capture.begin()
            for index in range(100):
                self.run.save(f'measured-{index}.application.cri', b'existing functional input')
            self.capture.finish()
        manifest = json.loads((self.root/'benchmark/timing-inputs.json').read_bytes())
        self.assertEqual(manifest['errors'], [])
        self.assertTrue(manifest['raw_complete'])
        self.assertFalse(manifest['timing_qualified'])
        self.assertEqual(set(manifest['streams']), {*timing_inputs.COMPONENTS, 'kubelet'})
        self.assertEqual(listings, ['pods', 'pods'])
        self.assertNotIn('0401', (self.capture.root/'apiserver.log').read_text())
        self.assertIn('Atomic create has no apply-only0401', '\n'.join(manifest['holds']))

    def test_component_raw_is_preserved_before_rotation_refusal(self):
        for fault in ('inode', 'prefix', 'partial', 'cap'):
            with self.subTest(fault=fault):
                raw = b'2026-11-23T00:00:00Z stderr F original\n'
                self.capture.components['apiserver.1'] = {
                    'guest': self.run.controller, 'identity': (None, None, 4, '/0.log'),
                    'log': {'device': 1, 'inode': 2}, 'prefix': raw}
                self.capture.software_images['apiserver'] = (None, SimpleNamespace(
                    identity=SimpleNamespace(manifest_digest='sha256:'+'a'*64)))
                self.capture.nodes[1] = {'metadata': {'uid': 'node'},
                    'status': {'nodeInfo': {'bootID': 'boot'}}}
                changed = raw+b'2026-11-23T00:00:01Z stderr F next\n'
                row = {'device': 1, 'inode': 3 if fault == 'inode' else 2}
                if fault == 'prefix':
                    changed = changed.replace(b'original', b'replaced')
                elif fault == 'partial':
                    changed = changed[:-1]
                elif fault == 'cap':
                    changed = b'x'*(trace.RAW_CAP+1)
                with patch.object(self.capture, 'read_log', return_value=(row, changed)):
                    with self.assertRaises(ValueError):
                        self.capture.collect_component_log('apiserver')
                self.assertEqual((self.capture.root/'apiserver.cri').read_bytes(), changed)
                for path in list(self.capture.root.iterdir()):
                    path.unlink()
                self.run.artifacts.clear()

    def test_kubelet_cursor_failure_retains_raw_and_rejects_projection(self):
        self.capture.components['kubelet'] = {'pid': 41}
        self.capture.cursor = 'exact-cursor'
        self.capture.processes['kubelet'] = {'boot_id': 'boot'}
        raw = b'{"__CURSOR":"wrong","MESSAGE":"payload"}\n'
        with patch.object(runtime.execution, 'capture', return_value=(0, raw, b'')):
            with self.assertRaisesRegex(ValueError, 'journal boundary'):
                self.capture.collect_kubelet()
        self.assertEqual((self.capture.root/'kubelet.journal.jsonl').read_bytes(), raw)
        self.assertNotIn('timing.kubelet.log', self.run.artifacts)

    def prepare_kubelet(self):
        self.capture.components['kubelet'] = {'pid': 41}
        self.capture.cursor = 'exact-cursor'
        self.capture.processes['kubelet'] = {'boot_id': 'boot'}
        self.capture.artifact = SimpleNamespace(member_hashes={'kubelet': 'e'*64})
        self.capture.nodes[2] = {'metadata': {'uid': 'node'},
                                 'status': {'nodeInfo': {'bootID': 'boot'}}}

    def test_r04_accepts_metadata_heavy_journal_above_r03_limit(self):
        self.prepare_kubelet()
        row = {'_BOOT_ID': 'boot', '_PID': '41', 'MESSAGE': 'exact native message',
               'metadata': 'x'*(24*1024*1024)}
        raw = b'{"__CURSOR":"exact-cursor"}\n'+json.dumps(row).encode()+b'\n'
        with patch.object(runtime.execution, 'capture', return_value=(0, raw, b'')):
            with patch.object(self.capture, 'process') as process:
                self.capture.collect_kubelet()
        self.assertEqual((self.capture.root/'kubelet.journal.jsonl').read_bytes(), raw)
        self.assertEqual((self.capture.root/'kubelet.log').read_bytes(), b'exact native message\n')
        self.assertEqual(self.capture.streams['kubelet']['projection']['native_sha256'],
                         hashlib.sha256(raw).hexdigest())
        process.assert_called_once_with('kubelet', self.run.worker, 41,
                                        expected='e'*64, suffix='after')
        with self.assertRaisesRegex(ValueError, 'journal byte/line cap'):
            trace.journal_messages(raw.split(b'\n', 1)[1], 'boot', 41)
        with (patch.object(self.capture, 'command', return_value=raw),
              self.assertRaisesRegex(ValueError, 'native journal byte cap')):
            r03._Run.collect_kubelet(self.capture)

    def test_r04_journal_size_and_identity_refusals_preserve_raw(self):
        for fault in ('native_cap', 'projection_cap', 'boot', 'pid', 'partial'):
            with self.subTest(fault=fault):
                self.prepare_kubelet()
                row = {'_BOOT_ID': 'other' if fault == 'boot' else 'boot',
                       '_PID': '42' if fault == 'pid' else '41', 'MESSAGE': 'native'}
                if fault == 'projection_cap':
                    row['MESSAGE'] = 'x'*trace.RAW_CAP
                raw = b'{"__CURSOR":"exact-cursor"}\n'+json.dumps(row).encode()+b'\n'
                if fault == 'native_cap':
                    raw = b'x'*(32*1024*1024+1)
                elif fault == 'partial':
                    raw = raw[:-1]
                detail = {'native_cap': 'native journal byte cap',
                          'projection_cap': 'journal projection byte cap',
                          'boot': 'journal boot changed',
                          'pid': 'another kubelet process',
                          'partial': 'journal byte/line cap'}[fault]
                with (patch.object(runtime.execution, 'capture', return_value=(0, raw, b'')),
                      self.assertRaisesRegex(ValueError, detail)):
                    self.capture.collect_kubelet()
                self.assertEqual((self.capture.root/'kubelet.journal.jsonl').read_bytes(), raw)
                self.assertNotIn('timing.kubelet.log', self.run.artifacts)
                self.assertNotIn('kubelet', self.capture.streams)
                for path in list(self.capture.root.iterdir()):
                    path.unlink()
                self.run.artifacts.clear()

    def test_finish_attempts_all_sources_and_restores_common_deadline(self):
        self.run.phase_deadline = 123
        self.capture.started = True
        self.capture.artifact = SimpleNamespace(member_hashes={'kubelet': 'a'*64}, source={})
        calls = []
        def fail(role):
            calls.append(role)
            raise RuntimeError('native '+role)
        with (patch.object(self.capture, 'ready_nodes', side_effect=lambda *_: fail('nodes')),
              patch.object(self.capture, 'collect_component_log', side_effect=fail),
              patch.object(self.capture, 'component',
                           side_effect=lambda role, _: fail(role+' pid')),
              patch.object(self.capture, 'collect_kubelet', side_effect=lambda: fail('kubelet'))):
            self.capture.finish()
        self.assertEqual(calls, ['nodes', 'apiserver', 'apiserver pid',
            'controller-manager', 'controller-manager pid', 'scheduler', 'scheduler pid',
            'kubelet'])
        manifest = json.loads((self.root/'benchmark/timing-inputs.json').read_bytes())
        self.assertFalse(manifest['raw_complete'])
        self.assertFalse(manifest['timing_qualified'])
        self.assertEqual(len(manifest['errors']), 8)
        self.assertEqual(self.run.phase_deadline, 123)

    def test_command_uses_driver_raw_capture_and_shared_remaining_budget(self):
        self.run.phase_deadline = 20
        with (patch.object(runtime.time, 'monotonic', return_value=21),
              patch.object(runtime.execution, 'capture') as peer,
              self.assertRaisesRegex(TimeoutError, 'deadline exhausted')):
            self.capture.command(self.run.worker, ('native',), receipt='expired')
        peer.assert_not_called()

    def test_apiserver_uses_the_same_current_component_binding_as_r03(self):
        self.capture.components['apiserver.1'] = {'guest': self.run.controller,
            'identity': ('pod', 'c'*64, 7, '/var/log/pods/default_x/empty/0.log')}
        with (patch.object(r03._Run, 'control_plane') as bind,
              patch.object(self.capture, 'process') as process,
              patch.object(self.capture, 'read_log', return_value=({'inode': 2}, b'prefix'))):
            self.capture.component('apiserver', 'before')
        bind.assert_called_once_with('before', 'apiserver')
        self.assertEqual(process.call_args.kwargs['cid'], 'containerd://'+'c'*64)
        self.assertEqual(self.capture.components['apiserver.1']['prefix'], b'prefix')

    def test_kubelet_uses_node_artifact_sha_and_never_kata_binary_hash(self):
        self.capture.artifact = SimpleNamespace(member_hashes={'kubelet': 'e'*64})
        with (patch.object(self.capture, 'command', side_effect=[
                b'41\n', b'{"__CURSOR":"cursor"}\n-- cursor: cursor\n']),
              patch.object(self.capture, 'process') as process):
            self.capture.kubelet_begin()
        self.assertEqual(process.call_args.kwargs['expected'], 'e'*64)
        self.assertEqual(self.capture.cursor, 'cursor')

    def test_process_replacement_keeps_native_raw_and_refuses_continuity(self):
        self.capture.nodes[1] = {'status': {'nodeInfo': {'bootID': 'boot'}}}
        cid = 'c'*64
        record = {'boot_id': 'boot', 'host_pid': 12, 'namespace_pid': 1, 'start_ticks': 9,
                  'executable_sha256': 'e'*64, 'cmdline_sha256': 'f'*64, 'executable': '/binary',
                  'cgroup': '/containerd-'+cid}
        def response(*_args):
            return 0, json.dumps(record).encode(), b''
        with patch.object(runtime.execution, 'capture', side_effect=response):
            self.capture.process('apiserver', self.run.controller, 12, cid='containerd://'+cid)
            record['start_ticks'] = 10
            with self.assertRaisesRegex(ValueError, 'process changed'):
                self.capture.process('apiserver', self.run.controller, 12,
                                     cid='containerd://'+cid, suffix='after')
        self.assertEqual(json.loads((self.capture.root/'apiserver.process.after').read_bytes())
                         ['start_ticks'], 10)

    def test_final_deadline_is_shared_by_all_actual_driver_commands(self):
        now = [0]
        def response(*_args):
            now[0] = 61
            return 0, b'raw', b''
        def query(*_args):
            self.capture.command(self.run.worker, ('native',))
        with (patch.object(runtime.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(runtime.execution, 'capture', side_effect=response) as peer,
              patch.object(self.capture, 'ready_nodes', side_effect=query),
              patch.object(self.capture, 'collect_component_log', side_effect=query),
              patch.object(self.capture, 'component', side_effect=query),
              patch.object(self.capture, 'collect_kubelet', side_effect=query)):
            self.capture.finish()
        self.assertEqual(peer.call_count, 1)
        self.assertEqual(self.run.serial, 1)
        self.assertIsNone(self.run.phase_deadline)
        self.assertEqual(len(self.capture.errors), 7)
        self.assertIn('command-0001.stdout', self.run.artifacts)

    def test_named_receipt_failure_does_not_replace_native_primary(self):
        primary = RuntimeError('native failure')
        def command(*_args, **_kwargs):
            self.run.serial += 1
            self.run.save('command-0001.stdout', b'raw')
            raise primary
        with (patch.object(self.run, 'command', side_effect=command),
              patch.object(self.capture, 'save', side_effect=OSError('alias failed')),
              self.assertRaises(RuntimeError) as caught):
            self.capture.command(self.run.worker, ('native',), receipt='failed')
        self.assertIs(caught.exception, primary)

    def test_actual_driver_keeps_warmup_primary_cleanup_and_functional_verdict(self):
        for primary in (None, RuntimeError('measured primary'), KeyboardInterrupt('interrupted')):
            with self.subTest(measured_failure=primary):
                directory = self.root/type(primary).__name__/('a'*32)
                directory.mkdir(parents=True)
                run = self.run
                run.directory, run.artifacts, run.proofs = directory, {}, {}
                run.reference = '127.0.0.1:5000/empty@sha256:'+'b'*64
                run.config_digest = 'sha256:'+'a'*64
                events = []
                def execute(*, warmup):
                    phase = 'warmup' if warmup else 'measured'
                    events.append(phase)
                    if not warmup and primary is not None:
                        raise primary
                    run.save(phase+'.completed.json', b'{}\n')
                    if not warmup:
                        run.proofs = dict.fromkeys(range(100))
                def start_resources():
                    events.append('resources.clock.start')
                    return 45
                collector = SimpleNamespace(started=False, resources=SimpleNamespace(
                    start_clock_window=start_resources,
                    finish_clock_window=lambda: events.append('resources.clock.finish'),
                    begin=lambda: events.append('resources.baseline')))
                def begin():
                    events.append('capture.begin')
                    collector.started = True
                def finish():
                    events.append('capture.finish')
                    if primary is not None:
                        raise ValueError('secondary collection failure')
                    run.save('timing-inputs.json',
                             b'{"raw_complete":false,"timing_qualified":false}')
                collector.begin, collector.finish = begin, finish
                image = SimpleNamespace(immutable_ref=run.reference,
                    identity=SimpleNamespace(config_digest=run.config_digest,
                                             manifest_digest='sha256:'+'b'*64))
                selection = SimpleNamespace(id='kata', config={'kata_artifact': {}})
                plan = SimpleNamespace(phases=[SimpleNamespace(phase='software', images=())])
                experiment = SimpleNamespace(benchmark=SimpleNamespace(config={
                    **runtime.OPTIONS, 'applications_per_worker': 100}))
                forwards = SimpleNamespace(registry=SimpleNamespace(guest_authority='registry'))
                def command(*_args, **_kwargs):
                    return json.dumps({'status': {'id': run.config_digest,
                        'repoDigests': [run.reference]}}).encode()
                def traces():
                    events.append('traces')
                    run.save('trace-proof.json', b'{}\n')
                with (patch.object(runtime, 'planned_scope', return_value=(
                        'owner', 1, 2, selection,
                        {'worker': SimpleNamespace(source_ref='source')})),
                      patch.object(runtime.shared, '_bound_images', return_value=(
                        {1: run.controller, 2: run.worker}, {'worker': (None, image)})),
                      patch.object(runtime, 'verified_image_ref', return_value='jaeger'),
                      patch.object(runtime, '_Run', return_value=run),
                      patch.object(runtime.timing_inputs, 'Capture', return_value=collector),
                      patch.object(run, 'nodes', side_effect=lambda: events.append('nodes')),
                      patch.object(run, 'collector'), patch.object(run, 'capacity'),
                      patch.object(run, 'command', side_effect=command),
                      patch.object(run, 'execute', side_effect=execute),
                      patch.object(run, 'cleanup', side_effect=lambda: events.append('cleanup')),
                      patch.object(run, 'traces', side_effect=traces),
                      patch.object(runtime.time, 'sleep', side_effect=lambda n:
                                   events.append(('settle', n)))):
                    if primary is not None:
                        with self.assertRaises(runtime.execution.BenchmarkFailure) as raised:
                            runtime.run_benchmark(experiment, plan, None, None, (),
                                                  forwards, directory)
                        self.assertIs(raised.exception.__cause__, primary)
                        notes = getattr(primary, '__notes__', ())
                        self.assertIn('secondary collection failure', '\n'.join(notes))
                        self.assertEqual(raised.exception.evidence.cleanup, 'succeeded')
                        self.assertEqual(raised.exception.evidence.metrics[
                            'trace.current_anchors'], 0.0)
                    else:
                        result = runtime.run_benchmark(experiment, plan, None, None, (),
                                                       forwards, directory)
                        self.assertEqual(result.status, 'succeeded')
                        self.assertEqual(result.counts['applications.completed'], 100)
                        self.assertFalse(any('seconds' in name for name in result.metrics))
                begin_index = events.index('capture.begin')
                end_index = events.index('capture.finish')
                self.assertLess(events.index('warmup'), events.index('cleanup'))
                self.assertLess(events.index('cleanup'), events.index('resources.clock.start'))
                self.assertLess(events.index('resources.clock.start'),
                                events.index(('settle', 45)))
                self.assertLess(events.index(('settle', 45)), events.index('resources.baseline'))
                self.assertLess(events.index('resources.baseline'), begin_index)
                self.assertLess(begin_index, events.index('measured'))
                self.assertEqual(events[end_index+1:end_index+3],
                                 ['resources.clock.finish', 'cleanup'])
