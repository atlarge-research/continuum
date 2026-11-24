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


class KataTimingInputTests(unittest.TestCase):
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
        with (patch.object(timing_inputs, 'verify_node_artifact', return_value=artifact),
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
        for fail in (False, True):
            with self.subTest(measured_failure=fail):
                directory = self.root/str(fail)/('a'*32)
                directory.mkdir(parents=True)
                run = self.run
                run.directory, run.artifacts, run.proofs = directory, {}, {}
                run.reference = '127.0.0.1:5000/empty@sha256:'+'b'*64
                run.config_digest = 'sha256:'+'a'*64
                events = []
                primary = RuntimeError('measured primary')
                def execute(*, warmup):
                    phase = 'warmup' if warmup else 'measured'
                    events.append(phase)
                    if not warmup and fail:
                        raise primary
                    run.save(phase+'.completed.json', b'{}\n')
                    if not warmup:
                        run.proofs = dict.fromkeys(range(100))
                collector = SimpleNamespace(started=False)
                def begin():
                    events.append('capture.begin')
                    collector.started = True
                def finish():
                    events.append('capture.finish')
                    if fail:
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
                      patch.object(runtime, 'verify_archive'),
                      patch.object(runtime, 'archive_hashes', return_value={}),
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
                    if fail:
                        with self.assertRaises(runtime.execution.BenchmarkFailure) as raised:
                            runtime.run_benchmark(experiment, plan, None, None, (),
                                                  forwards, directory)
                        self.assertIs(raised.exception.__cause__, primary)
                        self.assertIn('secondary collection failure', '\n'.join(primary.__notes__))
                        self.assertEqual(raised.exception.evidence.cleanup, 'succeeded')
                    else:
                        result = runtime.run_benchmark(experiment, plan, None, None, (),
                                                       forwards, directory)
                        self.assertEqual(result.status, 'succeeded')
                        self.assertEqual(result.counts['applications.completed'], 100)
                        self.assertFalse(any('seconds' in name for name in result.metrics))
                begin_index = events.index('capture.begin')
                end_index = events.index('capture.finish')
                self.assertLess(events.index('warmup'), events.index('cleanup'))
                self.assertLess(events.index(('settle', 10)), begin_index)
                self.assertLess(begin_index, events.index('measured'))
                self.assertEqual(events[end_index+1], 'cleanup')
