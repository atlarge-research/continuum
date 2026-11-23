"""Offline R03 planning, native identity and failure-ordering checks."""

# pylint: disable=protected-access,missing-function-docstring,missing-class-docstring
# Native-shaped API fixtures intentionally spell out the complete service-account projection.
# pylint: disable=duplicate-code

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import sys
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration import yaml_io
from modules.benchmarks.empty import descriptor, runtime, trace
from modules.benchmarks.empty_kata import runtime as kata_runtime, trace as kata_trace
from modules.benchmarks.empty_kata import descriptor as kata_descriptor
from modules.benchmarks.execution import BenchmarkFailure
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit import test_kubecontrol_inputs, test_kubecontrol_runtime

TOKEN = 'a'*32
UID = 'a0000000-0000-0000-0000-000000000001'
POD = 'a0000000-0000-0000-0000-000000000002'
CID = 'b'*64
SID = 'c'*64
PIN = descriptor.IMAGE_PIN
REF = '127.0.0.1:15300/columbo-r03-empty@'+PIN['source_ref'].partition('@')[2]
ROOT = Path(__file__).resolve().parents[2]
CASE = ROOT/'configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml'
CTR_WARNINGS = b''.join(
    b'time="2026-11-17T07:23:15+01:00" level=warning msg='+json.dumps(
        'DEPRECATION: The `'+key+'` property of '
        '`[plugins."io.containerd.grpc.v1.cri".registry]` is deprecated since containerd '
        'v1.5 and will be removed in containerd v2.1. Use `config_path` instead.'
    ).encode()+b'\n' for key in ('configs', 'mirrors'))


def prepared(root):
    options = test_kubecontrol_inputs.KubecontrolInputTests().options()
    options.update(kube_deployment='call', cache_worker=True)
    docs = {
        'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
                        'provider': {'name': 'qemu', 'config': {
                            'base_path': str(root/'runtime'), 'cpu_pin': True}}},
        'software': {'kind': 'ContinuumSoftware', 'schema_version': 1,
                     'software': {'modules': [{'id': 'columbo', 'type': 'kubecontrol',
                         'assign_to': {'match': {'tier': 'cloud'}}, 'config': options}]}},
        'experiment': {'kind': 'ContinuumExperiment', 'schema_version': 1,
                       'use': {'environment': './environment.yaml', 'software': './software.yaml'},
                       'run': {'targets': ['infrastructure', 'software', 'benchmark']},
                       'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                           'resources': {'vms': {'count': 2, 'spec': {
                               'cores': 8, 'memory_gb': 32, 'cpu_quota': 1.0}}}}]},
                       'benchmark': {'id': 'trace', 'type': 'empty',
                                     'assign_to': {'match': {'tier': 'cloud'}},
                                     'config': {**descriptor.OPTIONS,
                                                'image_pins': {'worker': PIN}}}},
    }
    for name, doc in docs.items():
        (root/(name+'.yaml')).write_text(yaml.safe_dump(doc))
    return prepare_lock(resolve_experiment(root/'experiment.yaml'))


def operator_profiles(root):
    """Synthetic private inputs exercise the shipped case without binary assets or hosts."""
    home = root/'operator-home'
    paths = {}
    environment = yaml.safe_load((ROOT/'configs/profiles/environment/local-qemu-cpupin.yaml')
                                 .read_text())
    environment['provider']['config'].update(base_path=str(root/'runtime'), guest_release='22.04',
                                              delete_on_exit=True)
    software = yaml.safe_load((ROOT/'configs/profiles/software/kubecontrol.yaml').read_text())
    options = test_kubecontrol_inputs.KubecontrolInputTests().options()
    software['software']['modules'][0]['config'].update(options)
    for name, document in (('environment', environment), ('software', software)):
        path = home/'.continuum/configs/profiles'/name/'columbo-r03-local.yaml'
        path.parent.mkdir(parents=True)
        path.write_text(yaml.safe_dump(document), encoding='utf-8')
        paths[name] = path
    return home, paths


def run_fixture(root):
    directory = root/TOKEN
    (directory/'benchmark').mkdir(parents=True)
    controller = SimpleNamespace(vm_id=1, name='controller_user', ip='192.0.2.1')
    worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
    image = SimpleNamespace(immutable_ref=REF,
                            identity=SimpleNamespace(config_digest=PIN['config_digest']))
    return runtime._Run(directory, SimpleNamespace(), SimpleNamespace(), controller, worker,
                        {'worker': (SimpleNamespace(), image)}, {}, SimpleNamespace())


def pod_fixture():
    return {'metadata': {'name': 'empty-pod', 'uid': POD, 'labels': {'owned': 'yes'},
                         'ownerReferences': [{'kind': 'Job', 'uid': UID, 'controller': True}]},
            'spec': {'nodeName': 'worker', 'containers': [{'name': 'empty', 'image': REF}]},
            'status': {'containerStatuses': [{'name': 'empty', 'restartCount': 0,
                                              'containerID': 'containerd://'+CID}]}}


class EmptyRuntimeTests(unittest.TestCase):  # pylint: disable=too-many-public-methods
    def test_kata_ctr_saved_registry_warnings_are_complete_and_command_bound(self):
        self.assertEqual(len(CTR_WARNINGS), 492)
        self.assertEqual(hashlib.sha256(CTR_WARNINGS).hexdigest(),
                         '68ef81d0d740678bb224a1c69b0d16662c4584674773b6f381b068cf20dba40d')
        prefix = ('sudo', '-n', 'ctr', '--address', kata_runtime.CONTAINERD, '-n', 'k8s.io')
        commands = (prefix+('containers', 'info', SID),
                    prefix+('snapshots', '--snapshotter', 'overlayfs', 'info', CID),
                    prefix+('tasks', 'list'))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'benchmark').mkdir()
            worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
            controller = SimpleNamespace(vm_id=1, name='controller', ip='192.0.2.1')
            run = kata_runtime._Run(root, SimpleNamespace(ssh_key=root/'key',
                known_hosts=root/'known_hosts'), controller, worker, REF,
                PIN['config_digest'], {}, REF, 'software.module:kata')
            capture = kata_runtime.execution.capture
            def child(_argv, payload, timeout, error=CTR_WARNINGS, status=0):
                return capture([sys.executable, '-I', '-B', '-c',
                    'import os;os.write(1,b"{\\"ID\\":\\"current\\"}");os.write(2,'
                    +repr(error)+');raise SystemExit('+str(status)+')'], payload, timeout)
            for command in commands:
                with patch.object(kata_runtime.execution, 'capture', side_effect=child):
                    self.assertEqual(json.loads(run.command(worker, command)), {'ID': 'current'})
                self.assertEqual((root/f'benchmark/command-{run.serial:04d}.stderr').read_bytes(),
                                 CTR_WARNINGS)
                rows = (root/'benchmark/commands.jsonl').read_bytes().splitlines()
                receipt = json.loads(rows[-1])
                self.assertEqual(receipt['returncode'], 0)
                self.assertEqual(receipt['argv'], list(command))
            lines = CTR_WARNINGS.splitlines(keepends=True)
            for accepted in (lines[1]+lines[0], CTR_WARNINGS.replace(
                    b'2026-11-17T07:23:15+01:00', b'2026-11-17T06:23:15.123456789Z')):
                with patch.object(kata_runtime.execution, 'capture',
                                  return_value=(0, b'{}', accepted)):
                    self.assertEqual(run.command(worker, commands[0]), b'{}')
            for error in (CTR_WARNINGS+b'Error: failed\n', CTR_WARNINGS[:-1],
                          lines[0]+lines[0], lines[0],
                          CTR_WARNINGS.replace(b'level=warning', b'level=error', 1),
                          CTR_WARNINGS.replace(b'configs', b'unknown', 1),
                          CTR_WARNINGS.replace(b'2026-11-17T07:23:15+01:00', b'invalid', 1),
                          CTR_WARNINGS.replace(b'2026-11-17', b'2026-02-31', 1),
                          CTR_WARNINGS.replace(b'+01:00', b'+01:99', 1),
                          CTR_WARNINGS.replace(b'+01:00', b'+24:00', 1),
                          CTR_WARNINGS+b'\xff\n'):
                with patch.object(kata_runtime.execution, 'capture',
                                  return_value=(0, b'{}', error)), self.assertRaises(ValueError):
                    run.command(worker, commands[0])
                self.assertEqual((root/f'benchmark/command-{run.serial:04d}.stderr').read_bytes(),
                                 error)
            refused = (('ctr', 'containers', 'info', SID),
                       prefix+('containers', 'delete', SID), prefix+('containers', 'info', 'bad'),
                       prefix+('tasks', 'list', '--quiet'),
                       prefix+('snapshots', '--snapshotter', 'devmapper', 'info', CID),
                       prefix[:4]+('/foreign.sock',)+prefix[5:]+('containers', 'info', SID),
                       prefix[:6]+('foreign', 'containers', 'info', SID))
            for command in refused:
                with patch.object(kata_runtime.execution, 'capture',
                                  return_value=(0, b'{}', CTR_WARNINGS)), \
                        self.assertRaises(ValueError):
                    run.command(worker, command)
            with patch.object(kata_runtime.execution, 'capture',
                              return_value=(0, b'{}', CTR_WARNINGS)), self.assertRaises(ValueError):
                run.command(controller, commands[0])
            with patch.object(kata_runtime, '_ctr_registry_warnings',
                              side_effect=AssertionError('nonzero must remain primary')), \
                    patch.object(kata_runtime.execution, 'capture',
                                 return_value=(7, b'{}', CTR_WARNINGS)), \
                    self.assertRaisesRegex(ValueError, 'native command failed'):
                run.command(worker, commands[0])
            self.assertEqual((root/f'benchmark/command-{run.serial:04d}.stderr').read_bytes(),
                             CTR_WARNINGS)

    def test_apply_stderr_real_capture_reaches_only_exact_job_consumers_after_receipts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            r03 = run_fixture(root)
            transport = SimpleNamespace(known_hosts=root/'known_hosts', ssh_key=root/'key')
            r03.deployment = transport
            kata_root = root/'kata'
            (kata_root/'benchmark').mkdir(parents=True)
            kata = kata_runtime._Run(kata_root, transport, r03.controller, r03.worker,
                REF, PIN['config_digest'], {}, REF, 'software.module:kata')
            kata.current = {'name': test_kubecontrol_runtime.APPLY_JOB}
            apply_argv = ('/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                          'apply', '-f', '-', '-o', 'json')
            for run, arguments, expected in (
                    (r03, ('python3', '-c', runtime._APPLY), r03.name),
                    (kata, apply_argv, test_kubecontrol_runtime.APPLY_JOB)):
                raw = test_kubecontrol_runtime.KUBECTL_APPLY_TRACE.replace(
                    test_kubecontrol_runtime.APPLY_JOB.encode(), expected.encode())
                capture = runtime.execution.capture
                def child(_argv, payload, timeout, error=raw, status=0, native_capture=capture):
                    return native_capture([sys.executable, '-I', '-B', '-c',
                        'import os;os.write(1,b"{}");os.write(2,'+repr(error)+');'
                        'raise SystemExit('+str(status)+')'], payload, timeout)
                with patch.object(runtime.execution, 'capture', side_effect=child):
                    self.assertEqual(run.command(run.controller, arguments), b'{}')
                if run is r03:
                    retained = run.root/f'command.{run.command_index:04d}.stderr'
                else:
                    retained = kata_root/f'benchmark/command-{run.serial:04d}.stderr'
                self.assertEqual(retained.read_bytes(), raw)
                for status, args, error in (
                        (7, arguments, raw), (0, arguments, raw+b'Error: mixed\n'),
                        (0, arguments, raw.replace(expected.encode(), b'foreign')),
                        (0, arguments, test_kubecontrol_runtime.KUBECTL_TRACE),
                        (0, ('/usr/bin/kubectl', 'get', 'pods'), raw)):
                    with patch.object(runtime.execution, 'capture',
                                      side_effect=lambda a, p, t, e=error, s=status, c=child:
                                      c(a, p, t, error=e, status=s)), \
                            self.assertRaises(ValueError):
                        run.command(run.controller, args)
                with patch.object(runtime.kubecontrol, 'accept_kubectl_apply_stderr',
                                  side_effect=AssertionError('nonzero must stay primary')), \
                        patch.object(kata_runtime, 'accept_kubectl_apply_stderr',
                                     side_effect=AssertionError('nonzero must stay primary')), \
                        patch.object(runtime.execution, 'capture', return_value=(7, b'{}', raw)), \
                        self.assertRaises(ValueError):
                    run.command(run.controller, arguments)

    def test_r03_attempted_unbound_cleanup_never_queries_or_adopts_a_uid(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.attempted = True
            with patch.object(run, 'get_job', side_effect=AssertionError('must not query')), \
                    patch.object(run, 'kube', side_effect=AssertionError('must not delete')), \
                    self.assertRaisesRegex(ValueError, 'unconfirmed apply'):
                run.cleanup()
            self.assertIsNone(run.job_uid)

    def test_r03_lost_apply_reply_preserves_primary_and_marks_cleanup_uncertain(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scope = prepared(root)
            run = run_fixture(root)
            run.root.rmdir()  # The normal lifecycle creates this directory itself.
            primary = RuntimeError('lost apply reply')
            images = {'worker': (scope.plan.phases[-1].images[0], SimpleNamespace())}
            with patch.object(runtime.shared, '_bound_images', return_value=(
                    {1: run.controller, 2: run.worker}, images)), \
                    patch.object(runtime, 'software_images', return_value={}), \
                    patch.object(runtime, 'verify_node_artifact', return_value=SimpleNamespace(
                        source={'patch_sha256': trace.PATCH_SHA256})), \
                    patch.object(runtime, '_Run', return_value=run), \
                    patch.object(run, 'prepare'), patch.object(run, 'collect', return_value=[]), \
                    patch.object(run, 'annotate', return_value={'events': [], 'timings': []}), \
                    patch.object(run, 'get_job', side_effect=[None]) as get_job, \
                    patch.object(run, 'pods', return_value=[]), \
                    patch.object(run, 'command', side_effect=primary), \
                    self.assertRaises(BenchmarkFailure) as caught:
                runtime.run_benchmark(scope.experiment, scope.plan, SimpleNamespace(), None,
                                      (), SimpleNamespace(), run.directory)
            self.assertIs(caught.exception.__cause__, primary)
            self.assertEqual(caught.exception.evidence.detail, 'lost apply reply')
            self.assertEqual(caught.exception.evidence.cleanup, 'failed')
            self.assertIn('unconfirmed apply', caught.exception.evidence.cleanup_detail)
            get_job.assert_called_once_with()
            self.assertIsNone(run.job_uid)

    def test_kata_apply_uid_is_bound_before_reread_and_unconfirmed_cleanup_never_adopts(self):
        for mode in ('replacement', 'lost', 'invalid'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)/TOKEN
                (root/'benchmark').mkdir(parents=True)
                worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
                run = kata_runtime._Run(root, SimpleNamespace(), worker, worker, REF,
                    PIN['config_digest'], {}, REF, 'software.module:kata')
                calls, applied = [], [False]
                primary = RuntimeError('apply response lost')
                def kube(*args, native=(calls, applied, mode, primary, run), **_kwargs):
                    api_calls, created, native_mode, apply_error, current_run = native
                    api_calls.append(args)
                    if args[:2] == ('get', 'pods'):
                        return b'{"items":[]}'
                    if args[0] == 'apply':
                        created[0] = True
                        if native_mode == 'lost':
                            raise apply_error
                        record = deepcopy(current_run.current['request'])
                        record['metadata']['uid'] = 'invalid' if native_mode == 'invalid' else UID
                        return json.dumps(record).encode()
                    if args[:2] == ('get', 'job'):
                        if not created[0]:
                            return b''
                        record = deepcopy(current_run.current['request'])
                        record['metadata']['uid'] = POD
                        return json.dumps(record).encode()
                    raise AssertionError('No deletion may reach the API: '+repr(args))
                with patch.object(run, 'kube', side_effect=kube):
                    if mode == 'lost':
                        with self.assertRaises(RuntimeError) as caught:
                            run.execute(warmup=False)
                        self.assertIs(caught.exception, primary)
                    else:
                        with self.assertRaisesRegex(ValueError, 'Foreign Job UID'):
                            run.execute(warmup=False)
                    before = len(calls)
                    with self.assertRaisesRegex(ValueError,
                            'Foreign Job UID' if mode == 'replacement' else 'Unconfirmed apply'):
                        run.cleanup()
                    self.assertEqual(run.current.get('uid'), UID if mode == 'replacement' else None)
                    self.assertFalse(any(args[0] == 'delete' for args in calls))
                    if mode != 'replacement':
                        self.assertEqual(len(calls), before)

    def test_kata_cleanup_waits_for_exact_sandbox_absence_past_thirty_seconds(self):
        worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
        def exercise(disappears_at):
            with self.subTest(disappears_at=disappears_at):
                clock = [0.0]
                run = kata_runtime._Run(Path('/unused'), SimpleNamespace(), worker, worker, REF,
                    PIN['config_digest'], {}, REF, 'software.module:kata',
                    current={'attempted': True, 'uid': UID, 'cri': {'sandbox_id': SID}})

                def pods(*_args):
                    rows = [{'id': 'f' * 64, 'state': 'SANDBOX_READY'}]
                    if clock[0] < disappears_at:
                        rows.append({'id': SID, 'state': 'SANDBOX_NOTREADY'})
                    return json.dumps({'items': rows}).encode()

                def monotonic():
                    return clock[0]

                def sleep(seconds):
                    clock[0] += seconds

                with patch.object(run, 'get_job', return_value=None), \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'command', side_effect=pods), \
                        patch.object(kata_runtime.time, 'monotonic', side_effect=monotonic), \
                        patch.object(kata_runtime.time, 'sleep', side_effect=sleep):
                    if disappears_at == 35:
                        run.cleanup()
                        self.assertIsNone(run.current)
                    else:
                        with self.assertRaisesRegex(TimeoutError, 'cleanup is unverified'):
                            run.cleanup()
                        self.assertIsNotNone(run.current)
                self.assertEqual(clock[0], min(disappears_at, 90))

        exercise(35)
        exercise(95)

    def test_kata_native_pod_admission_accepts_only_default_service_account_projection(self):
        worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
        request = kata_runtime.job('measured', {'run': 'x'}, 'worker', REF)
        token = {'name': 'kube-api-access-abc12', 'projected': {'defaultMode': 420, 'sources': [
            {'serviceAccountToken': {'expirationSeconds': 3607, 'path': 'token'}},
            {'configMap': {'name': 'kube-root-ca.crt',
                           'items': [{'key': 'ca.crt', 'path': 'ca.crt'}]}},
            {'downwardAPI': {'items': [{'path': 'namespace', 'fieldRef': {
                'apiVersion': 'v1', 'fieldPath': 'metadata.namespace'}}]}}]}}
        mount = {'name': token['name'], 'readOnly': True,
                 'mountPath': '/var/run/secrets/kubernetes.io/serviceaccount'}
        run = kata_runtime._Run(Path('/unused'), SimpleNamespace(), worker, worker, REF,
            PIN['config_digest'], {}, REF, 'software.module:kata',
            current={'uid': UID, 'labels': {'run': 'x'}, 'request': request})
        for mode in ('absent', 'normal', 'unknown-volume', 'unknown-mount', 'source', 'writable'):
            pod = {'metadata': {'name': 'empty-pod', 'uid': POD, 'labels': {'run': 'x'},
                'ownerReferences': [{'kind': 'Job', 'uid': UID, 'controller': True}]},
                'spec': deepcopy(request['spec']['template']['spec'])}
            if mode != 'absent':
                pod['spec'].update(serviceAccountName='default', volumes=[deepcopy(token)])
                pod['spec']['containers'][0]['volumeMounts'] = [deepcopy(mount)]
            if mode == 'unknown-volume':
                pod['spec']['volumes'].append({'name': 'unknown', 'emptyDir': {}})
            elif mode == 'unknown-mount':
                pod['spec']['containers'][0]['volumeMounts'][0]['mountPath'] = '/unrelated'
            elif mode == 'source':
                pod['spec']['volumes'][0]['projected']['sources'][1]['configMap']['name'] = 'other'
            elif mode == 'writable':
                pod['spec']['containers'][0]['volumeMounts'][0]['readOnly'] = False
            with self.subTest(mode=mode), patch.object(run, 'kube',
                    return_value=json.dumps({'items': [pod]}).encode()):
                if mode in ('absent', 'normal'):
                    self.assertEqual(run.pods(), [pod])
                else:
                    with self.assertRaisesRegex(ValueError, 'Pod protocol'):
                        run.pods()
        self.assertNotIn('automountServiceAccountToken', request['spec']['template']['spec'])

    def test_kata_lifecycle_order_and_real_portable_completion(self):
        """Synthetic workload receipts exercise real orchestration and bundle schema together."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/TOKEN
            root.mkdir(mode=0o700)
            worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
            pin = kata_descriptor.IMAGE_PIN
            reference = '127.0.0.1:15300/kata-empty-one@'+pin['source_ref'].partition('@')[2]
            image = SimpleNamespace(immutable_ref=reference, identity=SimpleNamespace(
                config_digest=pin['config_digest'],
                manifest_digest=pin['source_ref'].partition('@')[2]))
            declaration = SimpleNamespace(source_ref=pin['source_ref'])
            events = []
            run = SimpleNamespace(artifacts={}, worker=worker, controller=worker,
                                  reference=reference, config_digest=pin['config_digest'],
                                  proof=None)
            def save(name, raw):
                (root/'benchmark'/name).write_bytes(raw)
                run.artifacts[name] = 'benchmark/'+name
            run.save = save
            run.nodes = lambda: events.append('nodes')
            run.collector = lambda: events.append('collector')
            def command(_guest, arguments, **_kwargs):
                events.append(arguments[3])
                if 'commands.jsonl' not in run.artifacts:
                    save('commands.jsonl', b'{}\n')
                return json.dumps({'status': {'id': pin['config_digest'],
                                   'repoDigests': [reference]}}).encode()
            run.command = command
            def execute(*, warmup):
                phase = 'warmup' if warmup else 'measured'
                events.append(phase)
                save(phase+'.completed.json', b'{}\n')
                if not warmup:
                    run.proof = {'synthetic': True}
                    save('runtime-proof.json', b'{}\n')
            run.execute = execute
            run.cleanup = lambda: events.append('cleanup')
            def traces():
                events.append('trace-after-cleanup')
                save('trace-proof.json', b'{}\n')
            run.traces = traces
            plan = SimpleNamespace(phases=[SimpleNamespace(phase='software', images=())])
            forwards = SimpleNamespace(registry=SimpleNamespace(guest_authority='127.0.0.1:15300'))
            with (patch.object(kata_runtime, 'planned_scope', return_value=(
                    'owner', 1, 2, SimpleNamespace(id='kata', config={'kata_artifact': {}}),
                    {'worker': declaration})),
                  patch.object(kata_runtime.shared, '_bound_images', return_value=(
                      {1: worker, 2: worker}, {'worker': (declaration, image)})),
                  patch.object(kata_runtime, 'verify_archive'),
                  patch.object(kata_runtime, 'archive_hashes', return_value={}),
                  patch.object(kata_runtime, 'verified_image_ref', return_value=REF),
                  patch.object(kata_runtime, '_Run', return_value=run),
                  patch.object(kata_runtime.time, 'sleep',
                               side_effect=lambda seconds: events.append(('settle', seconds)))):
                evidence = kata_runtime.run_benchmark(None, plan, None, None, (), forwards, root)
            self.assertEqual(events, ['nodes', 'collector', 'pull', 'inspecti', 'warmup',
                'cleanup', ('settle', 10), 'measured', 'nodes', 'cleanup', 'trace-after-cleanup'])
            lock = b'{"synthetic":true}\n'
            (root/'experiment_lock.json').write_bytes(lock)
            completion = SimpleNamespace(primary_failure=None, benchmark=evidence,
                directory=root, phase_completed='benchmark', cleanup='verified',
                teardown_failure=None, delete_requested=True, run_id=TOKEN,
                lock_sha256=hashlib.sha256(lock).hexdigest())
            path = kata_runtime.finalize_result(completion)
            result = json.loads(path.read_bytes())
            self.assertTrue(result['acceptance']['passed'])
            self.assertEqual(result['counts']['applications.completed'], 1)
            self.assertFalse(any('seconds' in key for key in result['metrics']))

    def test_kata_actual_bind_joins_cri_runtime_snapshot_and_live_process_records(self):
        worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
        native = {'boot_id': UID, 'kvm_fds': ['/dev/kvm'],
            'shim_configuration': kata_runtime.CONFIG,
            'vmm': {'pid': 200, 'ppid': 100, 'start_ticks': 50,
                    'executable': kata_runtime.QEMU, 'executable_sha256': 'a'*64},
            'shim': {'pid': 100, 'start_ticks': 40, 'executable': kata_runtime.SHIM,
                'executable_sha256': 'b'*64, 'argv': [kata_runtime.SHIM,
                    '-namespace', 'k8s.io', '-id', SID,
                    '-address', '/run/containerd/containerd.sock']}}
        for fault in (None, 'attempt', 'snapshot', 'runtime', 'parent'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                (directory/'benchmark').mkdir()
                run = kata_runtime._Run(directory, SimpleNamespace(), object(), worker, REF,
                    PIN['config_digest'], {kata_runtime.QEMU: 'a'*64,
                        kata_runtime.SHIM: 'b'*64}, REF, 'software.module:kata',
                    current={'uid': UID}, boot=UID)
                def command(_guest, args, native_fault=fault, **_kwargs):
                    if args[2:4] == ('crictl', 'inspect'):
                        value = {'info': {'sandboxID': SID}, 'status': {'id': CID,
                            'metadata': {'name': 'empty',
                                         'attempt': 1 if native_fault == 'attempt' else 0},
                            'logPath': '/var/log/pods/default_empty-pod_'+POD+'/empty/0.log',
                            'labels': {'io.kubernetes.pod.uid': POD}, 'imageRef': REF}}
                    elif args[2:4] == ('crictl', 'inspectp'):
                        value = {'status': {'id': SID, 'metadata': {'uid': POD,
                            'name': 'empty-pod', 'namespace': 'default', 'attempt': 0}}}
                    elif 'containers' in args:
                        value = {'ID': args[-1], 'Image': REF, 'Runtime': {
                            'Name': 'runc' if native_fault == 'runtime'
                            else 'io.containerd.kata-qemu.v2'},
                            'Snapshotter': 'overlayfs', 'SnapshotKey': args[-1]}
                    elif 'snapshots' in args:
                        value = {'Name': 'foreign' if native_fault == 'snapshot' else args[-1]}
                    elif 'tasks' in args:
                        return f'TASK PID STATUS\n{SID} 200 RUNNING\n{CID} 200 RUNNING\n'.encode()
                    else:
                        self.assertEqual(args, ('sudo', '-n', 'cat', kata_runtime.CONFIG))
                        return ('[hypervisor.qemu]\npath="'+kata_runtime.QEMU+
                                '"\n[runtime]\nenable_tracing=true\n').encode()
                    return json.dumps(value).encode()
                process = deepcopy(native)
                if fault == 'parent':
                    process['vmm']['ppid'] = 777
                with patch.object(run, 'command', side_effect=command), \
                        patch.object(run, 'native', return_value=process):
                    if fault:
                        with self.assertRaises(ValueError):
                            run.bind(pod_fixture(), CID, True)
                        self.assertFalse((directory/'benchmark/runtime-proof.json').exists())
                    else:
                        run.bind(pod_fixture(), CID, True)
                        proof = json.loads((directory/'benchmark/runtime-proof.json').read_bytes())
                        self.assertEqual(proof['current']['sandbox_id'], SID)
                        self.assertEqual(proof['containerd'][CID]['snapshot']['Name'], CID)
                        self.assertEqual(proof['processes']['vmm']['pid'], 200)

    def test_kata_command_retains_real_child_streams_before_status_refusal(self):
        compile(kata_trace.NATIVE, '<fixed Kata guest observation>', 'exec')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'benchmark').mkdir()
            worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
            run = kata_runtime._Run(root, SimpleNamespace(ssh_key=root/'key',
                known_hosts=root/'known_hosts'), worker, worker, REF, PIN['config_digest'],
                {}, REF, 'software.module:kata')
            capture = kata_runtime.execution.capture
            def actual_child(_argv, payload, timeout):
                return capture([sys.executable, '-I', '-B', '-c',
                    'import os;os.write(1,b"raw native JSON");os.write(2,b"failure");'
                    'raise SystemExit(7)'], payload, timeout)
            with patch.object(kata_runtime.execution, 'capture', side_effect=actual_child), \
                    self.assertRaisesRegex(ValueError, 'native command failed'):
                run.command(worker, ('sudo', '-n', 'crictl', 'info'))
            self.assertEqual((root/'benchmark/command-0001.stdout').read_bytes(),
                             b'raw native JSON')
            self.assertEqual((root/'benchmark/command-0001.stderr').read_bytes(), b'failure')
            self.assertEqual(json.loads((root/'benchmark/commands.jsonl').read_bytes())[
                'returncode'], 7)

    def test_kata_protocol_keeps_warmup_and_measured_job_resources_separate(self):
        warm = kata_runtime.job('warm', {'run': 'x'}, 'worker', REF, warmup=True)
        measured = kata_runtime.job('measured', {'run': 'x'}, 'worker', REF)
        for request, cpu, duration in ((warm, '4', '10'), (measured, '50m', '180')):
            self.assertEqual(request['spec']['completions'], 1)
            self.assertEqual(request['spec']['parallelism'], 1)
            self.assertEqual(request['spec']['backoffLimit'], 0)
            spec = request['spec']['template']['spec']
            self.assertNotIn('nodeName', spec)
            self.assertEqual(spec['runtimeClassName'], 'kata-qemu')
            self.assertEqual(spec['restartPolicy'], 'Never')
            container, = spec['containers']
            self.assertEqual(container['resources'], {'requests': {'cpu': cpu, 'memory': '500Mi'}})
            self.assertEqual(container['imagePullPolicy'], 'Never')
            self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': duration}])

    def test_kata_native_task_and_process_chain_rejects_foreign_or_reused_identity(self):
        tasks = f'TASK PID STATUS\n{CID} 200 RUNNING\n{SID} 200 RUNNING\n'.encode()
        self.assertEqual(kata_trace.task_pid(tasks, CID, SID), 200)
        for bad in (tasks.replace(b'200 RUNNING', b'201 RUNNING', 1),
                    tasks.replace(b'RUNNING', b'STOPPED', 1), tasks+tasks.splitlines()[1]+b'\n'):
            with self.assertRaises(ValueError):
                kata_trace.task_pid(bad, CID, SID)
        hashes = {kata_runtime.QEMU: 'a'*64, kata_runtime.SHIM: 'b'*64}
        native = {'boot_id': UID, 'kvm_fds': ['/dev/kvm', 'anon_inode:kvm-vm'],
                  'shim_configuration': kata_runtime.CONFIG,
                  'vmm': {'pid': 200, 'ppid': 100, 'start_ticks': 50,
                          'executable': kata_runtime.QEMU, 'executable_sha256': 'a'*64},
                  'shim': {'pid': 100, 'start_ticks': 40, 'executable': kata_runtime.SHIM,
                           'executable_sha256': 'b'*64, 'argv': [kata_runtime.SHIM,
                               '-namespace', 'k8s.io', '-id', SID,
                               '-address', '/run/containerd/containerd.sock']}}
        self.assertEqual(kata_runtime.process_identity(native, 200, SID, UID, hashes), native)
        for fault in ('boot', 'parent', 'executable', 'hash', 'sid', 'configuration', 'kvm'):
            bad = deepcopy(native)
            if fault == 'boot':
                bad['boot_id'] = POD
            elif fault == 'parent':
                bad['vmm']['ppid'] = 101
            elif fault == 'executable':
                bad['shim']['executable'] += ' (deleted)'
            elif fault == 'hash':
                bad['vmm']['executable_sha256'] = '0'*64
            elif fault == 'sid':
                bad['shim']['argv'][4] = CID
            elif fault == 'configuration':
                bad['shim_configuration'] = '/unrelated.toml'
            else:
                bad['kvm_fds'] = []
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                kata_runtime.process_identity(bad, 200, SID, UID, hashes)

    def test_kata_trace_uses_current_tags_and_typed_refs_without_time_order(self):
        tid, root, child = 'a'*32, '1'*16, '2'*16
        tags = {'container_id': CID, 'sandbox_id': SID, 'source': 'runtime',
                'package': 'katautils', 'subsystem': 'sandbox'}
        anchor = {'traceID': tid, 'spanID': child, 'operationName': 'CreateContainer',
                  'processID': 'trace-local-hash',
                  'tags': [{'key': k, 'type': 'string', 'value': v} for k, v in tags.items()],
                  'references': [{'refType': 'CHILD_OF', 'traceID': tid, 'spanID': root}]}
        document = {'data': [{'traceID': tid, 'spans': [anchor, {'traceID': tid, 'spanID': root,
            'operationName': 'rootSpan', 'tags': [], 'references': []}],
            'processes': {'trace-local-hash': {'serviceName': 'kata'}}}]}
        selected = kata_trace.anchor(document, CID, SID)
        self.assertEqual((selected['trace_id'], selected['span_id']), (tid, child))
        for fault in ('missing', 'duplicate', 'sid', 'tag_type', 'reference'):
            bad = deepcopy(document)
            span = bad['data'][0]['spans'][0]
            if fault == 'missing':
                bad['data'] = []
            elif fault == 'duplicate':
                bad['data'].append(deepcopy(bad['data'][0]))
            elif fault == 'sid':
                span['tags'][1]['value'] = CID
            elif fault == 'tag_type':
                span['tags'][0]['type'] = 'int64'
            else:
                span['references'][0]['spanID'] = '3'*16
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                kata_trace.anchor(bad, CID, SID)

    def test_kata_failure_preserves_primary_and_attempts_uid_cleanup(self):
        failure = RuntimeError('native current VMM evidence missing')
        run = SimpleNamespace(artifacts={}, controller=object(), worker=object(), proof=None)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/TOKEN
            root.mkdir()
            image = SimpleNamespace(immutable_ref=REF,
                identity=SimpleNamespace(config_digest=PIN['config_digest']))
            with (patch.object(kata_runtime, 'planned_scope', return_value=(
                    'owner', 1, 2, SimpleNamespace(id='kata', config={'kata_artifact': {}}), {})),
                  patch.object(kata_runtime.shared, '_bound_images', return_value=(
                      {1: object(), 2: object()}, {'worker': (None, image)})),
                  patch.object(kata_runtime, 'verify_archive'),
                  patch.object(kata_runtime, 'archive_hashes', return_value={}),
                  patch.object(kata_runtime, 'verified_image_ref', return_value=REF),
                  patch.object(kata_runtime, '_Run', return_value=run)):
                run.save = lambda *_args: None
                run.nodes = lambda: (_ for _ in ()).throw(failure)
                from unittest.mock import Mock  # pylint: disable=import-outside-toplevel
                run.cleanup = Mock(side_effect=RuntimeError('cleanup uncertainty'))
                with self.assertRaises(BenchmarkFailure) as caught:
                    kata_runtime.run_benchmark(None, SimpleNamespace(phases=[
                        SimpleNamespace(phase='software', images=())]), None, None, (),
                        SimpleNamespace(registry=SimpleNamespace(
                            guest_authority='127.0.0.1:15300')),
                        root)
                self.assertIs(caught.exception.__cause__, failure)
                self.assertEqual(caught.exception.evidence.detail, str(failure))
                self.assertEqual(caught.exception.evidence.cleanup, 'failed')
                run.cleanup.assert_called_once()

    def test_kata_one_pod_uses_real_resolver_lock_and_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            env = yaml.safe_load((root/'environment.yaml').read_text())
            env['provider']['config'].update(guest_release='22.04', delete_on_exit=True)
            soft = yaml.safe_load((root/'software.yaml').read_text())
            selected = soft['software']['modules'][0]
            selected['type'] = 'kube_kata'
            selected['config'].update(runtime='kata-qemu', runtime_filesystem='overlayfs',
                kata_artifact={'archive': '/operator/kata.tar.xz',
                    'sha256': '266c906222c85b67867dea3c9bdb58c6da0b656be3a29f9e0bed227c939f3f26'})
            selected['config']['image_pins']['jaeger'] = {
                'source_ref': 'jaegertracing/all-in-one@sha256:'
                    '232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf',
                'config_digest': 'sha256:'
                    'fff73fa2c692ad543c12e1a356e6f6783d60858430e08841eb3cccb04d8bf1f6'}
            experiment = yaml.safe_load((root/'experiment.yaml').read_text())
            vm_spec = experiment['infrastructure']['clusters'][0]['resources']['vms']['spec']
            vm_spec['memory_gb'] = 64
            experiment['benchmark'].update(type='empty_kata', config={
                'sleep_time': 180, 'applications_per_worker': 1,
                'application_worker_cpu': .05, 'application_worker_memory': .5,
                'worker_ready_timeout_seconds': 2400, 'image_pins': {'worker': {
                    'source_ref': 'docker.io/ansk/empty@sha256:'
                        '6181dfc23f99fb9e93371dc9d0c0b7435fad443841fac0e41015384a0ded2bcd',
                    'config_digest': 'sha256:'
                        'd9869655e7432b103950a9338d47741e998815a6f1b500a7eaca71ae9a559c69'}}})
            for name, value in (('environment', env), ('software', soft),
                                ('experiment', experiment)):
                (root/(name+'.yaml')).write_text(yaml.safe_dump(value))
            lock = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                             'empty_kata')
            experiment['benchmark']['config']['applications_per_worker'] = 100
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            with self.assertRaisesRegex(ValueError, 'one-pod'):
                resolve_experiment(root/'experiment.yaml')

    def test_shipped_case_resolves_actual_private_profiles_lock_and_trusted_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            home, profiles = operator_profiles(Path(temporary))
            with patch.object(yaml_io.Path, 'home', return_value=home):
                scope = prepare_lock(resolve_experiment(CASE))
            admitted = load_benchmark_runtime(scope, repo_root=ROOT)
            self.assertEqual(admitted.procedure_id, 'empty')
            self.assertEqual({source.path for source in scope.experiment.sources},
                             {CASE, *profiles.values()})
            self.assertEqual(scope.experiment.run.targets,
                             ('infrastructure', 'software', 'benchmark'))
            self.assertEqual([(vm.spec.cores, vm.spec.memory_gb)
                              for vm in scope.experiment.infrastructure.resources], [(8, 32)]*2)
            self.assertEqual(dict(scope.experiment.benchmark.config['image_pins']['worker']), PIN)
            self.assertEqual(scope.experiment.provider.config['guest_release'], '22.04')
            self.assertTrue(scope.experiment.provider.config['delete_on_exit'])
            images = scope.plan.phases[-2].images
            self.assertEqual(len(images), 9)
            self.assertEqual({d.role for d in images if d.source_ref.startswith('oci-archive:')},
                             {'kube-apiserver', 'kube-controller-manager',
                              'kube-scheduler', 'kube-proxy'})
            lock = json.loads(scope.serialized)
            self.assertIn(str(profiles['software']), json.dumps(lock))
        catalog = json.loads((ROOT/'projects/columbo/cases.json').read_bytes())
        pin = catalog['configuration_pins']['structured_configuration']
        self.assertEqual(pin, {'bytes': CASE.stat().st_size,
                               'sha256': hashlib.sha256(CASE.read_bytes()).hexdigest()})
        self.assertEqual(catalog['configuration_pins']['legacy_configuration'], {
            'bytes': 445,
            'sha256': '1a734f22934af2f9682acfb67846b7f3c9546dc12b795fb8dad81c79727fbf1c'})
        self.assertEqual(catalog['configuration_pins']['historical_structured_configuration'][
            'sha256'], '45a26297e9efe621aa63c9d949a24993b7ba5a727fdae7a8b873c9573a6939e6')
        self.assertFalse(catalog['runtime_ready'])

    def test_shipped_case_refuses_missing_private_profiles_or_mandatory_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, profiles = operator_profiles(root)
            with patch.object(yaml_io.Path, 'home', return_value=root/'missing-home'), \
                    self.assertRaises(FileNotFoundError):
                resolve_experiment(CASE)
            source = profiles['software'].read_text()
            for key in ('node_artifact', 'image_pins'):
                document = yaml.safe_load(source)
                del document['software']['modules'][0]['config'][key]
                profiles['software'].write_text(yaml.safe_dump(document))
                with patch.object(yaml_io.Path, 'home', return_value=home), \
                        self.assertRaisesRegex(ValueError, key):
                    prepare_lock(resolve_experiment(CASE))

    def test_real_closed_yaml_plan_is_pure_and_exact(self):
        with tempfile.TemporaryDirectory() as temporary:
            scope = prepared(Path(temporary))
            with patch.object(Path, 'open', side_effect=AssertionError('unexpected read')):
                runtime.preflight(scope)
                admitted = load_benchmark_runtime(
                    scope, repo_root=Path(__file__).resolve().parents[2])
            self.assertEqual(admitted.procedure_id, 'empty')
            self.assertEqual(scope.plan.phases[-1].images[0].role, 'worker')
            for change in ({'cpu_pin': False}, {'netperf': True}):
                provider = replace(scope.experiment.provider,
                                   config={**scope.experiment.provider.config, **change})
                experiment = replace(scope.experiment, provider=provider)
                with self.assertRaises(ValueError):
                    runtime.planned_scope(experiment, scope.plan)
            software, = scope.experiment.software
            for key, value in (('cache_worker', False), ('kube_deployment', 'pod')):
                experiment = replace(scope.experiment, software=(replace(
                    software, config={**software.config, key: value}),))
                with self.assertRaises(ValueError):
                    runtime.planned_scope(experiment, scope.plan)

    def test_descriptor_refuses_scope_changes_mutable_or_missing_pins(self):
        for change in ({'sleep_time': 1}, {'applications_per_worker': 2}, {'clock_offset': 0},
                       {'image_pins': None}, {'image_pins': {'worker': {
                           **PIN, 'source_ref': 'example.invalid/empty:latest'}}},
                       {'image_pins': {'worker': {**PIN, 'source_ref':
                           'example.invalid/empty@sha256:'+'f'*64}}},
                       {'image_pins': {'worker': {**PIN, 'config_digest': 'sha256:'+'f'*64}}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor._resolve_options({**descriptor.OPTIONS, 'image_pins': {'worker': PIN},
                                             **change}, Path('test.yaml'), 'config')

    def test_exact_image_content_uses_existing_transport_policy(self):
        source = 'oci-archive:/private/empty.tar@'+PIN['source_ref'].partition('@')[2]
        resolved = descriptor._resolve_options({**descriptor.OPTIONS, 'image_pins': {
            'worker': {**PIN, 'source_ref': source}}}, Path('test.yaml'), 'config')
        self.assertEqual(resolved['image_pins']['worker']['source_ref'], source)

    def test_instrumented_images_bind_the_actual_software_phase(self):
        with tempfile.TemporaryDirectory() as temporary:
            scope = prepared(Path(temporary))
        phase = scope.plan.phases[-2]
        selection, = scope.experiment.software
        authority = '127.0.0.1:15300'
        staged = [SimpleNamespace(local_name=d.local_name, bindings=((d.owner, d.role),),
            immutable_ref=(authority+'/'+d.local_name.partition(':')[0]
                           +'@'+d.source_manifest_digest),
            identity=SimpleNamespace(manifest_digest=d.source_manifest_digest,
                                     config_digest=d.expected_config_digest,
                                     platform='linux/amd64'))
            for d in phase.images if d.role.removeprefix('kube-') in runtime._ROLES]
        forwards = SimpleNamespace(registry=SimpleNamespace(guest_authority=authority))
        actual = runtime.software_images(phase, selection, staged, forwards)
        self.assertEqual(set(actual), set(runtime._ROLES))
        staged[0].identity.config_digest = 'sha256:'+'f'*64
        with self.assertRaises(ValueError):
            runtime.software_images(phase, selection, staged, forwards)

    def test_actual_journal_collection_requires_retained_native_cursor(self):
        for cursor in ('cursor', 'vacuumed'):
            with self.subTest(cursor=cursor), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.cursor = 'cursor'
                run.components['kubelet'] = {'pid': 123}
                run.processes['kubelet'] = {'boot_id': 'boot'}
                run.artifact = SimpleNamespace(member_hashes={'kubelet': 'a'*64})
                run.nodes[2] = {'metadata': {'uid': UID},
                                'status': {'nodeInfo': {'bootID': 'boot'}}}
                raw = (json.dumps({'__CURSOR': cursor})+'\n'+json.dumps({
                    '_BOOT_ID': 'boot', '_PID': '123', 'MESSAGE': 'exact observed message'})+'\n')
                def command(*_args, run=run, raw=raw, **kwargs):
                    return run.save(kwargs['receipt'], raw.encode())
                with patch.object(run, 'command', side_effect=command), \
                        patch.object(run, 'process'):
                    if cursor == 'cursor':
                        run.collect_kubelet()
                        self.assertEqual((run.root/'kubelet.log').read_bytes(),
                                         b'exact observed message\n')
                        self.assertEqual(run.streams['kubelet']['projection']['native_sha256'],
                                         trace.analysis.sha(raw.encode()))
                    else:
                        with self.assertRaisesRegex(ValueError, 'boundary'):
                            run.collect_kubelet()
                self.assertEqual((run.root/'kubelet.journal.jsonl').read_text(), raw)

    def test_job_is_scheduled_and_readback_allows_only_api_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            record = run.expected_job
            spec = record['spec']['template']['spec']
            self.assertNotIn('nodeName', spec)
            self.assertEqual(spec['containers'][0]['resources'], {
                'requests': {'cpu': '50m', 'memory': '500Mi'}})
            self.assertEqual(spec['containers'][0]['imagePullPolicy'], 'Never')
            self.assertEqual(spec['affinity']['nodeAffinity'][
                'requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms'][0][
                    'matchFields'][0]['values'], ['worker'])
            record['metadata']['uid'] = UID
            spec['containers'][0]['terminationMessagePath'] = '/dev/termination-log'
            run.check_job(record)
            for field, value in (('nodeName', 'worker'), ('initContainers', [{}])):
                changed = deepcopy(record)
                changed['spec']['template']['spec'][field] = value
                with self.assertRaises(ValueError):
                    run.check_job(changed)

    def test_pod_and_cri_binding_reject_stale_restart_sandbox_or_attempt(self):
        pod = pod_fixture()
        self.assertEqual(runtime.owned_pod(pod, UID, {'owned': 'yes'}, 'worker', REF), CID)
        record = {'status': {'id': CID, 'metadata': {'name': 'empty', 'attempt': 0},
                            'labels': {'io.kubernetes.pod.uid': POD}, 'imageRef': REF,
                            'logPath': f'/var/log/pods/default_empty-pod_{POD}/empty/0.log'},
                  'info': {'sandboxID': SID}}
        sandbox = {'status': {'id': SID, 'metadata': {'uid': POD, 'name': 'empty-pod',
                                                     'namespace': 'default', 'attempt': 0}}}
        current = runtime.cri_identity(record, sandbox, pod, CID, REF, PIN['config_digest'])
        self.assertEqual(current['sandbox_id'], SID)
        for kind in ('owner', 'restart', 'attempt', 'sandbox'):
            p, r, s = deepcopy(pod), deepcopy(record), deepcopy(sandbox)
            if kind == 'owner':
                p['metadata']['ownerReferences'][0]['uid'] = POD
            elif kind == 'restart':
                p['status']['containerStatuses'][0]['restartCount'] = 1
            elif kind == 'attempt':
                r['status']['metadata']['attempt'] = 1
            else:
                s['status']['metadata']['uid'] = UID
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                runtime.owned_pod(p, UID, {'owned': 'yes'}, 'worker', REF)
                runtime.cri_identity(r, s, p, CID, REF, PIN['config_digest'])

    def test_actual_execute_waits_for_pending_running_and_succeeded_transport_states(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.nodes[1] = {'status': {'nodeInfo': {'bootID': 'boot'}}}
            pending = pod_fixture()
            pending['metadata']['labels'] = run.labels
            pending['status'] = {'phase': 'Pending', 'containerStatuses': [{
                'name': 'empty', 'restartCount': 0, 'containerID': '',
                'state': {'waiting': {'reason': 'ContainerCreating'}}}]}
            running = deepcopy(pending)
            running['status'].update(phase='Running', containerStatuses=[{
                'name': 'empty', 'restartCount': 0, 'containerID': 'containerd://'+CID,
                'state': {'running': {'startedAt': '2026-11-16T00:00:00Z'}}}])
            completed = deepcopy(running)
            completed['status'].update(phase='Succeeded')
            completed['status']['containerStatuses'][0]['state'] = {'terminated': {'exitCode': 0}}
            observations = iter([[], [pending], [running], [completed]])
            queries, bound = [], []
            applied = run.expected_job
            applied['metadata']['uid'] = UID
            finished = {**applied, 'status': {'succeeded': 1}}
            job_reads = iter([b'', json.dumps(finished).encode()])
            def transport(_guest, args, **_kwargs):
                queries.append(args)
                if args[:2] == ('python3', '-c'):
                    return json.dumps({'wall_ns': 1000000000, 'boot_id': 'boot'}).encode()+b'\n'+(
                        json.dumps(applied).encode())
                if args[3:5] == ('get', 'job'):
                    return next(job_reads)
                if args[3:5] == ('get', 'pods'):
                    return json.dumps({'items': next(observations)}).encode()
                raise AssertionError('unexpected native command '+repr(args))
            def bind(cid):
                bound.append(cid)
                run.app = {'cid': cid}
            with patch.object(run, 'command', side_effect=transport), \
                    patch.object(run, 'bind_application', side_effect=bind), \
                    patch.object(runtime.time, 'sleep'):
                run.execute()
            self.assertEqual(bound, [CID])
            self.assertEqual(run.pod['metadata']['uid'], POD)
            self.assertEqual(len(queries), 7)
            self.assertTrue((run.root/'job.completed.json').is_file())
            for change in ('ImagePullBackOff', 'CreateContainerConfigError'):
                invalid = deepcopy(pending)
                invalid['status']['containerStatuses'][0]['state']['waiting']['reason'] = change
                with self.assertRaises(ValueError):
                    runtime.owned_pod(invalid, UID, run.labels, 'worker', REF, allow_pending=True)

    def test_native_kubectl_stderr_policy_is_scoped_and_retains_complete_pairs(self):
        stderr = (
            b'I1116 12:00:00.123456       123 kubectl.go:32] '
            b'%!s(int64=1794826800123456789) [CONTINUUM] 0400\n'
            b'I1116 12:00:00.123457       123 kubectl.go:38] '
            b'%!s(int64=1794826800123456790) [CONTINUUM] 0402\n')
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.deployment = SimpleNamespace(known_hosts=Path(temporary)/'known_hosts',
                                             ssh_key=Path(temporary)/'id')
            for args in (('/usr/bin/kubectl', 'get', 'pods'),):
                with patch.object(runtime.execution, 'capture', return_value=(0, b'{}', stderr)):
                    self.assertEqual(run.command(run.controller, args), b'{}')
                name = f'command.{run.command_index:04d}'
                self.assertEqual((run.root/(name+'.stderr')).read_bytes(), stderr)
            for status, args, error in (
                    (1, ('/usr/bin/kubectl', 'get', 'pods'), stderr),
                    (0, ('true',), stderr),
                    (0, ('/usr/bin/kubectl', 'get', 'pods'), stderr+b'unknown warning\n')):
                with patch.object(runtime.execution, 'capture',
                                  return_value=(status, b'{}', error)), \
                        self.assertRaises(ValueError):
                    run.command(run.controller, args)
                name = f'command.{run.command_index:04d}'
                self.assertEqual((run.root/(name+'.stderr')).read_bytes(), error)
            with patch.object(runtime.kubecontrol, 'accept_kubectl_trace_stderr',
                              side_effect=AssertionError('nonzero must remain primary')), \
                    patch.object(runtime.execution, 'capture', return_value=(1, b'{}', stderr)), \
                    self.assertRaisesRegex(ValueError, 'exited 1'):
                run.command(run.controller, ('/usr/bin/kubectl', 'get', 'pods'))

    def test_each_collection_is_attempted_before_cleanup_even_on_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.cursor, run.app = 'cursor', {'cid': CID}
            events = []
            with patch.object(run, 'ready_nodes', side_effect=ValueError('node changed')), \
                    patch.object(run, 'control_plane',
                                 side_effect=lambda *args: events.append(args)), \
                    patch.object(run, 'collect_kubelet', side_effect=ValueError('journal lost')), \
                    patch.object(run, 'collect_application',
                                 side_effect=lambda: events.append('app')):
                errors = run.collect()
            self.assertEqual(len(errors), 2)
            self.assertEqual(len(events), 5)
            self.assertTrue((run.root/'collection.json').is_file())

    def test_cleanup_uses_uid_precondition_and_refuses_foreign_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.attempted, run.job_uid = True, UID
            record = run.expected_job
            record['metadata']['uid'] = UID
            calls = []
            with patch.object(run, 'get_job', side_effect=[record, None]), \
                    patch.object(run, 'pods', return_value=[]), \
                    patch.object(run, 'kube', side_effect=lambda *a, **k: calls.append((a, k))):
                run.cleanup()
            self.assertEqual(json.loads(calls[0][1]['payload'])['preconditions'], {'uid': UID})
            replacement = deepcopy(record)
            replacement['metadata']['uid'] = POD
            with self.assertRaises(ValueError):
                run.check_job(replacement)

    def test_clock_held_lifecycle_preserves_primary_and_collects_before_cleanup(self):
        for failure in (None, 'probe failure'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                scope = prepared(root)
                directory = root/TOKEN
                directory.mkdir()
                events = []
                fake = SimpleNamespace(artifacts={}, observed_images=[], placements=[],
                                       controller=SimpleNamespace(vm_id=1),
                                       worker=SimpleNamespace(vm_id=2))
                fake.prepare = lambda events=events: events.append('prepare')
                # Bind this synchronous test iteration's mutable observation list.
                # pylint: disable-next=dangerous-default-value
                def execute(events=events, failure=failure):
                    events.append('execute')
                    if failure:
                        raise RuntimeError(failure)
                fake.execute = execute
                fake.collect = lambda events=events: events.append('collect') or []
                fake.annotate = lambda events=events: events.append('annotate') or {
                    'analysis_complete': False, 'events': [1]*9,
                    'timings': [{'column': column, 'offset_seconds': None}
                                for _code, column, _component in trace.analysis.FIELDS],
                    'holds': ['no clock evidence']}
                fake.cleanup = lambda events=events: events.append('cleanup')
                fake.save = lambda *_args: None
                staged = SimpleNamespace()
                images = {'worker': (scope.plan.phases[-1].images[0], staged)}
                guests = {1: SimpleNamespace(), 2: SimpleNamespace()}
                with patch.object(runtime.shared, '_bound_images', return_value=(guests, images)), \
                        patch.object(runtime, 'software_images', return_value={}), \
                        patch.object(runtime, 'verify_node_artifact', return_value=SimpleNamespace(
                            source={'patch_sha256': trace.PATCH_SHA256})), \
                        patch.object(runtime, '_Run', return_value=fake), \
                        self.assertRaises(BenchmarkFailure) as caught:
                    runtime.run_benchmark(scope.experiment, scope.plan, SimpleNamespace(), None,
                                          (), SimpleNamespace(), directory)
                self.assertEqual(events, ['prepare', 'execute', 'collect', 'annotate', 'cleanup'])
                self.assertEqual(caught.exception.evidence.cleanup, 'succeeded')
                self.assertEqual(caught.exception.evidence.metrics, {})
                if failure:
                    self.assertEqual(caught.exception.evidence.detail, failure)
                else:
                    self.assertEqual(caught.exception.evidence.status, 'missing_required_data')
                    self.assertIn('clock', caught.exception.evidence.detail)
