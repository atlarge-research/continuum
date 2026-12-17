"""R12 dense startup scheduling, batch ownership, cleanup and completion."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel
# pylint: disable=too-many-public-methods
# Loop-local native fixture peers are consumed synchronously inside each subtest.
# pylint: disable=cell-var-from-loop
import base64
import hashlib
import io
import json
import shlex
import tempfile
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.wasm_memory_fixtures import (
    ADDON_ARMS, MAPPED_ARMS, PIN, REF, ROOT, SHIM_ARMS, UID, WasmRuntimeCase, job_reply,
    pod_reply, prepared, run_fixture,
)


class WasmDenseStartupTests(WasmRuntimeCase):
    def test_addon_startup400_admits_exact_stock_cohort(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        from modules.runtime_dispatch import software_action_groups
        from modules.software.kube_kata import metrics
        from modules.software.kube_kata import runtime as kube_kata

        for arm in ADDON_ARMS:
            with self.subTest(arm=arm):
                pin = descriptor.IMAGE_PIN if arm == 'crun-python' else descriptor.WAMR_PIN
                options = {**descriptor.OPTIONS, 'arm': arm, 'pods': 400,
                           'image_pins': {'worker': pin}}
                self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
                image = pin['source_ref']
                spec = runtime.job('owned', {}, 'worker', image, arm=arm, count=400)['spec']
                self.assertEqual((spec['completions'], spec['parallelism'], spec['backoffLimit'],
                                  spec['activeDeadlineSeconds']), (400, 400, 0, 300))
                container, = spec['template']['spec']['containers']
                shim = runtime.wamr.check_runtime.shim_spec(arm) if arm in SHIM_ARMS else None
                runtime_class = shim['class'] if shim else arm
                self.assertEqual(spec['template']['spec']['runtimeClassName'], runtime_class)
                if arm not in MAPPED_ARMS:
                    self.assertNotIn('annotations', spec['template']['metadata'])
                self.assertEqual(container['resources'], {'requests': {'cpu': '15m', 'memory': '200Mi'}})
                self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '60'}])
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    prepared(root, arm=arm)
                    case_path, software_path = root/'experiment.yaml', root/'software.yaml'
                    case_path_source = ROOT/f'projects/wasm-memory/r12-{arm}-pods400.yaml'
                    case = yaml.safe_load(case_path_source.read_bytes())
                    name = 'wamr' if arm == 'crun-wamr' else arm
                    if shim:
                        name = shim['handler']+'-shim'
                    self.assertEqual(case['use'], {'environment': 'wasm-r12-local',
                                                  'software': f'wasm-r12-{name}-local'})
                    self.assertEqual(case['benchmark']['config'], options)
                    if arm not in ('crun-wamr', 'crun-wasmtime'):
                        self.assertEqual(case['benchmark']['id'], f'r12-{arm}-startup400')
                        with self.assertRaises(ValueError):
                            descriptor.resolve_options({**options, 'pass': 'memory',
                                                        'sleep_time': 6000}, 'fixture', 'config')
                    case['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
                    case_path.write_text(yaml.safe_dump(case))
                    with self.assertRaisesRegex(ValueError, '500-Pod /22'):
                        load_benchmark_runtime(prepare_lock(resolve_experiment(case_path)), repo_root=ROOT)
                    software = yaml.safe_load(software_path.read_bytes())
                    software['software']['modules'][0]['config']['pod_capacity'] = {
                        'max_pods': 500, 'node_cidr_prefix': 22}
                    software_path.write_text(yaml.safe_dump(software))
                    lock = prepare_lock(resolve_experiment(case_path))
                    self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id, 'wasm_memory')
                    module, addon = lock.experiment.software
                    groups = software_action_groups(lock.experiment, lock.plan)
                    actions, = (entries for owner, entries in groups.items() if owner.id == module.id)
                    kube_kata.preflight(lock.experiment, lock.plan, module, actions)
                    private = replace(module, config={**module.config, 'resource_metrics': {
                        'kubelet_insecure_tls': True, metrics.R12_DENSE_400_OPTION: True}})
                    with self.assertRaisesRegex(ValueError, 'stock Metrics Server'):
                        runtime.planned_scope(replace(lock.experiment, software=(private, addon)),
                                              lock.plan)

    def test_addon_startup400_holds_cleanup_without_full_native_bindings(self):
        from modules.benchmarks.wasm_memory import runtime

        for arm in ADDON_ARMS:
            for bound in (0, 399, 400):
                with self.subTest(arm=arm, bound=bound), tempfile.TemporaryDirectory() as temporary:
                    run = replace(run_fixture(Path(temporary)), arm=arm, count=400, uid=UID)
                    self.assertEqual(run.native_command_limit, 640)
                    run.nodes = {2: {'boot_id': UID}}
                    self._cleanup_bindings(run, bound)
                    checked = []

                    def command(_guest, argv, *, payload=None):
                        if payload is None:
                            checked.append(argv[3])
                            return b'{"items":[]}' if argv[3] == 'pods' else b'{"containers":[]}'
                        request = json.loads(payload)
                        self.assertEqual(request['action'], 'gone')
                        checked.extend(row['pid'] for row in request['processes'])
                        return runtime.canonical_json({'boot_id': UID, 'absent': True, 'alive': []})

                    with (patch.object(run, 'get_job', return_value=None),
                          patch.object(run, 'pods', return_value=[]),
                          patch.object(run, 'command', side_effect=command),
                          patch.object(runtime.time, 'monotonic', return_value=100)):
                        if bound == 400:
                            run.cleanup_dense()
                            self.assertIn('cleanup.json', run.artifacts)
                        else:
                            with self.assertRaisesRegex(ValueError, 'process generations'):
                                run.cleanup_dense()
                            self.assertNotIn('cleanup.json', run.artifacts)
                    self.assertEqual(checked[:2], ['pods', 'ps'])
                    shim_pid = 2000 if arm in SHIM_ARMS else 3000
                    self.assertCountEqual(checked[2:], [
                        start+i for start in (1000, 2000, shim_pid) for i in range(bound)])
                    self.assertEqual(len(set(checked[2:])), (2 if arm in SHIM_ARMS else 3)*bound)
                    self.assertEqual(run.native_command_limit, 1024)
                    self.assertEqual(run.dense_cleanup_deadline, 340)

    def test_addon_startup400_preserves_failed_batch_hold(self):
        for arm in ADDON_ARMS:
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), arm=arm, count=400, uid=UID)
                partial = b'{"error_type":"FileNotFoundError","records":[{}]}'
                with (patch.object(run, 'command', return_value=partial),
                      self.assertRaisesRegex(ValueError, 'native batch incomplete')):
                    run.dense_bind([pod_reply(run, i) for i in range(9)])
                self.assertTrue(run.cleanup_rebind_incomplete)
                self.assertEqual(run.dense_batches, [])
                self.assertEqual(run.dense_starts, {})

    def test_mapped_startup400_joins_every_wave_and_current_task(self):
        from modules.benchmarks.wasm_memory import runtime

        for arm in MAPPED_ARMS:
            cached = arm in ('crun-wasmer', 'crun-wasmedge')
            for width in (1, 5, 8, 9, 24):
                with self.subTest(arm=arm, width=width):
                    observed = self._bind_ten(arm, dense=True, batch_size=width,
                                              realistic=True, cohort=400)
                    maps = (width+3)//4 if cached or width > 8 else 1
                    self.assertEqual(observed['records'], 7*width+3+maps)
                    self.assertLess(observed['decoded_bytes'], (3 if width > 8 else 1)*1024**2)
                    self.assertLess(observed['receipt_bytes'], runtime.DENSE_400_LIST_LIMIT
                                    if width > 8 else runtime.NATIVE_STREAM_LIMIT)
            for mutation in ('executable', 'library', 'raw-map-inode', 'pause-task', 'pause-boot',
                             'dense-extra', 'dense-error', 'runtime-owner', 'dense-route',
                             'missing-map', 'shift-map', 'task-overlap', 'short-digests',
                             'wrong-census', 'missing-task', 'stale-map', 'map-pid-type',
                             'map-ticks-type', 'app-attempt', 'sandbox-attempt',
                             'changed-request', 'truncated', 'duplicate-hold', 'wrong-hold',
                             'extra-arg', 'wrong-cwd', 'pause-arg', 'app-options', 'pause-options'):
                with self.subTest(arm=arm, mutation=mutation), self.assertRaises(ValueError):
                    self._bind_ten(arm, mutation, dense=True, batch_size=24, cohort=400)
            with self.subTest(arm=arm, width=8), self.assertRaisesRegex(ValueError, 'mapping'):
                self._bind_ten(arm, 'raw-map-inode', dense=True, batch_size=8, cohort=400)
            if cached:
                for fault in ('missing-map', 'shift-map', 'wrong-census', 'short-digests'):
                    with self.subTest(arm=arm, fault=fault), self.assertRaises(ValueError):
                        self._bind_ten(arm, fault, dense=True, batch_size=5, cohort=400)
        for arm, fault in (('crun-wasmer', 'runtime-env-patch'), ('crun-wasmedge', 'plugin-oci'),
                           ('crun-wasmedge', 'plugin-process')):
            with self.subTest(arm=arm, fault=fault), self.assertRaises(ValueError):
                self._bind_ten(arm, fault, dense=True, batch_size=9, cohort=400)

    def test_grouped_wasmtime_startup400_binds_oldest_first_and_preserves_partial_tail(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wasmtime', count=400)
            rows = [pod_reply(run, index) for index in reversed(range(31))]
            for index, row in enumerate(reversed(rows)):
                state = row['status']['containerStatuses'][0]['state']['running']
                state['startedAt'] = f'2026-12-15T14:00:{index:02d}Z'
            created = job_reply(run)
            batches = []

            def kube(*args, **_kwargs):
                return b'{"items":[]}' if args[0] == 'get' else json.dumps(created).encode()

            def bind(batch):
                batches.append([row['metadata']['name'] for row in batch])
                if len(batches) == 2:
                    raise ValueError('second native batch reached')

            with (patch.object(run, 'dense_capacity'),
                  patch.object(run, 'get_job', side_effect=[None, created]),
                  patch.object(run, 'kube', side_effect=kube),
                  patch.object(run, 'pods', return_value=rows),
                  patch.object(run, 'dense_bind', side_effect=bind),
                  self.assertRaisesRegex(ValueError, 'second native batch reached')):
                run.execute()
            names = [f'r12-pod-{index}' for index in range(31)]
            self.assertEqual(batches, [names[:24], names[24:]])

    def test_grouped_wasmtime_checks_generations_from_each_retained_proof_on_hold(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wasmtime', count=400, uid=UID)
            run.nodes = {2: {'boot_id': UID}}
            for size in (24, 8):
                keys = [f'{size}-{i}' for i in range(size)]
                proof = {'application_processes': {}, 'sandbox_processes': {},
                         'runtime': {'shims': {}}}
                for index, key in enumerate(keys):
                    proof['application_processes'][key] = {
                        'host_pid': 1000+index, 'start_ticks': size}
                    proof['sandbox_processes'][key] = {
                        'host_pid': 2000+index, 'start_ticks': size}
                    proof['runtime']['shims'][key] = {'pid': 3000+index, 'start_ticks': size}
                raw = runtime.canonical_json(proof)
                name = f'proof-{size}.json'
                run.save(name, raw)
                run.dense_batches.append({'pod_uids': keys, 'proof': {
                    'file': run.artifacts[name], 'sha256': hashlib.sha256(raw).hexdigest()}})
            gone = json.dumps({'boot_id': UID, 'absent': True, 'alive': []}).encode()
            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(run, 'command', side_effect=[
                      b'{"items":[]}', b'{"containers":[]}', gone, gone]) as command,
                  self.assertRaisesRegex(ValueError, 'process generations unverified')):
                run.cleanup_dense()
            grouped, regular = command.call_args_list[2:]
            for call, program, size in ((grouped, runtime.DENSE_GROUP_RUNTIME, 24),
                                        (regular, runtime.NATIVE, 8)):
                self.assertEqual(call.args[1][-1], program)
                payload = json.loads(call.kwargs['payload'])
                self.assertEqual(payload['action'], 'gone')
                self.assertEqual(len(payload['processes']), size*3)
                self.assertEqual({row['start_ticks'] for row in payload['processes']}, {size})
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_dense_native_startup_count_is_closed_without_widening_other_arms(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        options = {**descriptor.OPTIONS, 'pods': 100, 'image_pins': {'worker': PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        request = runtime.job('owned', {}, 'worker', REF, count=100)
        self.assertEqual(request['spec']['parallelism'], 100)
        self.assertEqual(request['spec']['completions'], 100)
        self.assertEqual(request['spec']['backoffLimit'], 0)
        self.assertEqual(request['spec']['template']['spec']['containers'][0]['resources'],
                         {'requests': {'cpu': '15m', 'memory': '200Mi'}})
        for change in ({'pods': 401}, {'pods': True}, {'pods': 100.0},
                       {'arm': 'shim-wasmedge', 'pods': 401,
                        'image_pins': {'worker': descriptor.WAMR_PIN}},
                       {'sleep_time': 6000}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')

    def test_python_startup400_requires_exact_stock_cohort(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        from modules.software.kube_kata import metrics

        options = {**descriptor.OPTIONS, 'pods': 400, 'image_pins': {'worker': PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        spec = runtime.job('owned', {}, 'worker', REF, count=400)['spec']
        self.assertEqual((spec['completions'], spec['parallelism'], spec['backoffLimit'],
                          spec['activeDeadlineSeconds']), (400, 400, 0, 300))
        container, = spec['template']['spec']['containers']
        self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '60'}])
        self.assertEqual(container['resources'], {'requests': {'cpu': '15m', 'memory': '200Mi'}})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            case_file = root/'experiment.yaml'
            case = yaml.safe_load((ROOT/'projects/wasm-memory/r12-runc-python-pods400.yaml')
                                  .read_bytes())
            self.assertEqual(case['benchmark']['config'], options)
            case['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            case_file.write_text(yaml.safe_dump(case))
            with self.assertRaisesRegex(ValueError, '500-Pod /22'):
                load_benchmark_runtime(prepare_lock(resolve_experiment(case_file)), repo_root=ROOT)
            software_file = root/'software.yaml'
            software = yaml.safe_load(software_file.read_bytes())
            software['software']['modules'][0]['config']['pod_capacity'] = {
                'max_pods': 500, 'node_cidr_prefix': 22}
            software_file.write_text(yaml.safe_dump(software))
            lock = prepare_lock(resolve_experiment(case_file))
            self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id, 'wasm_memory')
            module, = lock.experiment.software
            private = replace(module, config={**module.config, 'resource_metrics': {
                'kubelet_insecure_tls': True, metrics.R12_DENSE_400_OPTION: True}})
            with self.assertRaisesRegex(ValueError, 'stock Metrics Server'):
                runtime.planned_scope(replace(lock.experiment, software=(private,)), lock.plan)

    def test_grouped_python_400_validates_exact_runtime_and_task_replies(self):
        from modules.benchmarks.wasm_memory import runtime

        for width in (9, 24):
            measured = self._bind_ten('runc-python', dense=True, batch_size=width,
                                      realistic=True, cohort=400)
            self.assertEqual(measured['records'], 7*width+3)
            self.assertLess(measured['decoded_bytes'], 3*1024**2)
            self.assertLess(measured['receipt_bytes'], runtime.DENSE_400_LIST_LIMIT)
        for mutation in ('pause-task', 'dense-error', 'dense-extra', 'dense-route',
                         'task-overlap', 'short-digests', 'wrong-census'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('runc-python', mutation, dense=True, batch_size=24, cohort=400)

    def test_grouped_python_400_keeps_small_logs_and_ordinary_memory(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), count=400)
            rows = [pod_reply(run, i) for i in range(25)]
            self.assertFalse(run.scoped_startup_native)
            run.serial = 1
            reply = run.save('command-0001.stdout', b'{"records":[{}],"digest_reads":25}')
            with patch.object(run, 'command', return_value=reply) as command:
                for width, action, observer in (
                        (24, 'bind', runtime.DENSE_STARTUP_400_PYTHON_GROUP),
                        (8, 'bind', runtime.DENSE_STARTUP_400_TIMED_NATIVE),
                        (8, 'logs', runtime.DENSE_STARTUP_400_NATIVE)):
                    run.dense_capture(rows[:width], action)
                    self.assertEqual(command.call_args.args[1][-1], observer)
                    self.assertEqual(command.call_args.kwargs['timeout'], 35 if width > 8 else 20)
                with self.assertRaisesRegex(ValueError, 'outside selected scope'):
                    run.dense_capture(rows, 'bind')
                with self.assertRaisesRegex(ValueError, 'outside selected scope'):
                    run.dense_capture(rows[:9], 'logs')
                run.memory = True
                self.assertEqual(run.startup_bind_limit, 8)
                with self.assertRaisesRegex(ValueError, 'outside selected scope'):
                    run.dense_capture(rows[:9], 'bind')

    def test_python_startup400_prioritizes_oldest_and_retains_partial_summary_at_budget_edge(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), count=400)
            rows = [pod_reply(run, index) for index in range(10)]
            for index, row in enumerate(rows):
                row['status']['containerStatuses'][0]['state']['running']['startedAt'] = (
                    f'2026-11-30T14:00:{9-index:02d}Z')
            rows[7]['status']['containerStatuses'][0]['state']['running']['startedAt'] = (
                '2026-11-30T14:00:01+00:00')
            calls = []
            now = [100.0]
            created = job_reply(run)

            def kube(*args, **_kwargs):
                if args[0] == 'get':
                    return b'{"items":[]}'
                self.assertEqual(args[0], 'create')
                self.assertEqual(run.deadline, 400.0)
                now[0] += 20.0
                return json.dumps(created).encode()

            def bind(batch):
                self.assertEqual(run.deadline, 400.0)
                calls.append([row['metadata']['name'] for row in batch])
                # Cross the work budget without emulating a multi-megabyte native stream.
                run.native_bytes = run.native_byte_limit
                run.save('late-command.stdout', b'exhausted')

            run.native_byte_limit = 8*1024**2
            with (patch.object(run, 'dense_capacity'),
                  patch.object(run, 'get_job', side_effect=[None, created]),
                  patch.object(run, 'kube', side_effect=kube),
                  patch.object(run, 'pods', return_value=rows),
                  patch.object(run, 'dense_bind', side_effect=bind),
                  patch.object(runtime.time, 'monotonic', side_effect=lambda: now[0]),
                  self.assertRaisesRegex(ValueError, 'native receipt bound exceeded')):
                run.execute()
            expected = (9, 7, 8, 6, 5, 4, 3, 2, 1, 0)
            self.assertEqual(calls, [['r12-pod-'+str(index) for index in expected]])
            proof = json.loads((run.directory/'benchmark/dense-proofs.json').read_bytes())
            self.assertFalse(proof['complete'])
            self.assertEqual(proof['terminal_batches'], [])
            self.assertIn('dense-concurrency.json', run.artifacts)

    def test_wasmedge_startup100_prioritizes_oldest_before_forming_native_batches(self):
        for arm, expected in (('crun-wasmedge', list(range(11))),
                              ('shim-wasmedge', list(range(11))),
                              ('crun-wasmtime', list(reversed(range(11))))):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), arm=arm, count=100)
                rows = [pod_reply(run, index) for index in reversed(range(11))]
                for index, row in zip(reversed(range(11)), rows, strict=True):
                    state = row['status']['containerStatuses'][0]['state']['running']
                    state['startedAt'] = f'2026-11-30T14:00:{min(index, 7):02d}Z'
                created = job_reply(run)
                batches = []

                def kube(*args, **_kwargs):
                    return b'{"items":[]}' if args[0] == 'get' else json.dumps(created).encode()

                def bind(batch):
                    batches.append([row['metadata']['name'] for row in batch])
                    if len(batches) == 2:
                        raise ValueError('second native batch reached')

                with (patch.object(run, 'dense_capacity'),
                      patch.object(run, 'get_job', side_effect=[None, created]),
                      patch.object(run, 'kube', side_effect=kube),
                      patch.object(run, 'pods', return_value=rows),
                      patch.object(run, 'dense_bind', side_effect=bind),
                      self.assertRaisesRegex(ValueError, 'second native batch reached')):
                    run.execute()
                names = [f'r12-pod-{index}' for index in expected]
                self.assertEqual(batches, [names[:8], names[8:]])

    def test_dense_wamr_admission_exact_native_bindings_and_realistic_batch_bounds(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        options = {**descriptor.OPTIONS, 'arm': 'crun-wamr', 'pods': 100,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        request = runtime.job('owned', {}, 'worker', 'pinned', arm='crun-wamr', count=100)
        self.assertEqual(request['spec']['template']['spec']['runtimeClassName'], 'crun-wamr')
        self.assertEqual(request['spec']['template']['metadata']['annotations'],
                         {'module.wasm.image/variant': 'compat-smart'})
        for change in ({'pods': 401}, {'pods': True}, {'sleep_time': 6000}, {'pass': 'memory'},
                       {'arm': 'crun-python'},
                       {'arm': 'shim-wasmer', 'pods': 401},
                       {'image_pins': {'worker': PIN}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        measured = self._bind_ten('crun-wamr', dense=True, realistic=True)
        self.assertEqual(measured['records'], 60)
        self.assertLess(measured['decoded_bytes'], 1024*1024)
        self.assertLess(measured['receipt_bytes'], 2*1024*1024)
        self.assertLess(measured['artifact_bytes']*13, 32*1024*1024)
        short = self._bind_ten('crun-wamr', dense=True, batch_size=3)
        self.assertEqual(short['records'], 25)
        for mutation in ('dense-route', 'dense-raw', 'dense-extra', 'dense-error',
                         'cid-annotation', 'sid-annotation', 'cid-entrypoint', 'sid-entrypoint',
                         'competing-cid', 'competing-sid', 'pause-image', 'pause-boot',
                         'pause-task', 'pause-cgroup', 'python-cgroup', 'library', 'executable',
                         'runtime-owner', 'runtime-artifact'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('crun-wamr', mutation, dense=True)
        self.assertIn("len(q['processes'])==10", runtime.WAMR_PROCESS)
        self.assertIn("1<=len(q['processes'])<=8", runtime.DENSE_WAMR_PROCESS)
        for count in (0, 9):
            with self.subTest(count=count), patch('sys.stdin', io.StringIO(json.dumps({
                    'processes': {str(i): {} for i in range(count)}}))):
                with self.assertRaises(AssertionError):
                    exec(runtime.DENSE_WAMR_PROCESS, {})  # pylint: disable=exec-used

    def test_dense_child_saves_use_the_parent_native_budget_and_positional_reader(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wasmer', count=400)
            original = run.save
            # The offline memory reader substitutes a two-argument parent callback.
            def retain(role, raw):
                return original(role, raw)
            with (patch.object(run, 'dense_capture', return_value=(Mock(), set(), 0, {})),
                  patch.object(run, 'save', side_effect=retain),
                  patch.object(runtime._Run, 'bind')):
                child, _ = run.dense_binding([], 'dense-001.')
                child.save('proof', b'ab', stream_limit=2)
                for options in ({'producer': True}, {'stream_limit': 1}, {'stream_limit': 2.0},
                                {'stream_limit': runtime.NATIVE_STREAM_LIMIT+1}):
                    with self.subTest(options=options), self.assertRaises(ValueError):
                        child.save('extra', b'ab', **options)
                self.assertEqual(child.artifacts, {'proof': run.artifacts['dense-001.proof']})
                self.assertEqual((run.native_bytes, run.producer_bytes, child.native_bytes),
                                 (2, 0, 0))

    def test_scoped_startup100_uses_parent_controller_and_rejects_cross_batch_changes(self):
        from modules.benchmarks.wasm_memory import runtime
        for arm, mutation in ((arm, mutation)
                for arm in ('crun-wamr', 'crun-wasmedge', 'crun-wasmtime', 'crun-wasmer',
                            'shim-wasmtime')
                for mutation in (None, 'class', 'route', 'process', 'cid-as-sid', 'sid-as-cid',
                                 'start-changed', 'log-reused', 'uid')):
            with self.subTest(arm=arm, mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.arm, run.count, run.uid = arm, 100, UID
                state = {'batch': 0}
                def parent_command(guest, arguments, **_kwargs):
                    self.assertEqual(guest, run.controller)
                    self.assertIn('runtimeclass', arguments)
                    record = {'handler': run.arm, 'metadata': {'uid': UID}}
                    if state['batch'] == 1 and mutation == 'class':
                        record['metadata']['uid'] = 'changed'
                    return json.dumps(record).encode()
                def bind(child, rows, **_kwargs):
                    pod, = rows
                    index = state['batch']
                    uid = pod['metadata']['uid']
                    cid, sid = f'{index+1:064x}', f'{index+101:064x}'
                    if index and mutation == 'cid-as-sid':
                        sid = f'{1:064x}'
                    if index and mutation == 'sid-as-cid':
                        cid = f'{101:064x}'
                    child.cri = {uid: {'container_id': cid, 'sandbox_id': sid}}
                    route = {'runtimeType': 'same'}
                    if index == 1 and mutation == 'route':
                        route['runtimeType'] = 'changed'
                    shim = child.arm == 'shim-wasmtime'
                    child.proof = {'runtime_class': json.loads(child.kube(
                        'get', 'runtimeclass', child.arm, '-o', 'json')),
                        'loaded_configuration': {'config': {'containerd': route}},
                        'application_processes': {cid: {'host_pid': 1000+(
                            0 if mutation == 'process' else index), 'start_ticks': 1}},
                        'sandbox_processes': {sid: {'host_pid': 2000+index, 'start_ticks': 1}},
                        'runtime': {'containerd': {'pid': 1}, 'shims': {sid: {
                            'pid': (2000 if shim else 3000)+index, 'start_ticks': 1}}}}
                    if not shim:
                        child.proof['runtime']['runc'] = {'path': 'same'}
                    raw = (b'2026-11-25T00:00:00Z stdout F Hello, World!\n'
                           b'2026-11-25T00:00:00Z stdout F Sleeping for 60 seconds\n')
                    inode = 123 if mutation == 'log-reused' else index+123
                    child.startup_logs[uid] = (1, inode, hashlib.sha256(raw).hexdigest())
                    if index and mutation == 'start-changed':
                        raw = raw.replace(b'00Z stdout F Sleeping', b'01Z stdout F Sleeping')
                    child.save(uid+'.started.application.cri', raw)
                    child.save('runtime-proof.json', runtime.canonical_json(child.proof))
                    state['batch'] += 1
                worker = Mock(side_effect=AssertionError('controller read entered worker batch'))
                with patch.object(run, 'command', side_effect=parent_command) as controller, \
                        patch.object(run, 'dense_capture', return_value=(worker, set(), 0, {})), \
                        patch.object(runtime._Run, 'bind', autospec=True, side_effect=bind):
                    run.dense_bind([{'metadata': {'uid': 'first'}}])
                    if mutation == 'uid':
                        with self.assertRaisesRegex(ValueError, 'dense identity reused'):
                            run.dense_bind([{'metadata': {'uid': 'first'}}])
                        self.assertEqual(len(run.dense_batches), 1)
                        self.assertEqual(run.cri, {'first': {
                            'container_id': f'{1:064x}', 'sandbox_id': f'{101:064x}'}})
                    elif mutation:
                        with self.assertRaises(ValueError):
                            run.dense_bind([{'metadata': {'uid': 'second'}}])
                    else:
                        run.dense_bind([{'metadata': {'uid': 'second'}}])
                        self.assertEqual(len(run.dense_batches), 2)
                    self.assertEqual(controller.call_count, 2)
                    worker.assert_not_called()

    def test_crun_python_startup400_rejects_bad_route_receipts_and_unavailable_tasks(self):
        for size in (8, 24):
            for fault, detail in (
                ('missing-task', 'task missing'), ('extra-task', 'duplicate current'),
                ('bad-task', 'task row malformed'), ('wrong-pid', 'task PID differs'),
                ('stopped-task', 'task is not running'), ('pause-task', 'task is not running'),
            ):
                with self.subTest(size=size, fault=fault), \
                        self.assertRaisesRegex(ValueError, detail):
                    self._bind_ten('crun-python', fault, dense=True, batch_size=size, cohort=400)
        for fault in ('route-stale', 'route-reorder', 'route-truncated', 'route-failure',
                      'route-error', 'route-status', 'route-duplicate', 'route-missing',
                      'route-large', 'bad-digest', 'bad-version', 'bad-library'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._bind_ten('crun-python', fault, dense=True, batch_size=24, cohort=400)

    def test_shim_and_crun_python_startup400_bind_exact_tasks_and_routes(self):
        from modules.benchmarks.wasm_memory import runtime

        for arm in (*SHIM_ARMS, 'crun-python'):
            for width in (1, 8, 9, 17, 24):
                with self.subTest(arm=arm, width=width):
                    result = self._bind_ten(arm, dense=True, batch_size=width, cohort=400,
                                            realistic=True)
                    self.assertEqual(result['records'], 7*width+3)
                    self.assertLess(result['decoded_bytes'], (3 if width > 8 else 1)*1024**2)
                    self.assertLess(result['receipt_bytes'], runtime.DENSE_400_LIST_LIMIT
                                    if width > 8 else runtime.NATIVE_STREAM_LIMIT)
            shared = ('wrong-hold', 'duplicate-hold', 'extra-arg', 'wrong-cwd', 'pause-arg',
                      'app-options', 'pause-options', 'wrong-census', 'short-digests', 'truncated',
                      'missing-task', 'pause-task', 'competing-cid', 'runtime-owner',
                      'wrong-class', 'wrong-handler', 'app-attempt', 'sandbox-attempt',
                      'python-cgroup', 'app-namespace', 'log-reused')
            faults = (('wrapper', 'native-route', 'executable') if arm == 'crun-python' else
                      ('shim-truncated', 'missing-candidate', 'duplicate-candidate', 'swapped-sids',
                       'stale-candidate', 'wrong-shim', 'candidate-namespace', 'candidate-argv',
                       'foreign-exe', 'sandbox-namespace', 'app-cmdline', 'shim-cmdline',
                       'changed-argv', 'wrong-address', 'missing-address', 'extra-shim-arg',
                       'wrong-argv0'))
            for fault in (*shared, *faults):
                with self.subTest(arm=arm, fault=fault), self.assertRaises(ValueError):
                    self._bind_ten(arm, fault, dense=True, batch_size=17, cohort=400)

    def test_dense_native_batch_reuses_current_route_process_task_and_raw_validators(self):
        self._bind_ten('runc-python', dense=True)
        for mutation in ('dense-route', 'dense-raw', 'dense-extra', 'dense-error',
                         'pause-image', 'pause-boot', 'pause-task', 'python-cgroup',
                         'pause-cgroup', 'cid-entrypoint', 'competing-cid'):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self._bind_ten('runc-python', mutation, dense=True)

    def test_dense_native_collector_rejects_open_input_before_any_native_operation(self):
        from modules.benchmarks.wasm_memory import runtime
        for request in ({'action': 'bind', 'pods': [], 'argv': ['unsafe']},
                        {'action': 'other', 'pods': []},
                        {'action': 'bind', 'pods': [{'pod_uid': '../escape'}]}):
            with (self.subTest(request=request),
                  patch('sys.stdin', io.StringIO(json.dumps(request)))):
                with self.assertRaises(AssertionError):
                    exec(runtime.DENSE_NATIVE, {})  # pylint: disable=exec-used

    def test_dense_staggered_initial_union_and_early_unbound_or_replaced_attempts(self):
        from modules.benchmarks.wasm_memory import runtime
        for fault in (None, 'early', 'missing', 'added', 'replaced', 'binding', 'nested-cid'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.count = 100
                state = {'job': {}, 'poll': 0}
                def kube(*args, payload=None, **_kwargs):
                    if args[0] == 'create':
                        state['job'] = json.loads(payload)
                        state['job']['metadata']['uid'] = UID
                        return json.dumps(state['job']).encode()
                    if args[:2] == ('get', 'job'):
                        if not state['job']:
                            return b''
                        record = deepcopy(state['job'])
                        record['status'] = {'succeeded': (100 if len(run.cri) == 100 else
                            min(max(state['poll']-1, 0)*20, 100))}
                        return json.dumps(record).encode()
                    self.assertEqual(args[:2], ('get', 'pods'))
                    if not state['job']:
                        return b'{"items":[]}'
                    state['poll'] += 1
                    rows = []
                    for index in range(100):
                        phase = ('Succeeded' if index < (state['poll']-1)*20 else
                                 'Running' if index < state['poll']*20 else 'Pending')
                        if fault == 'early' and index == 0:
                            phase = 'Succeeded'
                        rows.append(pod_reply(run, index, phase=phase))
                    if fault == 'missing' and state['poll'] > 1:
                        rows.pop(0)
                    if fault == 'added':
                        rows.append(pod_reply(run, 101))
                    if fault == 'replaced' and state['poll'] > 1:
                        rows[0]['metadata']['uid'] = UID
                    if fault == 'nested-cid' and state['poll'] == 2:
                        status = rows[0]['status']['containerStatuses'][0]
                        status['state']['terminated']['containerID'] = 'containerd://'+'f'*64
                    return json.dumps({'items': rows}).encode()
                def bind(rows):
                    self.assertLessEqual(len(rows), 8)
                    if fault == 'binding':
                        raise ValueError('closed native batch failed')
                    for row in rows:
                        uid = row['metadata']['uid']
                        self.assertEqual(row['status']['phase'], 'Running')
                        cid = row['status']['containerStatuses'][0]['containerID'].removeprefix(
                            'containerd://')
                        run.cri[uid] = {'container_id': cid, 'sandbox_id': 's'+cid}
                        run.dense_starts[uid] = {'raw_sha256': 'captured'}
                    run.proof = {'kind': 'R12DenseStartupProofIndex', 'synthetic_test_only': True}
                def completed(rows):
                    self.assertTrue(all(row['metadata']['uid'] in run.cri for row in rows))
                with (patch.object(run, 'kube', side_effect=kube),
                      patch.object(run, 'dense_capacity'),
                      patch.object(run, 'dense_bind', side_effect=bind),
                      patch.object(run, 'dense_complete', side_effect=completed),
                      patch.object(runtime.time, 'sleep')):
                    if fault:
                        with self.assertRaises(ValueError):
                            run.execute()
                        self.assertNotIn('completed.json', run.artifacts)
                    else:
                        run.execute()
                        self.assertEqual(run.completed, 100)
                        self.assertEqual(len(run.cri), 100)
                        self.assertEqual(len(run.dense_starts), 100)
                        self.assertNotIn('loaded.json', run.artifacts)
                        observations = json.loads((run.directory/'benchmark/dense-concurrency.json')
                                                  .read_bytes())
                        self.assertEqual(observations['peak_observed_running'], 20)
                        self.assertFalse(observations['memory_window_qualified'])
                self.assertIn('dense-concurrency.json', run.artifacts)

    def test_dense_bound_sleep_retains_small_job_polls_with_realistic_pod_budget(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.count = 100
            state = {'created': False, 'jobs': 0, 'pods': 0, 'pod_bytes': 0}

            def field_tree(value):
                if isinstance(value, dict):
                    return {'f:'+key: field_tree(item) for key, item in value.items()}
                if isinstance(value, list):
                    return {'.': {}, **{str(index): field_tree(item)
                                       for index, item in enumerate(value)}}
                return {}

            def capture(argv, _payload, _timeout):
                args = shlex.split(argv[-1])[3:]
                if args[0] == 'create':
                    state['created'] = True
                    return 0, json.dumps(job_reply(run)).encode(), b''
                if args[:2] == ['get', 'job']:
                    if not state['created']:
                        return 0, b'', b''
                    state['jobs'] += 1
                    record = job_reply(run)
                    record['status'] = {'succeeded': 100 if state['jobs'] == 62 else 0}
                    return 0, json.dumps(record).encode(), b''
                self.assertEqual(args[:2], ['get', 'pods'])
                if not state['created']:
                    return 0, b'{"items":[]}', b''
                state['pods'] += 1
                phase = 'Running' if state['pods'] == 1 else 'Succeeded'
                rows = [pod_reply(run, index, phase=phase) for index in range(100)]
                for row in rows:
                    row['apiVersion'], row['kind'] = 'v1', 'Pod'
                    row['metadata'].update({'namespace': 'default', 'resourceVersion': '123456',
                        'creationTimestamp': '2026-11-24T00:00:00Z', 'generateName': run.name+'-'})
                    row['status'].update({'hostIP': '192.0.2.2', 'podIP': '10.244.0.2',
                        'startTime': '2026-11-24T00:00:00Z', 'conditions': [
                            {'type': name, 'status': 'True',
                             'lastTransitionTime': '2026-11-24T00:00:00Z'}
                            for name in ('Initialized', 'Ready', 'ContainersReady',
                                         'PodScheduled')]})
                    row['metadata']['managedFields'] = [
                        {'manager': manager, 'operation': 'Update', 'apiVersion': 'v1',
                         'time': '2026-11-24T00:00:00Z', 'fieldsType': 'FieldsV1',
                         'fieldsV1': field_tree({section: row[section]})}
                        for manager, section in (('kube-controller-manager', 'spec'),
                                                 ('kubelet', 'status'))]
                raw = json.dumps({'apiVersion': 'v1', 'kind': 'PodList', 'items': rows},
                                 indent=2).encode()
                state['pod_bytes'] = max(state['pod_bytes'], len(raw))
                return 0, raw, b''

            def bind(rows):
                for row in rows:
                    run.cri[row['metadata']['uid']] = {'container_id': row['status'][
                        'containerStatuses'][0]['containerID'].removeprefix('containerd://')}
                run.proof = {'kind': 'R12DenseStartupProofIndex'}

            sleeps = []
            with (patch.object(runtime.execution, 'capture', side_effect=capture),
                  patch.object(run, 'dense_capacity'),
                  patch.object(run, 'dense_bind', side_effect=bind),
                  patch.object(run, 'dense_complete'),
                  patch.object(runtime.time, 'sleep', side_effect=sleeps.append)):
                run.execute()
            self.assertEqual(state['jobs'], 62)
            self.assertEqual(state['pods'], 2)
            self.assertEqual(len(sleeps), 61)
            self.assertGreater(state['pod_bytes']*60, 32*1024*1024)
            # The ordinary hold's actual API receipts leave 24 MiB for native batches,
            # proofs and other admission/cleanup receipts; this does not widen any cap.
            self.assertLess(run.native_bytes+24*1024*1024, 32*1024*1024)
            self.assertLess(run.serial+26, 512)
            observations = json.loads((run.directory/'benchmark/dense-concurrency.json')
                                      .read_bytes())
            self.assertEqual(len(observations['snapshots']), 2)
            self.assertEqual(run.completed, 100)

    def test_dense_failed_condition_is_fatal_without_failed_counter_even_at_success(self):
        for failed in (None, 0):
            for succeeded in (0, 100):
                with self.subTest(failed=failed, succeeded=succeeded), \
                        tempfile.TemporaryDirectory() as temporary:
                    run = run_fixture(Path(temporary))
                    run.count = 100
                    record = job_reply(run)
                    record['status'] = {'succeeded': succeeded,
                        'conditions': [{'type': 'Failed', 'status': 'True'}]}
                    if failed is not None:
                        record['status']['failed'] = failed
                    pods, complete = Mock(), Mock()
                    with (patch.object(run, 'dense_capacity'),
                          patch.object(run, 'get_job', side_effect=[None, record]),
                          patch.object(run, 'kube', side_effect=[b'{"items":[]}',
                              json.dumps(job_reply(run)).encode()]),
                          patch.object(run, 'pods', pods),
                          patch.object(run, 'dense_complete', complete)):
                        with self.assertRaisesRegex(ValueError, 'Job disappeared/failed'):
                            run.execute()
                    pods.assert_not_called()
                    complete.assert_not_called()
                    self.assertNotIn('completed.json', run.artifacts)

    def test_dense_completion_requires_exact_retained_start_identity_and_zero_exit(self):
        start = b'2026-11-23T12:00:00.000000001Z stdout F Hello, World!\n'
        log = (start+b'2026-11-23T12:00:00.000000002Z stdout F Sleeping for 60 seconds\n'
               b'2026-11-23T12:01:00Z stdout F Goodbye, World!\n')
        for arm, count, fault in (
                (arm, count, fault) for arm in ('runc-python', *ADDON_ARMS)
                for count in (100, 400)
                for fault in (None, 'start', 'boot', 'hash', 'cid', 'nested-cid',
                              'no-terminal-id', 'mixed', 'exit', 'sleep-frame', 'stderr',
                              'inode', 'device', 'bytes-type', 'goodbye')):
            with (self.subTest(arm=arm, count=count, fault=fault),
                  tempfile.TemporaryDirectory() as temporary):
                run = run_fixture(Path(temporary))
                run.arm, run.count, run.uid = arm, count, UID
                run.nodes = {2: {'boot_id': UID, 'node_uid': UID}}
                pod = pod_reply(run, phase='Succeeded')
                uid = pod['metadata']['uid']
                cid = pod['status']['containerStatuses'][0]['containerID']
                run.cri[uid] = {'container_id': cid.removeprefix('containerd://')}
                run.dense_starts[uid] = {'raw_sha256': hashlib.sha256(
                    start.rstrip(b'\n')).hexdigest()}
                prefix = b''.join(log.splitlines(keepends=True)[:2])
                run.startup_logs[uid] = (10, 20, hashlib.sha256(prefix).hexdigest())
                if fault == 'cid':
                    run.cri[uid]['container_id'] = 'f'*64
                terminal = pod['status']['containerStatuses'][0]['state']['terminated']
                if fault == 'nested-cid':
                    terminal['containerID'] = 'containerd://'+'f'*64
                if fault == 'no-terminal-id':
                    del terminal['containerID']
                if fault == 'mixed':
                    pod['status']['containerStatuses'][0]['state']['running'] = {}
                if fault == 'exit':
                    terminal['exitCode'] = False
                wasm = arm not in ('runc-python', 'crun-python')
                wasm_log = log.replace(b'Goodbye, World!', b'Goodbye, World! #WASM-RUST')
                consumed = set()
                def command(_guest, _argv, *, payload):
                    consumed.add(0)
                    request = json.loads(payload)
                    raw = wasm_log if wasm != (fault == 'goodbye') else log
                    if fault == 'start':
                        raw = raw.replace(b'000000001Z', b'000000003Z')
                    if fault == 'sleep-frame':
                        raw = raw.replace(b'000000002Z', b'000000003Z')
                    if fault == 'stderr':
                        raw = raw.replace(b'stdout F Goodbye', b'stderr F Goodbye')
                    return json.dumps({'path': request['path'], 'boot_id':
                        'foreign' if fault == 'boot' else UID,
                        'device': 11 if fault == 'device' else 10,
                        'inode': 21 if fault == 'inode' else 20,
                        'bytes': float(len(raw)) if fault == 'bytes-type' else len(raw),
                        'sha256': 'f'*64 if fault == 'hash' else hashlib.sha256(raw).hexdigest(),
                        'data': base64.b64encode(raw).decode()}).encode()
                native = {'file': 'benchmark/command-0001.stdout', 'sha256': 'a'*64}
                with patch.object(run, 'dense_capture', return_value=(command, consumed, 1, native)):
                    if fault:
                        with self.assertRaises(ValueError):
                            run.dense_complete([pod])
                    else:
                        result = run.dense_complete([pod])
                        role = uid+'.completed.application.cri'
                        self.assertIn(role, run.artifacts)
                        if count == 400:
                            self.assertEqual(result, {'native': native, 'logs': {uid: {
                                'file': run.artifacts[role],
                                'sha256': hashlib.sha256(wasm_log if wasm else log).hexdigest(),
                            }}})
                        else:
                            self.assertIsNone(result)

    @staticmethod
    def _cleanup_bindings(run, bound, *, corrupt=False):
        from modules.benchmarks.wasm_memory import runtime
        run.pod_uids = {'pod-'+str(i): 'uid-'+str(i) for i in range(run.count)}
        width = 24 if run.count == 400 else 8
        for offset in range(0, bound, width):
            proof = {'application_processes': {}, 'sandbox_processes': {},
                     'runtime': {'shims': {}}}
            for index in range(offset, min(offset+width, bound)):
                cid, sid = f'{index+1:064x}', f'{index+run.count+1:064x}'
                uid = 'uid-'+str(index)
                run.cri[uid] = {'container_id': cid, 'sandbox_id': sid}
                proof['application_processes'][cid] = {'host_pid': 1000+index,
                                                       'start_ticks': index+1}
                proof['sandbox_processes'][sid] = {'host_pid': 2000+index,
                                                  'start_ticks': index+1}
                shim_pid = (2000 if run.arm.startswith('shim-') else 3000)+index
                proof['runtime']['shims'][sid] = {'pid': shim_pid, 'start_ticks': index+1}
            raw = runtime.canonical_json(proof)
            name = 'proof-'+str(offset)+'.json'
            run.save(name, raw)
            run.dense_batches.append({'proof': {'file': run.artifacts[name],
                'sha256': 'f'*64 if corrupt else hashlib.sha256(raw).hexdigest()}})
        return width

    def test_dense_crun_startup_late_containers_and_incomplete_binding_hold_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        for arm, bound in ((a, n) for a in sorted(runtime.DENSE_STARTUP_100_ARMS)
                           for n in (0, 99, 100)):
            with (self.subTest(arm=arm, bound=bound),
                  tempfile.TemporaryDirectory() as temporary):
                run = run_fixture(Path(temporary))
                run.arm, run.count, run.uid, run.attempted = arm, 100, UID, True
                run.nodes = {2: {'boot_id': UID}}
                self._cleanup_bindings(run, bound)
                if not bound:
                    with patch.object(run, 'dense_binding', side_effect=ValueError('bad batch')):
                        with self.assertRaisesRegex(ValueError, 'bad batch'):
                            run.dense_bind([])
                containers = [{'id': 'late', 'labels': {'io.kubernetes.pod.namespace': 'default',
                    'io.kubernetes.pod.name': run.name+'-a123b'}}]
                observed = []
                def command(_guest, argv, *, payload=None):
                    if argv == ('sudo', '-n', 'crictl', 'pods', '-o', 'json'):
                        observed.append('sandboxes')
                        rows = [{'id': 'late', 'metadata': {'namespace': 'default',
                                                           'name': run.name+'-a123b'}}]
                        return runtime.canonical_json({'items': rows if len(observed) == 1 else []})
                    if argv == ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json'):
                        observed.append('containers')
                        return runtime.canonical_json({'containers':
                            containers if observed.count('containers') == 1 else []})
                    request = json.loads(payload)
                    self.assertLessEqual(len(request['processes']), 24)
                    self.assertEqual(request['action'], 'gone')
                    observed.append('processes')
                    return runtime.canonical_json({'boot_id': UID, 'absent': True, 'alive': []})
                with (patch.object(run, 'get_job', return_value=None),
                      patch.object(run, 'pods', return_value=[]),
                      patch.object(run, 'command', side_effect=command),
                      patch.object(runtime.time, 'sleep') as sleep):
                    if bound < 100:
                        with self.assertRaisesRegex(ValueError, 'process generations unverified'):
                            run.cleanup_dense()
                        self.assertNotIn('cleanup.json', run.artifacts)
                    else:
                        run.cleanup_dense()
                        result = json.loads((run.directory/'benchmark/cleanup.json').read_bytes())
                        self.assertIn('containers', result['native_absence'])
                        self.assertEqual(len(result['native_absence']['processes']), 13)
                    polls = ['sandboxes', 'sandboxes', 'containers', 'sandboxes', 'containers']
                    self.assertEqual(observed, polls+['processes']*(13 if bound else 0))
                    self.assertEqual(sleep.call_args_list[0].args,
                                     (1 if arm.endswith('wasmedge') else .5,))

    def test_dense_cleanup_uses_exact_job_precondition_and_bounded_proof_batches(self):
        from modules.benchmarks.wasm_memory import runtime
        for count, fault in ((100, None), (100, 'boot'), (100, 'proof'), (400, None)):
            with (self.subTest(count=count, fault=fault),
                  tempfile.TemporaryDirectory() as temporary):
                run = run_fixture(Path(temporary))
                run.count, run.uid, run.attempted = count, UID, True
                run.nodes = {2: {'boot_id': UID}}
                width = self._cleanup_bindings(run, 100, corrupt=fault == 'proof')
                deletes, checked = [], []
                def kube(*args, payload=None, **_kwargs):
                    deletes.append((args, json.loads(payload)))
                    return json.dumps(job_reply(run)).encode()
                def command(_guest, _argv, *, payload=None):
                    if _argv == ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json'):
                        self.assertEqual(count, 400)
                        return b'{"containers":[{"id":"unrelated","labels":{"io.kubernetes.pod.uid":"foreign"}}]}'
                    if payload is None:
                        return b'{"items":[{"id":"unrelated","metadata":{"uid":"foreign"}}]}'
                    request = json.loads(payload)
                    self.assertEqual(request['action'], 'gone')
                    size = len(request['processes'])
                    self.assertLessEqual(size, width*3)
                    self.assertEqual(_argv[-1], runtime.DENSE_GROUP_RUNTIME if size > 24
                                     else runtime.NATIVE)
                    checked.extend(row['pid'] for row in request['processes'])
                    return json.dumps({'boot_id': 'foreign' if fault == 'boot' else UID,
                                       'absent': True, 'alive': []}).encode()
                with (patch.object(run, 'get_job', side_effect=[{'metadata': {'uid': UID}}, None]),
                      patch.object(run, 'pods', return_value=[]),
                      patch.object(run, 'kube', side_effect=kube),
                      patch.object(run, 'command', side_effect=command)):
                    if fault:
                        with self.assertRaises(ValueError):
                            run.cleanup()
                        self.assertNotIn('cleanup.json', run.artifacts)
                    else:
                        run.cleanup()
                        self.assertEqual(set(checked), set(range(1000, 1100)) |
                                         set(range(2000, 2100)) | set(range(3000, 3100)))
                        if count == 400:
                            cleanup = json.loads(
                                (run.directory/'benchmark/cleanup.json').read_bytes())
                            self.assertEqual(cleanup['captured_process_pods'], 100)
                            self.assertEqual(cleanup['unverified_process_pods'], 300)
                            self.assertIn('containers', cleanup['native_absence'])
                self.assertEqual(deletes[0][1]['preconditions']['uid'], UID)
