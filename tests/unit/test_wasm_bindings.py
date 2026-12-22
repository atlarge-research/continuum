"""R12 arm selection, native route checks, task bindings and process identity."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel
# pylint: disable=too-many-public-methods
# Loop-local native fixture peers are consumed synchronously inside each subtest.
# pylint: disable=cell-var-from-loop
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from input.configuration import yaml_io
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.benchmarks.execution import BenchmarkFailure
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from modules.software.wasm_runtime import descriptor as wamr_descriptor
from tests.unit.wasm_memory_fixtures import (
    PIN, ROOT, SHIM_ARMS, TOKEN, UID, WasmRuntimeCase, binding_fixture, job_reply, pod_reply,
    prepared, run_fixture,
)


class WasmBindingTests(WasmRuntimeCase):
    def test_wasmedge_startup100_only_admits_exact_case_and_stock_dense_profile(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        arm = 'crun-wasmedge'
        options = {**descriptor.OPTIONS, 'arm': arm, 'pods': 100,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'pods': 401}, {'pods': True}, {'sleep_time': 6000},
                       {'pass': 'memory'}, {'image_pins': {'worker': PIN}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        request = runtime.job('owned', {}, 'worker', 'pinned', arm=arm, count=100)
        self.assertEqual(request['spec']['parallelism'], 100)
        self.assertEqual(request['spec']['completions'], 100)
        self.assertEqual(request['spec']['backoffLimit'], 0)
        self.assertEqual(request['spec']['template']['spec']['runtimeClassName'], arm)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root, arm=arm)
            home = root/'operator-home'
            for kind, name in (('environment', 'wasm-r12-local'),
                               ('software', 'wasm-r12-crun-wasmedge-local')):
                profile = home/'.continuum/configs/profiles'/kind/(name+'.yaml')
                profile.parent.mkdir(parents=True)
                profile.write_bytes((root/(kind+'.yaml')).read_bytes())
            with patch.object(yaml_io.Path, 'home', return_value=home):
                path = ROOT/'projects/wasm-memory/r12-crun-wasmedge-pods100.yaml'
                with self.assertRaisesRegex(ValueError, '500-Pod'):
                    load_benchmark_runtime(prepare_lock(resolve_experiment(path)), repo_root=ROOT)
                live = yaml.safe_load(profile.read_bytes())
                provider = live['software']['modules'][0]['config']
                provider['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
                profile.write_text(yaml.safe_dump(live))
                lock = prepare_lock(resolve_experiment(path))
                self.assertEqual(lock.experiment.benchmark.config, options)
                self.assertEqual(lock.plan.phases[-1].images[0].platform, 'wasi/wasm')
                self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                                 'wasm_memory')
                provider['resource_metrics']['kubelet_insecure_tls'] = False
                profile.write_text(yaml.safe_dump(live))
                with self.assertRaisesRegex(ValueError, 'stock Metrics'):
                    load_benchmark_runtime(prepare_lock(resolve_experiment(path)), repo_root=ROOT)

    def test_wasmedge_startup100_replays_all_bounded_native_observers(self):
        from modules.benchmarks.wasm_memory import runtime
        arm = 'crun-wasmedge'
        self.assertEqual(hashlib.sha256(runtime.DENSE_NATIVE.encode()).hexdigest(),
                         '7a8b29173e9b4f38e449f9eccfcc7f016be42fea77bdb5944e2077d650bb9a03')
        compile(runtime.DENSE_WASMEDGE_NATIVE, '<dense-wasmedge>', 'exec')
        self.assertIn('85256016', runtime.DENSE_WASMEDGE_PROCESS)
        self.assertIn("1<=len(q['processes'])<=8", runtime.DENSE_WASMEDGE_PROCESS)
        self.assertIn("len(q['processes'])==10", runtime.WASMEDGE_PROCESS)
        for batch_size in (1, 4, 5, 8):
            sample = self._bind_ten(arm, dense=True, batch_size=batch_size, realistic=True)
            self.assertEqual(sample['records'], 7*batch_size+3+(batch_size+3)//4)
            self.assertLess(sample['decoded_bytes'], 1024*1024)
            self.assertLess(sample['receipt_bytes'], 2*1024*1024)
            self.assertLess(sample['artifact_bytes']*13, 32*1024*1024)
        for fault in ('dense-route', 'dense-extra', 'dense-error', 'runtime-owner',
                      'runtime-artifact', 'executable', 'library', 'plugin-oci', 'plugin-process',
                      'raw-map-inode', 'pause-boot', 'pause-task', 'pause-cgroup',
                      'missing-map', 'shift-map', 'stale-map', 'short-digests', 'wrong-census'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten(arm, fault, dense=True)

    def test_crun_startup100_exact_profile_and_native_bindings(self):
        for arm, library_bytes in (('crun-wasmtime', 15371208), ('crun-wasmer', 42564312)):
            with self.subTest(arm=arm):
                self._check_scoped_startup100(arm, library_bytes)

    def test_crun_python_startup100_exact_profile_and_native_bindings(self):
        self._check_scoped_startup100('crun-python', None)

    def test_shim_wasmer100_defers_initial_log_reads_after_native_task_census(self):
        from modules.benchmarks.wasm_memory import runtime

        old = runtime.DENSE_SHIM_WASMER_NATIVE
        self.assertEqual(hashlib.sha256(old.encode()).hexdigest(),
                         'd91f5e786e48875a6819c5c88da8ad50166213137a3c6ac0b44eb4549aed3fb0')
        program = runtime.DENSE_SHIM_WASMER_BIND_NATIVE
        compile(program, '<wasmer-one-pass-bind>', 'exec')
        log_call = "  observe(READER,{'action':'log','path':path})"
        shim_call = "  observe(RUNTIME,{'action':'runtime'"
        self.assertEqual(program.count(log_call), 1)
        self.assertLess(program.index(shim_call), program.index(log_call))
        self.assertLess(old.index(log_call), old.index(shim_call))
        self.assertNotIn("q['action'] in ('bind','logs')", program)
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='shim-wasmer', count=100)
            for action, expected in (('bind', program), ('logs', old)):
                with (
                    self.subTest(action=action),
                    patch.object(runtime._Run, 'command',
                                 return_value=b'{"records":[]}') as command,
                    self.assertRaisesRegex(ValueError, 'dense native batch incomplete'),
                ):
                    run.dense_capture([pod_reply(run)], action)
                self.assertEqual(command.call_args.args[1][-1], expected)

    def test_shim_wasmtime_startup100_exact_profile_and_native_bindings(self):
        self._check_scoped_startup100('shim-wasmtime', None)

    def test_shim_wasmer_and_wasmedge_startup100_exact_profile_and_native_bindings(self):
        for arm in ('shim-wasmer', 'shim-wasmedge'):
            with self.subTest(arm=arm):
                self._check_scoped_startup100(arm, None)

    def test_wasmedge_shim_startup_joins_each_task_to_its_own_sandbox(self):
        for fault in ('missing-candidate', 'swapped-sids', 'stale-candidate', 'wrong-shim',
                      'candidate-namespace', 'candidate-argv', 'foreign-exe', 'python-cgroup',
                      'app-namespace', 'sandbox-namespace', 'short-digests', 'wrong-census',
                      'wrong-address'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten('shim-wasmedge', fault, dense=True)

    def test_startup_native_cap_charges_each_decoded_stream(self):
        for size in (1, 9):
            self._bind_ten('shim-wasmtime', 'exact-batch-bytes', dense=True, batch_size=size,
                           cohort=400)
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'batch byte cap'):
                self._bind_ten('shim-wasmtime', 'batch-bytes', dense=True, batch_size=size,
                               cohort=400)

    def _check_scoped_startup100(self, arm, library_bytes):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        native_python = arm == 'crun-python'
        shim = runtime.wamr.check_runtime.shim_spec(arm) if arm.startswith('shim-') else None
        options = {**descriptor.OPTIONS, 'arm': arm, 'pods': 100,
                   'image_pins': {'worker': descriptor.IMAGE_PIN if native_python
                                  else descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'pods': 401}, {'pods': True},
                       {'pass': 'memory'},
                       {'image_pins': {'worker': descriptor.WAMR_PIN if native_python else PIN}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        request = runtime.job('owned', {}, 'worker', 'pinned', arm=arm, count=100)
        self.assertEqual(request['spec']['parallelism'], 100)
        self.assertEqual(request['spec']['completions'], 100)
        self.assertEqual(request['spec']['activeDeadlineSeconds'], 300)
        self.assertEqual(request['spec']['template']['spec']['runtimeClassName'],
                         shim['class'] if shim else arm)
        if native_python or shim:
            self.assertNotIn('annotations', request['spec']['template']['metadata'])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root, arm=arm)
            home = root/'operator-home'
            for kind, name in (('environment', 'wasm-r12-local'),
                               ('software', f"wasm-r12-{shim['handler']}-shim-local" if shim
                                else f'wasm-r12-{arm}-local')):
                profile = home/'.continuum/configs/profiles'/kind/(name+'.yaml')
                profile.parent.mkdir(parents=True)
                profile.write_bytes((root/(kind+'.yaml')).read_bytes())
            with patch.object(yaml_io.Path, 'home', return_value=home):
                path = ROOT/f'projects/wasm-memory/r12-{arm}-pods100.yaml'
                with self.assertRaisesRegex(ValueError, '500-Pod'):
                    load_benchmark_runtime(prepare_lock(resolve_experiment(path)), repo_root=ROOT)
                live = yaml.safe_load(profile.read_bytes())
                provider = live['software']['modules'][0]['config']
                provider['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
                profile.write_text(yaml.safe_dump(live))
                lock = prepare_lock(resolve_experiment(path))
                self.assertEqual(lock.experiment.benchmark.config, options)
                self.assertEqual(lock.plan.phases[-1].images[0].platform,
                                 'linux/amd64' if native_python else 'wasi/wasm')
                self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                                 'wasm_memory')
                provider['resource_metrics']['kubelet_insecure_tls'] = False
                profile.write_text(yaml.safe_dump(live))
                with self.assertRaisesRegex(ValueError, 'stock Metrics'):
                    load_benchmark_runtime(prepare_lock(resolve_experiment(path)), repo_root=ROOT)
        self.assertEqual(hashlib.sha256(runtime.DENSE_WASMEDGE_NATIVE.encode()).hexdigest(),
                         '6f34b6a1867a7e446ec6ec5fbe32948a8816fea8111b38827dfaa0508fdb06f7')
        self.assertEqual(hashlib.sha256(runtime.DENSE_WASMTIME_NATIVE.encode()).hexdigest(),
                         'eec9a918b6f7ea6d979dd496bce4b84ef022954532d368a0a5c5e41a40f1dd7f')
        self.assertEqual(hashlib.sha256(runtime.DENSE_SHIM_WASMTIME_NATIVE.encode()).hexdigest(),
                         '20b35985a53a584ab56e312310da063c0fd45aa78804fb856a003336957ecac5')
        self.assertEqual(hashlib.sha256(runtime.DENSE_SHIM_WASMTIME_RUNTIME.encode()).hexdigest(),
                         'bc2f1896640644c68fca9f503f93e21678c04ed1c7fd0a81c2aff90e89034590')
        selector = arm.removeprefix('crun-').upper()
        observer = (runtime.DENSE_CRUN_PYTHON_NATIVE if native_python else
                    getattr(runtime, f'DENSE_SHIM_{shim["handler"].upper()}_NATIVE') if shim else
                    getattr(runtime, f'DENSE_{selector}_NATIVE'))
        compile(observer, f'<dense-{arm}>', 'exec')
        if shim:
            scope = getattr(runtime, f'DENSE_SHIM_{shim["handler"].upper()}_RUNTIME')
            self.assertIn(f"q['arm']=={arm!r}", observer)
            self.assertIn(f"q['shim_path']=={shim['path']!r}", scope)
            self.assertIn(repr(scope), observer)
        if library_bytes is not None:
            maps = getattr(runtime, f'DENSE_{selector}_PROCESS')
            self.assertIn(str(library_bytes), maps)
            self.assertIn("1<=len(q['processes'])<=8", maps)
        for width in (3, 8):
            sample = self._bind_ten(arm, dense=True, batch_size=width, realistic=True)
            self.assertEqual(sample['records'], 7*width+3+int(library_bytes is not None))
            self.assertLess(sample['decoded_bytes'], 1024*1024)
            self.assertLess(sample['receipt_bytes'], 2*1024*1024)
            self.assertLess(sample['artifact_bytes']*13, 32*1024*1024)
        selected_faults = (('wrapper', 'python-options', 'pause-options', 'python-cgroup')
                           if native_python else ('executable', 'library', 'raw-map-inode'))
        if shim:
            selected_faults = ('executable', 'runtime-name', 'pause-image', 'shim-hash',
                               'unrelated-shim', 'task-overlap', 'shim-truncated')
        else:
            selected_faults += ('pause-cgroup',)
        for fault in ('dense-route', 'dense-extra', 'dense-error', 'runtime-owner',
                      'runtime-artifact', 'pause-boot', 'pause-task',
                      *selected_faults):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten(arm, fault, dense=True)

    def test_ten_and_dense_startup_reject_noninteger_native_attempts(self):
        for count in (10, 100):
            for fault in ('app-attempt', 'sandbox-attempt'):
                with self.subTest(count=count, fault=fault), self.assertRaises(ValueError):
                    self._bind_ten('runc-python', fault, dense=count == 100)

    def test_startup_logs_bind_distinct_physical_frames_to_the_initial_file(self):
        start = (b'2026-11-23T12:00:00Z stdout F Hello, World!\n'
                 b'2026-11-23T12:00:00Z stdout F Sleeping for 60 seconds\n')
        end = start+b'2026-11-23T12:01:00Z stdout F Goodbye, World!\n'
        for fault in (None, 'stream', 'separator', 'inode', 'device', 'prefix', 'replaced', 'zero'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'runc-python', 10, False)
                pod = pod_reply(run)
                first = start
                if fault == 'stream':
                    first = start.replace(b'stdout', b'stderr')
                if fault == 'separator':
                    first = start.replace(b'\n2026-11-23T12:00:00Z stdout F ', '\u2028'.encode())
                def log(_guest, _argv, *, payload):
                    raw = first if not run.startup_logs else end
                    if run.startup_logs and fault == 'prefix':
                        raw = raw.replace(b'00Z stdout F Sleeping', b'01Z stdout F Sleeping')
                    return json.dumps({'path': json.loads(payload)['path'], 'boot_id': UID,
                        'device': True if fault == 'device' else 0 if fault == 'zero' else 1,
                        'inode': 0 if fault == 'inode' else
                                 20 if fault == 'replaced' and run.startup_logs else 21,
                        'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                        'data': base64.b64encode(raw).decode()}).encode()
                run.command = log
                if fault in ('stream', 'separator', 'inode', 'device', 'zero'):
                    with self.assertRaises(ValueError):
                        run.application_log(pod, stage='started')
                else:
                    run.application_log(pod, stage='started')
                    if fault:
                        with self.assertRaises(ValueError):
                            run.application_log(pod)
                    else:
                        self.assertEqual(run.application_log(pod)[-1], 'Goodbye, World!')

    def test_wamr_executable_requires_stable_exact_installed_inode_for_both_paths(self):
        from modules.benchmarks.wasm_memory import runtime
        metadata = {'device': 64768, 'inode': 6981769, 'bytes': wamr_descriptor.CRUN_BYTES,
                    'mode': 0o100755, 'mtime_ns': 100, 'ctime_ns': 100}
        for path in (runtime.wamr.PREFIX+'/bin/crun', '/'):
            record = {'boot_id': UID, 'host_pid': 1000, 'namespace_pid': 1,
                      'start_ticks': 10, 'cgroup': '0::/kubepods/'+('c'*64),
                      'cmdline_sha256': 'b'*64, 'executable': path,
                      'executable_sha256': wamr_descriptor.CRUN_SHA256}
            stamp = {key: record[key] for key in ('boot_id', 'host_pid', 'namespace_pid',
                                                 'start_ticks', 'cgroup', 'cmdline_sha256')}
            record['executable_file'] = {'installed_path': runtime.wamr.PREFIX+'/bin/crun',
                'installed_sha256': wamr_descriptor.CRUN_SHA256,
                'readlink_after': path, 'process_before': stamp, 'process_after': deepcopy(stamp),
                **{key: deepcopy(metadata) for key in ('actual_before', 'actual_after',
                                                      'installed_before', 'installed_after',
                                                      'actual_current', 'installed_current')}}
            runtime.check_wamr_executable(record)
            for fault in ('path', 'deleted', 'link-change', 'installed-path', 'actual-hash',
                          'installed-hash', 'device', 'inode', 'bytes', 'mode', 'mtime', 'ctime',
                          'current-exe', 'current-installed', 'nonregular', 'wrong-size',
                          'boot', 'pid', 'start', 'cgroup', 'namespace', 'cmdline'):
                changed = deepcopy(record)
                proof = changed['executable_file']
                if fault in ('path', 'deleted'):
                    changed['executable'] = '/foreign/crun' if fault == 'path' else '/ (deleted)'
                elif fault == 'link-change':
                    proof['readlink_after'] = '/foreign/crun'
                elif fault == 'installed-path':
                    proof['installed_path'] = '/foreign/crun'
                elif fault == 'actual-hash':
                    changed['executable_sha256'] = 'f'*64
                elif fault == 'installed-hash':
                    proof['installed_sha256'] = 'f'*64
                elif fault in ('device', 'inode', 'bytes', 'mode', 'mtime', 'ctime'):
                    key = {'mtime': 'mtime_ns', 'ctime': 'ctime_ns'}.get(fault, fault)
                    proof['actual_after'][key] += 1
                elif fault in ('current-exe', 'current-installed'):
                    key = 'actual_current' if fault == 'current-exe' else 'installed_current'
                    proof[key]['inode'] += 1
                elif fault in ('nonregular', 'wrong-size'):
                    for key in ('actual_before', 'actual_after', 'installed_before',
                                'installed_after', 'actual_current', 'installed_current'):
                        proof[key]['mode' if fault == 'nonregular' else 'bytes'] = \
                            0o40755 if fault == 'nonregular' else 1
                else:
                    key = {'boot': 'boot_id', 'pid': 'host_pid', 'start': 'start_ticks',
                           'namespace': 'namespace_pid', 'cmdline': 'cmdline_sha256'}.get(
                               fault, fault)
                    proof['process_after'][key] = 'changed'
                with self.subTest(path=path, fault=fault), self.assertRaises(ValueError):
                    runtime.check_wamr_executable(changed)

    def test_wamr_native_executable_probe_keeps_actual_fd_metadata_and_observed_root(self):
        from modules.benchmarks.wasm_memory import runtime
        path_type = type(Path('/'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root/'123'
            base.mkdir()
            boot = root/'sys/kernel/random/boot_id'
            boot.parent.mkdir(parents=True)
            boot.write_text(UID)
            (base/'stat').write_text('123 (crun) S '+'0 '*18+'10')
            (base/'status').write_text('NSpid:\t123\t1\n')
            (base/'cgroup').write_text('0::/kubepods/'+('c'*64))
            (base/'cmdline').write_bytes(b'crun\0run\0owned')
            pinned = root/'pinned'
            pinned.write_bytes(b'pinned executable fixture')
            (base/'exe').symlink_to(pinned)
            installed = runtime.wamr.PREFIX+'/bin/crun'
            original_open, original_stat = os.open, os.stat
            def path(value):
                return root/str(value)[len('/proc/'):] if str(value).startswith('/proc/') \
                    else root if str(value) == '/proc' else path_type(value)
            def open_file(value, flags, *args, **kwargs):
                self.assertTrue(flags & os.O_NOFOLLOW)
                return original_open(pinned if str(value) == installed else value,
                                     flags, *args, **kwargs)
            def stat_file(value, *args, **kwargs):
                return original_stat(pinned if str(value) == installed else value,
                                     *args, **kwargs)
            output = io.StringIO()
            with patch.object(sys, 'stdin', io.StringIO('{"action":"process","pid":123}')), \
                    patch.object(sys, 'stdout', output), \
                    patch('pathlib.Path', side_effect=path), \
                    patch.object(os, 'open', side_effect=open_file), \
                    patch.object(os, 'stat', side_effect=stat_file), \
                    patch.object(os, 'readlink', return_value='/'):
                # pylint: disable-next=exec-used
                exec(compile(runtime.WAMR_EXECUTABLE, '<fixed WAMR executable probe>', 'exec'), {})
            observed = json.loads(output.getvalue())
            self.assertEqual(observed['executable'], '/')
            self.assertEqual(observed['namespace_pid'], 1)
            self.assertEqual(observed['start_ticks'], 10)
            proof = observed['executable_file']
            self.assertEqual(proof['installed_path'], installed)
            self.assertEqual(proof['actual_before'], proof['installed_after'])
            self.assertEqual(proof['actual_current'], proof['actual_after'])
            self.assertEqual(proof['installed_current'], proof['installed_after'])
            self.assertEqual(proof['process_before'], proof['process_after'])
            self.assertEqual(proof['actual_before']['inode'], pinned.stat().st_ino)
            self.assertEqual(observed['executable_sha256'],
                             hashlib.sha256(pinned.read_bytes()).hexdigest())
            self.assertEqual(observed['executable_sha256'], proof['installed_sha256'])

    def test_actual_dispatch_binds_only_the_arm_declared_staged_platform(self):
        """Reach the real shared binder before the native workload boundary."""
        from modules.benchmarks.wasm_memory import runtime
        for arm, platform in (('runc-python', 'linux/amd64'), ('crun-wamr', 'wasi/wasm')):
            for fault in (None, 'platform', 'declaration', 'manifest', 'config', 'reference'):
                with self.subTest(arm=arm, fault=fault), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    lock = prepared(root, arm=arm)
                    self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                                     'wasm_memory')
                    owner, _controller, _worker, declarations = runtime.planned_scope(
                        lock.experiment, lock.plan)
                    declaration = declarations['worker']
                    guests = tuple(SimpleNamespace(vm_id=index, name='cloud_'+str(index),
                                                   ip='192.0.2.'+str(index))
                                   for index in (1, 2))
                    deployment = SimpleNamespace(bindings=guests)
                    authority = '127.0.0.1:15300'
                    reference = (authority+'/'+declaration.local_name.partition(':')[0]
                                 +'@'+declaration.source_manifest_digest)
                    identity = SimpleNamespace(platform=platform,
                        manifest_digest=declaration.source_manifest_digest,
                        config_digest=declaration.expected_config_digest)
                    image = SimpleNamespace(identity=identity, immutable_ref=reference,
                        local_name=declaration.local_name, bindings=((owner, 'worker'),))
                    forwards = SimpleNamespace(guests=(guests[1],), registry=SimpleNamespace(
                        guest_authority=authority, destination=lambda image: image.local_name))
                    if fault == 'platform':
                        identity.platform = 'foreign/architecture'
                    elif fault == 'declaration':
                        declarations['worker'] = replace(declaration,
                            platform='linux/amd64' if arm == 'crun-wamr' else 'wasi/wasm')
                    elif fault == 'manifest':
                        identity.manifest_digest = 'sha256:'+'f'*64
                    elif fault == 'config':
                        identity.config_digest = 'sha256:'+'f'*64
                    elif fault == 'reference':
                        image.immutable_ref = authority+'/foreign@'+identity.manifest_digest
                    if fault == 'declaration':
                        with self.assertRaises(ValueError):
                            runtime.shared._bound_images(lock.experiment, lock.plan, deployment,
                                (image,), forwards, owner, declarations, expected_platform=platform)
                        continue
                    if fault is None:
                        if arm == 'crun-wamr':
                            with self.assertRaisesRegex(ValueError, 'Unexpected staged worker'):
                                runtime.shared._bound_images(lock.experiment, lock.plan,
                                    deployment, (image,), forwards, owner, declarations)
                        else:
                            runtime.shared._bound_images(lock.experiment, lock.plan, deployment,
                                                        (image,), forwards, owner, declarations)
                    directory = root/TOKEN
                    directory.mkdir()
                    boundary = RuntimeError('native workload boundary')
                    with patch.object(runtime, '_Run', side_effect=boundary) as native, \
                            self.assertRaises(BenchmarkFailure) as caught:
                        runtime.run_benchmark(lock.experiment, lock.plan, deployment, None,
                                              (image,), forwards, directory)
                    if fault is None:
                        self.assertIs(caught.exception.__cause__, boundary)
                        native.assert_called_once()
                    else:
                        self.assertIsInstance(caught.exception.__cause__, ValueError)
                        native.assert_not_called()

    def test_shim_arm_uses_exact_wasi_pin_and_annotation_free_runtime_class(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        options = {**descriptor.OPTIONS, 'arm': 'shim-wasmtime',
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        with self.assertRaises(ValueError):
            descriptor.resolve_options({**options, 'image_pins': {'worker': descriptor.IMAGE_PIN}},
                                       'fixture', 'config')
        requested = runtime.job('owned', {}, 'worker', 'pinned', arm='shim-wasmtime')
        template = requested['spec']['template']
        self.assertEqual(template['spec']['runtimeClassName'], 'wasmtime-rc')
        self.assertNotIn('annotations', template['metadata'])

    def test_shim_native_proof_rejects_foreign_binary_pid_namespace_and_task_overlap(self):
        from modules.benchmarks.wasm_memory import runtime
        sid = 'c'*64
        proof = {'boot_id': UID, 'containerd': {'pid': 100, 'start_ticks': 10,
            'executable': '/usr/bin/containerd', 'sha256': 'b'*64},
            'shims': {sid: {'pid': 200, 'start_ticks': 20,
                'executable': runtime.wamr.check_runtime.SHIM_PREFIX+'/bin/'+
                              runtime.wamr.check_runtime.SHIM_NAME,
                'sha256': wamr_descriptor.SHIM_SHA256,
                'host_pid_namespace': True,
                'argv': ['shim', '-namespace', 'k8s.io', '-id', sid]}}}
        sandbox = {sid: {'boot_id': UID, 'host_pid': 200, 'start_ticks': 20,
                        'executable': runtime.wamr.check_runtime.SHIM_PATH,
                        'executable_sha256': wamr_descriptor.SHIM_SHA256}}
        runtime.check_runtime(proof, UID, {sid}, arm='shim-wasmtime', task_pids={300, 400},
                              sandbox_processes=sandbox)
        for field, value in (('sha256', 'f'*64), ('executable', '/foreign/shim'),
                             ('host_pid_namespace', False), ('pid', 300)):
            changed = deepcopy(proof)
            changed['shims'][sid][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                runtime.check_runtime(changed, UID, {sid}, arm='shim-wasmtime',
                                      task_pids={300, 400}, sandbox_processes=sandbox)
        for field, value in (('host_pid', 201), ('start_ticks', 21), ('boot_id', 'foreign'),
                             ('executable_sha256', 'f'*64)):
            changed = deepcopy(sandbox)
            changed[sid][field] = value
            with self.subTest(sandbox_field=field), self.assertRaises(ValueError):
                runtime.check_runtime(proof, UID, {sid}, arm='shim-wasmtime',
                                      task_pids={300, 400}, sandbox_processes=changed)

    def test_shim_native_census_retains_missing_and_duplicate_operands_before_rejection(self):
        for arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
            self._shim_census(arm)

    def test_dense_shim_census_excludes_foreign_sids_and_holds_ambiguous_candidates(self):
        self._shim_census('shim-wasmtime', dense=True)

    def test_grouped_shim_census_charges_both_task_and_selected_shim_candidates(self):
        for arm in SHIM_ARMS:
            for width in (17, 24):
                with self.subTest(arm=arm, width=width):
                    self._shim_census(arm, dense=True, width=width)

    def _shim_census(self, arm, *, dense=False, width=1):
        from modules.benchmarks.wasm_memory import runtime
        scenarios = (('foreign', 'duplicate', 'overflow', 'oversized', 'malformed') if dense
                     else ('missing', 'duplicate', 'overflow', 'shared-sandbox-daemon'))
        if width > 8:
            scenarios = ('foreign', 'overflow')
        for scenario in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                proc = root/'proc'
                (proc/'sys/kernel/random').mkdir(parents=True)
                (proc/'sys/kernel/random/boot_id').write_text(UID)
                (proc/'1/ns').mkdir(parents=True)
                (proc/'1/ns/pid').symlink_to('host')
                shim = root/runtime.wamr.check_runtime.shim_spec(arm)['name']
                shim.write_bytes(b'shim')
                daemon = root/'containerd'
                daemon.write_bytes(b'daemon')
                sid = 'c'*64
                def candidate(pid, executable, namespace, argv, comm='shim'):
                    base = proc/str(pid)
                    (base/'ns').mkdir(parents=True)
                    (base/'ns/pid').symlink_to(namespace)
                    (base/'exe').symlink_to(executable)
                    (base/'comm').write_text(comm)
                    (base/'stat').write_text(str(pid)+' (shim) S '+'0 '*18+'20')
                    (base/'cmdline').write_bytes(b'\0'.join(x.encode() for x in argv)+b'\0')
                argv = ['shim', '-namespace', 'k8s.io', '-id', sid]
                candidate(100, daemon, 'host', ['containerd'], comm='containerd')
                candidate(200, shim, 'task', argv)
                candidate(201, shim, 'host', argv)
                foreign = root/'foreign'/shim.name
                foreign.parent.mkdir()
                foreign.write_bytes(b'foreign')
                if width == 1:
                    candidate(202, foreign, 'host', argv)
                candidate(203, shim, 'host', ['shim', '-id', 'd'*64])
                if scenario == 'duplicate':
                    candidate(204, shim, 'host', argv)
                    candidate(205, shim, 'host', argv)
                if scenario == 'shared-sandbox-daemon':
                    candidate(204, shim, 'host', argv)
                if width == 1 and scenario == 'overflow':
                    for pid in range(204, 240):
                        candidate(pid, shim, 'task', argv)
                if dense:
                    for pid in range(300, 340):
                        candidate(pid, shim, 'host', ['shim', '-id', f'{pid:064x}'])
                    if scenario == 'oversized':
                        candidate(204, shim, 'host', ['shim', 'x'*17000, '-id', sid])
                    if scenario == 'malformed':
                        candidate(204, shim, 'host', [*argv, '-id', 'd'*64])
                output = io.StringIO()
                request = {'action': 'runtime', 'arm': arm, 'sandboxes': [sid],
                           'task_pids': [201], 'shim_path': str(shim)}
                if dense:
                    request.update(task_pids=[200], binary='')
                    if width > 8:
                        source = runtime._SHIM_GROUP_CENSUS[arm]
                        for index in range(1, width):
                            other = f'{index:064x}'
                            pid = 400+2*index
                            request['sandboxes'].append(other)
                            request['task_pids'].append(pid)
                            candidate(pid, shim, 'task', [*argv[:-1], other])
                            candidate(pid+1, shim, 'host', [*argv[:-1], other])
                        if scenario == 'overflow':
                            for pid in range(500, 500+49-2*width):
                                candidate(pid, shim, 'host', argv)
                    else:
                        source = runtime.DENSE_SHIM_WASMTIME_RUNTIME
                    source = source.replace(repr(runtime.wamr.check_runtime.shim_spec(arm)['path']),
                                            repr(str(shim)))
                    source = source.replace("'/proc", repr(str(proc))[:-1])
                    def digest(stream):
                        return hashlib.file_digest(stream, 'sha256').hexdigest()
                    with (patch.object(sys, 'stdin', io.StringIO(json.dumps(request))),
                          patch.object(sys, 'stdout', output)):
                        compiled = compile(source, '<dense shim census>', 'exec')
                        # pylint: disable-next=exec-used
                        exec(compiled, {'group_digest': digest})
                    proof = json.loads(output.getvalue())
                    census = proof['shim_census']
                    reasons = {row['pid']: row['reason'] for row in census['candidates']}
                    self.assertFalse(set(reasons) & {203, *range(300, 340)})
                    if width > 8:
                        overflow = scenario == 'overflow'
                        self.assertEqual(len(reasons), 48 if overflow else 2*width)
                        self.assertEqual(census['truncated'], overflow)
                        if not overflow:
                            self.assertEqual(set(proof['shims']), set(request['sandboxes']))
                            self.assertCountEqual(reasons.values(),
                                                  ['bound-task-pid', 'selected']*width)
                        continue
                    self.assertLessEqual(len(reasons), 32)
                    if scenario != 'overflow':
                        self.assertEqual(reasons[200], 'bound-task-pid')
                        self.assertEqual(reasons[202], 'executable-path')
                        self.assertEqual(census['missing_sandboxes'], [])
                    if scenario == 'duplicate':
                        self.assertEqual({reasons[201], reasons[204], reasons[205]},
                                         {'selected', 'duplicate-sandbox'})
                    elif scenario != 'overflow':
                        self.assertEqual(reasons[201], 'selected')
                        self.assertEqual(proof['shims'][sid]['pid'], 201)
                    self.assertEqual(census['duplicate_sandboxes'],
                                     [sid] if scenario == 'duplicate' else [])
                    self.assertEqual(census['truncated'],
                                     scenario in ('overflow', 'oversized', 'malformed'))
                    if scenario != 'foreign':
                        with self.assertRaisesRegex(ValueError, 'shim census'):
                            runtime.check_runtime(proof, UID, {sid}, arm=arm, task_pids={200})
                    continue
                source = runtime.NATIVE.replace("'/proc", repr(str(proc))[:-1])
                with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                        patch.object(sys, 'stdout', output), \
                        self.assertRaises(SystemExit) as exited:
                    # pylint: disable-next=exec-used
                    exec(compile(source, '<shim census>', 'exec'), {})
                self.assertEqual(exited.exception.code, 0)
                proof = json.loads(output.getvalue())
                census = proof['shim_census']
                self.assertLessEqual(len(census['candidates']), 32)
                reasons = {row['pid']: row['reason'] for row in census['candidates']}
                if scenario != 'overflow':
                    self.assertEqual(reasons[200], 'task-pid-namespace')
                    self.assertEqual(reasons[201], 'bound-task-pid')
                    self.assertEqual(reasons[202], 'executable-path')
                    self.assertEqual(reasons[203], 'foreign-or-missing-sid')
                self.assertEqual(census['missing_sandboxes'], [] if scenario in
                                 ('duplicate', 'shared-sandbox-daemon') else [sid])
                if scenario == 'duplicate':
                    self.assertEqual(census['duplicate_sandboxes'], [sid])
                self.assertEqual(census['truncated'], scenario == 'overflow')
                if scenario == 'shared-sandbox-daemon':
                    self.assertEqual(proof['shims'][sid]['pid'], 204)
                    self.assertEqual(census['accepted_sandboxes'], [sid])
                    continue
                with self.assertRaisesRegex(ValueError, 'shim census'):
                    runtime.check_runtime(proof, UID, {sid}, arm=arm, task_pids={201})

    def test_wamr_arm_uses_existing_benchmark_and_explicit_smart_pod_annotation(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        options = {**descriptor.OPTIONS, 'arm': 'crun-wamr',
                   'image_pins': {'worker': {
                       'source_ref': 'docker.io/macko99vu/wasmrust@sha256:'
                           '84bad8b4bd4b606fa9b959e94ab0ecdb6fee17d9d6eba5fc5ff218feb5c05ba0',
                       'config_digest': 'sha256:'
                           'ef235c23bc9fc557460d61da28ceaa014c6cc81a0f24683d418a270c59436398'}}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        requested = runtime.job('r12-owned', {}, 'worker', 'pinned', arm='crun-wamr')
        template = requested['spec']['template']
        self.assertEqual(template['metadata']['annotations'],
                         {'module.wasm.image/variant': 'compat-smart'})
        self.assertEqual(template['spec']['runtimeClassName'], 'crun-wamr')
        self.assertEqual(template['spec']['containers'][0]['env'],
                         [{'name': 'SLEEP_TIME', 'value': '60'}])
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.arm, run.uid = 'crun-wamr', UID
            for annotations in ({}, {'module.wasm.image/variant': 'compat'},
                    {'module.wasm.image/variant': 'compat-smart', 'run.oci.handler': 'wasm'}):
                pod = pod_reply(run)
                pod['metadata']['annotations'] = annotations
                with self.subTest(annotations=annotations), self.assertRaises(ValueError):
                    run.check_pods([pod])
                record = job_reply(run)
                record['spec']['template']['metadata']['annotations'] = annotations
                with self.subTest(job_annotations=annotations), self.assertRaises(ValueError):
                    run.check_job(record)

    def test_actual_resolver_lock_and_normal_runtime_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            lock = prepared(Path(temporary))
            runtime = load_benchmark_runtime(lock, repo_root=ROOT)
            self.assertEqual(runtime.procedure_id, 'wasm_memory')
            self.assertEqual(len(load_software_runtimes(
                lock.experiment, lock.plan, repo_root=ROOT)), 1)
            software, benchmark = lock.plan.phases[1:]
            self.assertEqual((len(software.images), len(software.actions)), (10, 3))
            self.assertEqual((len(benchmark.images), len(benchmark.actions)), (1, 1))
            self.assertEqual(benchmark.images[0].target_vm_ids, (2,))
            for change in ({'pods': 400}, {'pass': 'memory'}, {'arm': 'crun-wamr'},
                           {'sleep_time': 6000}):
                experiment = lock.experiment
                selection = replace(experiment.benchmark,
                    config={**experiment.benchmark.config, **change})
                changed = prepare_lock(replace(experiment, benchmark=selection))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    load_benchmark_runtime(changed, repo_root=ROOT)

    def test_exact_scheduler_managed_python_control_job(self):
        from modules.benchmarks.wasm_memory.runtime import job
        record = job('r12-owned', {'owned': 'yes'}, 'worker', 'image@sha256:'+'a'*64)
        self.assertEqual(record['spec']['completions'], 10)
        self.assertEqual(record['spec']['parallelism'], 10)
        spec = record['spec']['template']['spec']
        self.assertNotIn('nodeName', spec)
        self.assertNotIn('runtimeClassName', spec)
        container, = spec['containers']
        self.assertEqual(container['resources'], {'requests': {'cpu': '15m', 'memory': '200Mi'}})
        self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '60'}])
        self.assertEqual(container['imagePullPolicy'], 'Never')
        self.assertNotIn('command', container)
        self.assertNotIn('args', container)

    def test_shipped_project_case_uses_normal_private_profiles_and_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            home = root/'operator-home'
            for kind in ('environment', 'software'):
                path = home/'.continuum/configs/profiles'/kind/'wasm-r12-local.yaml'
                path.parent.mkdir(parents=True)
                path.write_bytes((root/(kind+'.yaml')).read_bytes())
            with patch.object(yaml_io.Path, 'home', return_value=home):
                for case in ('r12-runc-python-pods010.yaml',
                             'r12-runc-python-memory-pods010.yaml'):
                    lock = prepare_lock(resolve_experiment(ROOT/'projects/wasm-memory'/case))
                    self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                                     'wasm_memory')
            self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            self.assertEqual(lock.experiment.benchmark.config['pods'], 10)
            for change in ({'cpu_pin': False}, {'delete_on_exit': False},
                           {'guest_release': '20.04'}):
                experiment = lock.experiment
                provider = replace(experiment.provider,
                                   config={**experiment.provider.config, **change})
                changed = prepare_lock(replace(experiment, provider=provider))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    load_benchmark_runtime(changed, repo_root=ROOT)

    def test_local_archive_pin_preserves_exact_python_leaf_and_rejects_wrong_identity(self):
        from modules.benchmarks.wasm_memory import descriptor
        options = {**descriptor.OPTIONS, 'image_pins': {'worker': {
            **PIN, 'source_ref': 'oci-archive:/private/python.oci.tar@'+
            PIN['source_ref'].partition('@')[2]}}}
        descriptor.resolve_options(options, 'fixture', 'config')
        for change in ({'pods': 10.0}, {'pods': True}, {'unexpected': 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        options['image_pins']['worker']['source_ref'] = 'docker.io/foreign/python@'+ \
            PIN['source_ref'].partition('@')[2]
        with self.assertRaises(ValueError):
            descriptor.resolve_options(options, 'fixture', 'config')

    def test_ten_pod_runc_memory_checks_the_pause_directory_and_application_hold(self):
        self._bind_ten('runc-python', memory=True)
        for mutation in ('missing-hold', 'duplicate-hold', 'short-hold', 'pause-cwd'):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'hold|pause'):
                self._bind_ten('runc-python', mutation, memory=True)

    def test_ten_pod_observations_depend_on_cohort_size_and_task_route(self):
        from modules.benchmarks.wasm_memory import runtime
        with patch.object(runtime, 'cri_lifetime', wraps=runtime.cri_lifetime) as observe:
            self._bind_ten('crun-wamr', dense=True, cohort=400, batch_size=10)
            observe.assert_not_called()
            self._bind_ten('crun-wamr')
            self.assertEqual(observe.call_count, 10)
        for arm in ('runc-python', 'crun-python', 'shim-wasmer'):
            with self.subTest(arm=arm), self.assertRaisesRegex(ValueError, 'routing annotations'):
                self._bind_ten(arm, 'null-variant')

    def test_ten_joins_exact_handler_and_typed_running_times(self):
        for arm in ('runc-python', 'crun-wamr', 'shim-wasmer'):
            for fault in ('cri-handler', 'info-handler', 'cri-created', 'cri-started',
                          'cri-finished', 'cri-exit', 'pause-task', 'missing-hold'):
                with self.subTest(arm=arm, fault=fault), self.assertRaises(ValueError):
                    self._bind_ten(arm, fault)
        for fault in ('runtime-owner', 'wrong-kind', 'deleting-class', 'raw-map-inode',
                      'pause-options', 'app-options', 'pause-boot', 'pause-cgroup'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten('crun-wamr', fault)
        for fault in ('runc-options', 'app-options', 'pause-options', 'foreign-exe'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten('runc-python', fault)
        for fault in ('missing-candidate', 'duplicate-candidate', 'shim-truncated'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten('shim-wasmedge', fault)

    def test_bind_joins_ten_current_cri_ctr_process_and_runc_records(self):
        self._bind_ten('runc-python')

    def test_wamr_bind_joins_ten_current_cids_to_actual_engine_and_separate_pause_specs(self):
        self._bind_ten('crun-wamr')
        self._bind_ten('crun-wamr', 'detached-executable')
        for mutation in ('cid-annotation', 'sid-annotation', 'cid-compat', 'sid-compat',
                         'competing-cid', 'competing-sid', 'cid-entrypoint', 'sid-entrypoint',
                         'old-allowances', 'library', 'executable'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('crun-wamr', mutation)

    def test_crun_wasmtime_binds_full_v23_engine_and_rejects_foreign_custody(self):
        from modules.benchmarks.wasm_memory import runtime
        self.assertIn('assert info.st_size==15371208', runtime.WASMTIME_PROCESS)
        self.assertIn('stream.read(15371208+1)', runtime.WASMTIME_PROCESS)
        self.assertIn('assert 0<info.st_size<=8*1024*1024', runtime.WAMR_PROCESS)
        self._bind_ten('crun-wasmtime')
        for mutation in ('cid-annotation', 'sid-annotation', 'cid-compat', 'sid-compat',
                         'competing-cid', 'competing-sid', 'cid-entrypoint', 'sid-entrypoint',
                         'old-allowances', 'library', 'executable', 'runtime-owner',
                         'runtime-artifact'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('crun-wasmtime', mutation)
        compile(runtime.WASMTIME_EXECUTABLE, '<wasmtime-executable-native>', 'exec')
        compile(runtime.WASMTIME_PROCESS, '<wasmtime-library-native>', 'exec')

    def test_crun_wasmer_binds_only_corrected_full435_engine_and_owned_patches(self):
        from modules.benchmarks.wasm_memory import runtime
        self.assertIn('assert info.st_size==42564312', runtime.WASMER_PROCESS)
        self.assertIn('stream.read(42564312+1)', runtime.WASMER_PROCESS)
        self.assertIn('assert 0<info.st_size<=8*1024*1024', runtime.WAMR_PROCESS)
        self._bind_ten('crun-wasmer')
        for mutation in ('cid-annotation', 'sid-annotation', 'cid-compat', 'sid-compat',
                         'competing-cid', 'competing-sid', 'cid-entrypoint', 'sid-entrypoint',
                         'old-allowances', 'library', 'executable', 'runtime-owner',
                         'runtime-artifact', 'runtime-env-patch', 'pause-image'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('crun-wasmer', mutation)
        compile(runtime.WASMER_EXECUTABLE, '<wasmer-executable-native>', 'exec')
        compile(runtime.WASMER_PROCESS, '<wasmer-library-native>', 'exec')

    def test_crun_wasmedge_binds_full014_soname_and_refuses_plugin_overrides(self):
        from modules.benchmarks.wasm_memory import runtime
        self.assertIn('assert info.st_size==85256016', runtime.WASMEDGE_PROCESS)
        self.assertIn('stream.read(85256016+1)', runtime.WASMEDGE_PROCESS)
        self.assertIn('/lib/libwasmedge.so.0', runtime.WASMEDGE_PROCESS)
        self._bind_ten('crun-wasmedge')
        for mutation in ('cid-annotation', 'sid-annotation', 'cid-compat', 'sid-compat',
                         'competing-cid', 'competing-sid', 'cid-entrypoint', 'sid-entrypoint',
                         'old-allowances', 'library', 'executable', 'runtime-owner',
                         'runtime-artifact', 'pause-image', 'plugin-oci', 'plugin-process'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('crun-wasmedge', mutation)
        compile(runtime.WASMEDGE_EXECUTABLE, '<wasmedge-executable-native>', 'exec')
        compile(runtime.WASMEDGE_PROCESS, '<wasmedge-library-native>', 'exec')

    def test_crun_python_requires_native_image_options_wrapper_and_both_tasks(self):
        from modules.benchmarks.wasm_memory import runtime, descriptor
        options = {**descriptor.OPTIONS, 'arm': 'crun-python',
                   'image_pins': {'worker': descriptor.IMAGE_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        archive = deepcopy(options)
        archive['image_pins']['worker']['source_ref'] = ('oci-archive:/private/python.oci.tar@'+
            descriptor.IMAGE_PIN['source_ref'].partition('@')[2])
        self.assertEqual(descriptor.resolve_options(archive, 'fixture', 'config'), archive)
        with self.assertRaises(ValueError):
            descriptor.resolve_options({**options, 'image_pins': {'worker': descriptor.WAMR_PIN}},
                                       'fixture', 'config')
        request = runtime.job('owned', {}, 'worker', 'pinned', arm='crun-python')
        self.assertNotIn('annotations', request['spec']['template']['metadata'])
        self.assertEqual(request['spec']['template']['spec']['runtimeClassName'], 'crun-python')
        self._bind_ten('crun-python')
        for mutation in ('competing-cid', 'competing-sid', 'cid-compat', 'sid-compat',
                         'cid-entrypoint', 'sid-entrypoint', 'pause-image', 'runtime-artifact',
                         'runtime-owner', 'python-options', 'pause-options', 'wrapper',
                         'executable',
                         'pause-boot', 'pause-task', 'task-overlap', 'native-route',
                         'python-cgroup', 'pause-cgroup'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('crun-python', mutation)

    def test_crun_python_exact_bounded_saved_options_refuse_extra_or_different_fields(self):
        from modules.benchmarks.wasm_memory import runtime
        wrapper = runtime.wamr.check_runtime.crun_spec('crun-python')['wrapper'].encode()
        expected = b'\x32'+bytes([len(wrapper)])+wrapper+b'\x48\x01'
        record = {'Runtime': {'Options': {'type_url': 'containerd.runc.v1.Options',
                                         'value': base64.b64encode(expected).decode()}}}
        runtime.check_crun_options(record, 'crun-python')
        for value in (base64.b64encode(expected+b'\x10\x01').decode(),
                      base64.b64encode(expected[:-1]+b'\x00').decode(), 'invalid!', 'x'*257):
            changed = deepcopy(record)
            changed['Runtime']['Options']['value'] = value
            with self.subTest(value=value[:20]), self.assertRaises(ValueError):
                runtime.check_crun_options(changed, 'crun-python')
        record['Runtime']['Options']['type_url'] = 'foreign.Options'
        with self.assertRaises(ValueError):
            runtime.check_crun_options(record, 'crun-python')

    def test_shim_bind_joins_both_task_sets_and_rejects_foreign_runtime_and_processes(self):
        for arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
            self._bind_ten(arm)
            for mutation in ('cid-compat', 'sid-compat', 'competing-cid', 'competing-sid',
                         'cid-entrypoint', 'sid-entrypoint', 'executable', 'runtime-name',
                         'pause-image', 'pause-task', 'pause-boot', 'task-overlap',
                         'shim-hash', 'runtime-owner', 'runtime-artifact', 'id-overlap',
                         'unrelated-shim', 'shim-start-ticks'):
                with self.subTest(arm=arm, mutation=mutation), self.assertRaises(ValueError):
                    self._bind_ten(arm, mutation)

    def test_native_runc_proof_requires_exact_shim_sid_process_and_boot(self):
        from modules.benchmarks.wasm_memory import runtime
        proof = {'boot_id': UID, 'runc': {'path': '/usr/bin/runc', 'sha256': 'a'*64,
            'version': 'runc version 1.1.12\n'}, 'containerd': {'pid': 100,
            'start_ticks': 10, 'executable': '/usr/bin/containerd', 'sha256': 'b'*64},
            'shims': {'c'*64: {'pid': 200, 'start_ticks': 20,
                'executable': '/usr/bin/containerd-shim-runc-v2', 'sha256': 'd'*64,
                'argv': ['/usr/bin/containerd-shim-runc-v2', '-namespace', 'k8s.io',
                         '-id', 'c'*64, '-address', '/run/containerd/containerd.sock']}}}
        runtime.check_runtime(proof, UID, {'c'*64})
        for field in ('boot', 'sid', 'runtime', 'hash'):
            changed = deepcopy(proof)
            if field == 'boot':
                changed['boot_id'] = 'other'
            elif field == 'sid':
                changed['shims']['c'*64]['argv'][4] = 'e'*64
            elif field == 'runtime':
                changed['shims']['c'*64]['executable'] = '/usr/bin/kata-shim'
            else:
                changed['runc']['sha256'] = 'bad'
            with self.subTest(field=field), self.assertRaises(ValueError):
                runtime.check_runtime(changed, UID, {'c'*64})
