"""R12 dense memory capacity, producer budgets and retained membership."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel
# pylint: disable=too-many-public-methods
# Loop-local native fixture peers are consumed synchronously inside each subtest.
# pylint: disable=cell-var-from-loop
import base64
import hashlib
import json
import tempfile
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit.wasm_memory_fixtures import (
    ADDON_ARMS, PIN, REF, ROOT, UID, WasmRuntimeCase, binding_fixture, job_reply,
    prepared, run_fixture,
)


class WasmDenseMemoryTests(WasmRuntimeCase):
    def test_stock_mapped_hundred_memory_uses_exact_handler_and_full_paired_batches(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        for arm in ('crun-wasmtime', 'crun-wasmer', 'crun-wasmedge'):
            with self.subTest(arm=arm):
                self.assertEqual(descriptor.memory_densities(arm), (10, 100, 400))
                request = runtime.job('owned', {}, 'worker', REF, arm=arm, count=100, memory=True)
                self.assertEqual(request['spec']['activeDeadlineSeconds'], 480)
                pod = request['spec']['template']['spec']
                self.assertEqual(pod['runtimeClassName'], arm)
                worker, = pod['containers']
                self.assertEqual(worker['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
                self.assertNotIn('resources', worker)
                for width in (8, 4):
                    metrics = self._bind_ten(arm, dense=True, batch_size=width, memory=True,
                                             realistic=True)
                    expected = 4+7*width+int(arm == 'crun-wasmedge' and width == 8)
                    self.assertEqual(metrics['records'], expected)
                    self.assertLess(metrics['decoded_bytes'], 1024**2)
                    self.assertLess(metrics['receipt_bytes'], runtime.NATIVE_STREAM_LIMIT)
            for fault in ('wrong-kind', 'deleting-class', 'cri-started', 'cri-handler',
                          'info-handler', 'raw-map-inode', 'app-options', 'pause-options',
                          'short-hold', 'wrong-cwd', 'stale-map', 'log-moved'):
                with self.subTest(arm=arm, fault=fault), self.assertRaises(ValueError):
                    self._bind_ten(arm, fault, dense=True, memory=True, batch_size=4)

    def test_dense_stock_cleanup_stays_within_process_sweep_and_time_limits(self):
        from modules.benchmarks.wasm_memory import runtime

        cases = ((100, 'last-pid'), (100, 'container'), (100, 'stuck'),
                 (400, 'alternate'), (400, 'container'), (400, 'stuck'))
        for count, blocker in cases:
            with self.subTest(count=count, blocker=blocker), tempfile.TemporaryDirectory() as temp:
                run = binding_fixture(Path(temp), 'crun-wasmtime', count, True)
                self._cleanup_bindings(run, count)
                if blocker == 'alternate':
                    raw = run._read(run.dense_batches[0]['proof']['file'])
                    changed = run.cleanup_rebind = json.loads(raw)
                    first = next(iter(changed['application_processes'].values()))
                    first['start_ticks'] += 1
                    run.save('changed.json', runtime.canonical_json(changed))
                    run.cleanup_rebind_artifact = run.artifacts['changed.json']
                # Dense 400 has its own cleanup reserve. At 100 allow 48 post-sample calls.
                run.serial = run.native_command_limit - (192 if count == 100 else 0)
                duration = 120 if count == 100 else 240
                interval = 12 if count == 100 else 60
                final = duration-interval
                latency = 1 if blocker == 'stuck' else 0
                now, polls, batches = 0, [], []

                def advance(seconds):
                    nonlocal now
                    now += seconds

                def capture(_guest, argv, payload, _timeout, **_transport):
                    if argv[3:5] == ('get', 'job'):
                        polls.append(now)
                        return 0, b'', b''
                    if argv[3] == 'pods' or argv[3:5] == ('get', 'pods'):
                        return 0, b'{"items":[]}', b''
                    if argv[3] == 'ps':
                        retained = blocker == 'container' and now < final
                        rows = [{'id': run.cri['uid-0']['container_id']}] if retained else []
                        return 0, json.dumps({'containers': rows}).encode(), b''
                    tasks = json.loads(payload)['processes']
                    pid = tasks[-1]['pid']
                    batches.append(pid)
                    held = pid == 2999+count and (blocker == 'stuck' or now < final)
                    if blocker == 'alternate':
                        held = tasks[0] == {'pid': 1000, 'start_ticks': 2} and now < final
                    return 0, json.dumps({'boot_id': UID, 'absent': not held,
                                          'alive': [pid] if held else []}).encode(), b''

                with (patch.object(runtime.time, 'monotonic', side_effect=lambda: now),
                      patch.object(run, '_delete_job', side_effect=lambda **_: advance(latency)),
                      patch.object(run, '_pause', side_effect=advance),
                      patch.object(run, '_capture', side_effect=capture)):
                    if blocker == 'stuck':
                        with self.assertRaisesRegex(TimeoutError, 'cleanup is unverified'):
                            run.cleanup_dense()
                        self.assertEqual(now, duration)
                        self.assertNotIn('cleanup.json', run.artifacts)
                    else:
                        run.cleanup_dense()
                        self.assertIn('cleanup.json', run.artifacts)
                self.assertEqual(polls, list(range(latency, duration, interval)))
                per_poll = len(run.dense_batches) + int(blocker == 'alternate')
                rounds = 1 if blocker == 'container' else len(polls)
                self.assertEqual(len(batches), per_poll*rounds)
                self.assertLess(run.serial, run.native_command_limit)

    def test_wamr_hundred_memory_keeps_the_bounded_dense_stock_contract(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        options = {**descriptor.MEMORY_OPTIONS, 'arm': 'crun-wamr', 'pods': 100,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        request = runtime.job('owned', {}, 'worker', REF, arm='crun-wamr', count=100, memory=True)
        self.assertEqual(request['spec']['parallelism'], 100)
        self.assertEqual(request['spec']['activeDeadlineSeconds'], 480)
        self.assertEqual(request['spec']['template']['spec']['runtimeClassName'], 'crun-wamr')
        worker, = request['spec']['template']['spec']['containers']
        self.assertEqual(worker['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        self.assertNotIn('resources', worker)
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', count=100, memory=True)
            self.assertTrue(run.dense_memory)
            self.assertFalse(run.dense_400)
        observed = self._bind_ten('crun-wamr', dense=True, memory=True, realistic=True)
        self.assertLessEqual(observed['records'], 64)
        self.assertLess(observed['decoded_bytes'], 1024**2)

    def test_hundred_pod_controls_share_the_private_window_and_reserve(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            for arm in ('runc-python', *ADDON_ARMS):
                for private in (False, True):
                    with self.subTest(arm=arm, private=private):
                        dense = replace(run, count=100, arm=arm, memory=True,
                                        dense_producer=private)
                        self.assertEqual(dense.memory_sample_contract('baseline'), (80, 16))
                        duration, cap = dense.memory_sample_contract('loaded')
                        self.assertEqual((duration, cap), (160, 19))
                        reserve = dense.dense_recheck_seconds + dense.dense_close_reserve()
                        self.assertEqual(dense.dense_recheck_seconds, 150)
                        self.assertGreaterEqual(runtime.DENSE_MEMORY_JOB_SECONDS-duration-reserve,
                                                120)
                        with patch.object(dense, '_wait_cleanup') as pause:
                            dense._pause_cleanup(.5)
                            pause.assert_called_once_with(12)

    def test_held_dense_producer_can_stop_before_writing_either_prefix(self):
        from modules.benchmarks.wasm_memory import metrics_producer, replay

        capture = metrics_producer.DenseCapture(SimpleNamespace(producer_serial=0), None, {})
        capture.errors.append(capture._hold('before', ValueError('capture unavailable')))
        summary = capture.receipt()
        roles = {metrics_producer.DENSE_ROLE: {'path': 'benchmark/'+metrics_producer.DENSE_ROLE,
                                                'size': len(json.dumps(summary))}}
        inputs = SimpleNamespace(result={'artifacts': roles}, count=100, dense_400=False,
                                 document=lambda *_: summary)
        self.assertEqual(replay._producer_roles(inputs, 2), set(roles))
        for key in ('producer-commands.jsonl', 'producer-command-0001.stderr'):
            roles[key] = {'path': 'benchmark/'+key, 'size': 1}
        self.assertEqual(replay._producer_roles(inputs, 2), set(roles))
        for key in ('producer-command-0000.stdin', 'producer-command-0017.stdout',
                    'command-0001.stdin', 'producer-command-0002.other'):
            with self.subTest(role=key), patch.dict(roles, {key: {'path': 'benchmark/'+key,
                                                                 'size': 1}}):
                self.assertNotIn(key, replay._producer_roles(inputs, 2))
        for invalid in ({'errors': []}, {'scientific_qualified': True},
                        {'prefix_limit': metrics_producer.DENSE_400_PREFIX_LIMIT}):
            with patch.dict(summary, invalid), self.assertRaises(ValueError):
                replay._producer_roles(inputs, 2)
        for invalid in ({'size': metrics_producer.DENSE_BYTE_LIMIT},
                        {'path': 'benchmark/command-0001.stderr'}):
            with patch.dict(roles['producer-command-0001.stderr'], invalid), self.assertRaises(
                    ValueError):
                replay._producer_roles(inputs, 2)

    def test_dense_native_memory_uses_exact_capacity_hold_and_extended_job(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        options = {**descriptor.MEMORY_OPTIONS, 'pods': 100,
                   'image_pins': {'worker': PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        request = runtime.job('owned', {}, 'worker', REF, count=100, memory=True)
        self.assertEqual(request['spec']['activeDeadlineSeconds'], 480)
        self.assertEqual(request['spec']['completions'], 100)
        container, = request['spec']['template']['spec']['containers']
        self.assertNotIn('resources', container)
        self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        self.assertEqual(runtime.job('owned', {}, 'worker', REF, memory=True)
                         ['spec']['activeDeadlineSeconds'], 300)
        for changes in ({'pods': 401}, {'arm': 'crun-python', 'pods': 399}, {'sleep_time': 60}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **changes}, 'fixture', 'config')

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            path = root/'experiment.yaml'
            experiment = yaml.safe_load(path.read_bytes())
            experiment['benchmark']['config'] = options
            path.write_text(yaml.safe_dump(experiment))
            with self.assertRaisesRegex(ValueError, 'requires the 500-Pod /22 cohort'):
                load_benchmark_runtime(prepare_lock(resolve_experiment(path)), repo_root=ROOT)
            software_path = root/'software.yaml'
            software = yaml.safe_load(software_path.read_bytes())
            software['software']['modules'][0]['config']['pod_capacity'] = {
                'max_pods': 500, 'node_cidr_prefix': 22}
            software_path.write_text(yaml.safe_dump(software))
            self.assertEqual(load_benchmark_runtime(
                prepare_lock(resolve_experiment(path)), repo_root=ROOT).procedure_id, 'wasm_memory')

    def test_python_memory_admits_400_with_stock_or_exact_private_metrics(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        from modules.software.kube_kata import metrics

        memory = {**descriptor.MEMORY_OPTIONS, 'pods': 400, 'image_pins': {'worker': PIN}}
        self.assertEqual(descriptor.resolve_options(memory, 'fixture', 'config'), memory)
        spec = runtime.job('owned', {}, 'worker', REF, count=400, memory=True)['spec']
        self.assertEqual((spec['completions'], spec['parallelism'], spec['backoffLimit']),
                         (400, 400, 0))
        self.assertEqual(spec['activeDeadlineSeconds'], 900)
        container, = spec['template']['spec']['containers']
        self.assertNotIn('resources', container)
        self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        with self.assertRaises(ValueError):
            runtime.job('owned', {}, 'worker', REF, arm='shim-wasmer', count=400, memory=True)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            case_path, software_path = root/'experiment.yaml', root/'software.yaml'
            case = yaml.safe_load(case_path.read_bytes())
            case['benchmark']['config'] = memory
            case_path.write_text(yaml.safe_dump(case))
            software = yaml.safe_load(software_path.read_bytes())
            config = software['software']['modules'][0]['config']
            config['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
            software_path.write_text(yaml.safe_dump(software))
            admitted = prepare_lock(resolve_experiment(case_path))
            self.assertEqual(load_benchmark_runtime(admitted, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            module, = admitted.experiment.software
            private_module = replace(module, config={**module.config, 'resource_metrics': {
                'kubelet_insecure_tls': True, 'r04_selection_capture': True}})
            with self.assertRaisesRegex(ValueError, 'stock Metrics Server or exact private'):
                runtime.planned_scope(replace(admitted.experiment, software=(private_module,)),
                                      admitted.plan)
            config['resource_metrics'][metrics.R12_DENSE_400_OPTION] = True
            software_path.write_text(yaml.safe_dump(software))
            with self.assertRaisesRegex(ValueError, 'pinned Metrics Server'):
                resolve_experiment(case_path)
            config['image_pins']['metrics-server'] = {
                'source_ref': 'oci-archive:/tmp/private-400.oci.tar@'
                              +metrics.R12_DENSE_400_CAPTURE_LEAF,
                'config_digest': metrics.R12_DENSE_400_CAPTURE_CONFIG}
            software_path.write_text(yaml.safe_dump(software))
            private = prepare_lock(resolve_experiment(case_path))
            self.assertEqual(load_benchmark_runtime(private, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            self.assertTrue(load_software_runtimes(
                private.experiment, private.plan, repo_root=ROOT))
            case['benchmark']['config']['pods'] = 100
            case_path.write_text(yaml.safe_dump(case))
            wrong = prepare_lock(resolve_experiment(case_path))
            with self.assertRaisesRegex(ValueError, 'requires the 400-Pod'):
                load_software_runtimes(wrong.experiment, wrong.plan, repo_root=ROOT)
            case['benchmark']['config']['pods'] = 400
            case_path.write_text(yaml.safe_dump(case))
            config['pod_capacity']['max_pods'] = 499
            software_path.write_text(yaml.safe_dump(software))
            with self.assertRaises(ValueError):
                load_benchmark_runtime(prepare_lock(resolve_experiment(case_path)), repo_root=ROOT)

    def test_wamr_four_hundred_memory_keeps_stock_scope_and_cleanup_reserves(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        options = {**descriptor.MEMORY_OPTIONS, 'arm': 'crun-wamr', 'pods': 400,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        request = runtime.job('owned', {}, 'worker', REF, arm='crun-wamr', count=400, memory=True)
        spec = request['spec']
        self.assertEqual((spec['completions'], spec['parallelism'], spec['activeDeadlineSeconds']),
                         (400, 400, 900))
        self.assertEqual(spec['template']['spec']['runtimeClassName'], 'crun-wamr')
        container, = spec['template']['spec']['containers']
        self.assertNotIn('resources', container)
        self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', count=400, memory=True)
            self.assertTrue(run.dense_400)
            for private, margin in ((False, 350), (True, 330)):
                run.dense_producer = private
                self.assertEqual(run.memory_sample_contract('loaded'), (160, 19))
                reserve = 160 + run.dense_recheck_seconds + run.dense_close_reserve()
                self.assertEqual(spec['activeDeadlineSeconds']-reserve, margin)
            self.assertEqual(run.native_command_limit, 640)
            run.dense_cleanup_started = True
            self.assertEqual(run.native_command_limit, 1024)

    def test_wamr_four_hundred_cleanup_detects_known_or_late_runtime_containers(self):
        from modules.benchmarks.wasm_memory import runtime

        name = 'r12-'+'f'*32
        unrelated = {'id': 'plain', 'podSandboxId': 'unrelated', 'labels': {}}
        scoped = {'id': 'different', 'podSandboxId': 'other', 'labels': {
            'io.kubernetes.pod.name': name+'-abcde', 'io.kubernetes.pod.namespace': 'default'}}
        for row in (scoped, {**unrelated, 'id': 'known-app'},
                    {**unrelated, 'podSandboxId': 'known-sid'}):
            self.assertTrue(runtime.dense_owned_containers(
                [unrelated, row], name, {'uid'}, {'known-sid'}, {'known-app'}))
        self.assertFalse(runtime.dense_owned_containers(
            [unrelated, {**scoped, 'labels': {**scoped['labels'],
              'io.kubernetes.pod.namespace': 'foreign'}}], name, set(), set(), set()))

    def test_hundred_memory_cleanup_retries_share_one_deadline(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            base = run_fixture(Path(temporary))
            for arm in ('runc-python', 'shim-wasmer'):
                run = replace(base, arm=arm, count=100, memory=True, uid=UID)
                with (self.subTest(arm=arm), patch.object(runtime.time, 'monotonic') as clock,
                      patch.object(run, '_delete_job', side_effect=TimeoutError('delete')) as call):
                    for now in (10, 129, 130):
                        clock.return_value = now
                        with self.assertRaisesRegex(TimeoutError,
                                                    'delete' if now < 130 else 'deadline'):
                            run.cleanup_dense(require_delete=True)
                        self.assertEqual(run.deadline, 130)
                    self.assertEqual(call.call_count, 2)

    def test_wamr_four_hundred_does_not_reset_cleanup_deadline_on_retry(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', count=400,
                          memory=True, uid=UID)
            with patch.object(run, 'get_job', side_effect=TimeoutError('first check failed')):
                with patch.object(runtime.time, 'monotonic', return_value=10):
                    with self.assertRaises(TimeoutError):
                        run.cleanup_dense()
                first = run.dense_cleanup_deadline
                with patch.object(runtime.time, 'monotonic', return_value=200):
                    with self.assertRaises(TimeoutError):
                        run.cleanup_dense()
            self.assertEqual(first, 250)
            self.assertEqual(run.deadline, first)

    def test_wamr_four_hundred_alternate_proof_keeps_exact_json_with_native_node_ids(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', count=400, memory=True)
            proof = {'nodes': {2: {'boot_id': UID}}, 'pods': {}}
            path = run.directory/'alternate.json'
            raw = runtime.canonical_json(proof)
            path.write_bytes(raw)
            run.cleanup_rebind, run.cleanup_rebind_artifact = proof, path.name
            run.serial = 51
            self.assertEqual(run.dense_alternate_absence(), {
                'file': path.name, 'sha256': hashlib.sha256(raw).hexdigest(),
                'receipt': 'command-0051'})
            path.write_bytes(raw+b'\n')
            with self.assertRaisesRegex(ValueError, 'proof changed'):
                run.dense_alternate_absence()

    def test_private_wamr_producer_requires_matching_memory(self):
        from modules.benchmarks.wasm_memory import metrics_producer
        from modules.software.kube_kata import metrics

        ten = (10, 'r12_selection_capture', metrics.CAPTURE_LEAF, metrics.CAPTURE_CONFIG)
        hundred = (100, metrics_producer.DENSE_OPTION, metrics.R12_DENSE_CAPTURE_LEAF,
                   metrics.R12_DENSE_CAPTURE_CONFIG)
        four_hundred = (400, metrics.R12_DENSE_400_OPTION, metrics.R12_DENSE_400_CAPTURE_LEAF,
                        metrics.R12_DENSE_400_CAPTURE_CONFIG)
        for count, option, leaf, digest in (ten, hundred, four_hundred):
            with self.subTest(pods=count), tempfile.TemporaryDirectory() as temporary:
                self._check_wamr_capture(Path(temporary), count, option, leaf, digest=digest)

    def _check_wamr_capture(self, root, count, option, leaf, *, digest):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        from modules.runtime_dispatch import software_action_groups
        from modules.software.kube_kata import metrics, runtime as kube_kata

        prepared(root, arm='crun-wamr')
        case_path, software_path = root/'experiment.yaml', root/'software.yaml'
        env_path = root/'environment.yaml'
        environment = yaml.safe_load(env_path.read_bytes())
        environment['provider']['config']['registry_port'] = 15300
        env_path.write_text(yaml.safe_dump(environment))
        case = yaml.safe_load(case_path.read_bytes())
        options = {**descriptor.MEMORY_OPTIONS, 'arm': 'crun-wamr', 'pods': count,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        case['benchmark']['config'] = options
        software = yaml.safe_load(software_path.read_bytes())
        config = software['software']['modules'][0]['config']
        if count > 10:
            config['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
        config['resource_metrics'][option] = True
        config['image_pins']['metrics-server'] = {
            'source_ref': f'oci-archive:/tmp/private-{count}.oci.tar@'+leaf,
            'config_digest': digest}

        def lock():
            case_path.write_text(yaml.safe_dump(case))
            software_path.write_text(yaml.safe_dump(software))
            return prepare_lock(resolve_experiment(case_path))

        current = lock()
        groups = software_action_groups(current.experiment, current.plan)
        module, _ = current.experiment.software
        actions, = (entries for owner, entries in groups.items() if owner.id == module.id)
        kube_kata.preflight(current.experiment, current.plan, module, actions)
        self.assertEqual(load_benchmark_runtime(current, repo_root=ROOT).procedure_id,
                         'wasm_memory')
        self._check_wamr_replay(current, option, leaf)
        with patch.dict(config['image_pins']['metrics-server'], config_digest=metrics.CONFIG):
            with self.assertRaisesRegex(ValueError, 'pinned Metrics'):
                lock()
        if count > 10:
            with patch.dict(config):
                config.pop('pod_capacity')
                with self.assertRaisesRegex(ValueError, '500-Pod /22'):
                    load_benchmark_runtime(lock(), repo_root=ROOT)
        with patch.dict(options, {'pass': 'startup', 'sleep_time': 60}):
            with self.assertRaisesRegex(ValueError, 'stock|capture'):
                load_benchmark_runtime(lock(), repo_root=ROOT)
        options['pods'] = 400 if count == 100 else 100
        wrong = lock()
        with self.assertRaisesRegex(ValueError, 'requires the .* R12 memory'):
            load_software_runtimes(wrong.experiment, wrong.plan, repo_root=ROOT)
        with self.assertRaisesRegex(ValueError, 'stock Metrics Server or exact private'):
            runtime.planned_scope(wrong.experiment, wrong.plan)

    def _check_wamr_replay(self, current, option, leaf):
        from modules.benchmarks.wasm_memory import descriptor, producer_replay, replay

        options = current.experiment.benchmark.config
        count = options['pods']
        provider = current.experiment.provider.config
        port = provider['registry_port']
        binding = SimpleNamespace(arm='crun-wamr', count=count, nodes={1: {}, 2: {}},
            controller=SimpleNamespace(ip='192.168.190.2'),
            worker=SimpleNamespace(ip='192.168.190.3'))
        invocation = {'kind': 'ContinuumInvocation', 'registry_port': port,
                      'workspace': provider['base_path'],
                      'reserved_ips': ['192.168.190.2', '192.168.190.3']}
        trust = b'192.168.190.2 ssh-ed25519 key\n192.168.190.3 ssh-ed25519 key\n'
        raw = current.serialized
        result = {'resolved_inputs': {k: options[k] for k in descriptor.OPTIONS},
                  'lock_sha256': 'sha256:'+hashlib.sha256(raw).hexdigest()}
        inputs = SimpleNamespace(count=count, result=result, private_400=count == 400,
            document=lambda role, *_: json.loads(raw) if role == 'experiment.lock' else invocation,
            read=lambda role, *_: raw if role == 'experiment.lock' else trust)
        self.assertEqual(replay._resolve(inputs, True)[-2:], ('software.module:wamr', True))
        reference, capture = producer_replay._scope(inputs, binding)
        self.assertEqual(reference, f'127.0.0.1:{port}/metrics-server@'+leaf)
        self.assertTrue(capture[option])
        binding.count = 400 if count == 100 else 100
        with self.assertRaisesRegex(ValueError, 'private producer absent'):
            producer_replay._scope(inputs, binding)
        inputs.private_400 = not inputs.private_400
        with self.assertRaisesRegex(ValueError, 'capacity/metrics'):
            replay._resolve(inputs, True)

    def test_stock_400_hint_and_owned_podlist_have_distinct_bounds(self):
        from modules.benchmarks.wasm_memory import dense_memory_replay, runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), count=400, memory=True, uid=UID)
            created = job_reply(run)
            created['spec']['selector'] = {'matchLabels': {
                'batch.kubernetes.io/controller-uid': UID}}
            names = ''.join(f'pod/{run.name}-{number:05}\n' for number in range(400)).encode()
            with (patch.object(run, 'memory_job') as liveness,
                  patch.object(run, 'kube', side_effect=[names[:0], names]) as query,
                  patch.object(runtime.time, 'sleep')):
                run.wait_dense_400(created, 100)
            self.assertEqual(liveness.call_count, 2)
            self.assertEqual(query.call_args.args[4:], ('--field-selector=status.phase=Running',
                                                        '-o', 'name'))
            self.assertIn(f'batch.kubernetes.io/controller-uid={UID}', query.call_args.args[3])
            self.assertEqual(run.pod_uids, {})
            with self.assertRaisesRegex(ValueError, 'Running list differs'):
                run.dense_400_running_names(b'pod/another-job\n')
            created['spec']['selector']['matchLabels'].clear()
            with self.assertRaisesRegex(ValueError, 'Job selector differs'):
                run.dense_400_running_args(created)
            with patch.object(runtime.execution, 'capture',
                              return_value=(0, b'body', b'')) as capture:
                run.command(run.controller, dense_memory_replay._pod_args(run))
                self.assertEqual(capture.call_args.kwargs['stdout_limit'],
                                 runtime.DENSE_400_LIST_LIMIT)
                run.kube('get', '--raw', runtime.memory_clock.METRICS_PODS)
                self.assertEqual(capture.call_args.kwargs['stdout_limit'],
                                 runtime.DENSE_400_METRICS_LIMIT)
                run.command(run.controller, ('read', 'unscoped'))
                self.assertNotIn('stdout_limit', capture.call_args.kwargs)
                run.serial = runtime.DENSE_400_COMMANDS-runtime.DENSE_400_CLEANUP_COMMANDS
                with self.assertRaisesRegex(ValueError, 'command count'):
                    run.command(run.worker, ('read',))
                run.dense_cleanup_started = True
                run.command(run.worker, ('read',))

    def test_stock_400_headroom_refuses_shortages_and_missing_cgroup_ancestors(self):
        from modules.benchmarks.wasm_memory import dense_capacity

        observed = self._worker_headroom()
        paths = observed['paths']
        dense_capacity.validate(observed, 400)
        with self.assertRaisesRegex(ValueError, 'Linux task slots'):
            dense_capacity.validate({**observed, 'task_limit': observed['task_current'] + 1600},
                                    400, tasks_per_pod=16)
        for field in ('disk', 'inode', 'cgroup', 'tasks', 'ancestor'):
            candidate = deepcopy(observed)
            if field == 'disk':
                candidate['filesystems'][dense_capacity.FILESYSTEMS[0]]['bytes'] = 1
            elif field == 'inode':
                candidate['filesystems'][dense_capacity.FILESYSTEMS[1]]['inodes'] = 600
            elif field == 'cgroup':
                candidate['groups'][paths[0]]['max'] = '1200'
            elif field == 'tasks':
                candidate['task_limit'] = 1800
            else:
                del candidate['groups']['/system.slice']
            with self.subTest(field=field), self.assertRaises(ValueError):
                dense_capacity.validate(candidate, 400)

    def test_stock_400_full_task_census_fits_one_eight_pod_native_batch(self):
        from modules.benchmarks.wasm_memory import runtime

        for arm in ('runc-python', *ADDON_ARMS):
            if arm == 'shim-wasmer':
                continue
            with self.subTest(arm=arm):
                observed = self._bind_ten(arm, dense=True, realistic=True, cohort=400,
                                          memory=True)
                records = 59+int(arm in runtime.MAPPED_CRUN_ARMS)+int(arm == 'crun-wasmedge')
                self.assertEqual(observed['records'], records)
                self.assertLess(observed['decoded_bytes'], 1024**2)
                self.assertLess(observed['receipt_bytes'], runtime.NATIVE_STREAM_LIMIT)
                self.assertLess(50 * observed['artifact_bytes'],
                                runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES)

    def test_dense_memory_rechecks_the_original_stdout_frames_and_file(self):
        for arm in ('runc-python', 'crun-wamr', 'shim-wasmer'):
            self._bind_ten(arm, dense=True, memory=True, batch_size=2)
            for mutation, error in (
                ('log-reused', 'duplicate startup log'),
                ('log-stderr', 'CRI frames'),
                ('log-moved', 'log file or prefix'),
                ('log-replaced', 'log file or prefix'),
                ('log-restamped', 'log file or prefix'),
            ):
                with self.subTest(arm=arm, mutation=mutation), self.assertRaisesRegex(
                        ValueError, error):
                    self._bind_ten(arm, mutation, dense=True, memory=True, batch_size=2)

    def test_dense_memory_checks_displaced_processes_and_late_sandboxes(self):
        from modules.benchmarks.wasm_memory import runtime
        for count in (100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'runc-python', count, True)
                self._cleanup_bindings(run, count)
                first = run.dense_batches[0]
                proof = json.loads(run._read(first['proof']['file']))
                proof['pods'] = {uid: deepcopy(run.cri[uid]) for uid in first['pod_uids']}
                row = proof['pods']['uid-0']
                for bindings, kind, value in (
                        (proof['application_processes'], 'container_id', 'b'*64),
                        (proof['sandbox_processes'], 'sandbox_id', 'f'*64),
                        (proof['runtime']['shims'], 'sandbox_id', 'f'*64)):
                    bindings[value] = {**bindings.pop(row[kind]), 'start_ticks': 9999}
                row.update(container_id='b'*64, sandbox_id='f'*64)
                name = 'after.runtime-proof.json'
                run.save(name, runtime.canonical_json(proof))
                other = SimpleNamespace(proof=proof, artifacts={name: run.artifacts[name]})
                with (patch.object(run, 'dense_binding', return_value=(other, {})),
                      self.assertRaisesRegex(ValueError, 'binding changed')):
                    run.dense_memory_rebind([{'metadata': {'uid': uid}} for uid in run.cri])
                self.assertEqual(run.cleanup_rebind, proof)
                gone = runtime.canonical_json({'boot_id': UID, 'absent': True, 'alive': []})
                late = {'uid': 'new-uid', 'namespace': 'default', 'name': run.name+'-abc12'}
                sandboxes = [[{'id': 'f'*64}], [{'id': 'a'*64, 'metadata': late}],
                             [{'id': 'd'*64, 'metadata': {**late, 'namespace': 'other'}}]]
                with (patch.object(run, 'get_job', return_value=None),
                      patch.object(run, 'pods', return_value=[]),
                      patch.object(run, '_worker_sandboxes', side_effect=sandboxes),
                      patch.object(run, '_active_containers', return_value=False) as inventory,
                      patch.object(run, '_pause') as delay,
                      patch.object(run, '_capture', return_value=(0, gone, b''))):
                    run.cleanup_dense()
                    self.assertEqual(delay.call_count, 2)
                    self.assertEqual(inventory.call_count, int(count == 100))
                self.assertEqual(run.serial, len(run.dense_batches)+1)
                last = f'command-{run.serial:04d}'
                def pids(key):
                    raw = run._read(run.artifacts[key+'.stdin'])
                    return {p['pid']: p['start_ticks'] for p in json.loads(raw)['processes']}
                self.assertEqual(pids('command-0001')[1000], 1)
                self.assertEqual(pids(last)[1000], 9999)
                cleanup = json.loads(run._read(run.artifacts['cleanup.json']))
                self.assertIn('f'*64, cleanup['sandbox_ids'])
                if count == 400:
                    self.assertEqual(cleanup['native_absence']['alternate']['receipt'], last)

    def test_partial_dense_memory_keeps_known_process_checks_and_holds_cleanup(self):
        for arm in ('runc-python', 'crun-wamr'):
            for count, bound in ((100, 0), (100, 99), (400, 399)):
                with (self.subTest(arm=arm, count=count, bound=bound),
                      tempfile.TemporaryDirectory() as temporary):
                    run = binding_fixture(Path(temporary), arm, count, True)
                    self._cleanup_bindings(run, bound)
                    seen = []
                    def absent(body, **_kwargs):
                        seen.extend(p['pid'] for p in json.loads(body)['processes'])
                        return True
                    with (patch.object(run, 'get_job', return_value=None),
                          patch.object(run, 'pods', return_value=[]),
                          patch.object(run, '_worker_sandboxes', return_value=[]),
                          patch.object(run, '_active_containers', return_value=False),
                          patch.object(run, '_processes_gone', side_effect=absent),
                          self.assertRaisesRegex(ValueError, 'process generations')):
                        run.cleanup_dense()
                    self.assertNotIn('cleanup.json', run.artifacts)
                    self.assertCountEqual(seen, [base+i for base in (1000, 2000, 3000)
                                                for i in range(bound)])

    def test_dense_memory_incomplete_rebind_stays_unverified_during_recovery(self):
        for fault in ('missing', 'interrupted'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'runc-python', 100, True)
                self._cleanup_bindings(run, run.count)
                rows = [{'metadata': {'uid': uid}} for uid in run.cri]
                if fault == 'missing':
                    rows.pop()
                with (patch.object(run, 'dense_binding', side_effect=ValueError),
                      self.assertRaises(ValueError)):
                    run.dense_memory_rebind(rows)
                self.assertTrue(run.cleanup_rebind_incomplete)
                with (patch.object(run, 'get_job', return_value=None),
                      patch.object(run, 'pods', return_value=[]),
                      patch.object(run, '_worker_sandboxes', return_value=[]),
                      patch.object(run, '_active_containers', return_value=False),
                      patch.object(run, '_processes_gone', return_value=True) as verify):
                    for _ in range(2):
                        with self.assertRaisesRegex(ValueError, 'process generations'):
                            run.cleanup_dense()
                    self.assertEqual(verify.call_count, 2*len(run.dense_batches))
                self.assertNotIn('cleanup.json', run.artifacts)

    def test_dense_memory_rebind_preserves_initial_cleanup_and_rejects_changed_task(self):
        from input.configuration.runtime_receipt import canonical_json
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.memory, run.count = True, 100
            rows = [{'metadata': {'uid': UID}}]
            run.cri = {UID: {'container_id': 'a'*64}}
            before = {'application_processes': {'a'*64: {'host_pid': 90, 'start_ticks': 77}},
                      'nodes': {2: {'boot_id': UID}}}
            file = 'benchmark/dense-001.runtime-proof.json'
            raw = canonical_json(before)
            (run.directory/file).write_bytes(raw)
            initial = {'pod_uids': [UID], 'proof': {'file': file,
                        'sha256': hashlib.sha256(raw).hexdigest()}}
            run.dense_batches = [initial]
            after_path = 'benchmark/dense-after-001.after.runtime-proof.json'
            (run.directory/after_path).write_bytes(raw)
            observed = SimpleNamespace(proof=deepcopy(before),
                artifacts={'after.runtime-proof.json': after_path})
            with patch.object(run, 'dense_binding',
                              return_value=(observed, {'file': 'native-after'})) as capture:
                repeated = run.dense_memory_rebind(rows)
                capture.assert_called_once_with(rows, 'dense-after-001.', after=True)
                self.assertEqual(repeated[0]['proof']['sha256'], initial['proof']['sha256'])
                self.assertEqual(run.dense_batches, [initial])
                self.assertIsNone(run.cleanup_rebind)
                self.assertFalse(run.cleanup_rebind_incomplete)
                observed.proof['application_processes']['a'*64]['start_ticks'] = 78
                (run.directory/after_path).write_bytes(canonical_json(observed.proof))
                with self.assertRaisesRegex(ValueError, 'native container or process binding'):
                    run.dense_memory_rebind(rows)
                self.assertEqual(run.dense_batches, [initial])
                self.assertEqual(run.cleanup_rebind, observed.proof)
                self.assertFalse(run.cleanup_rebind_incomplete)

    def test_private_producer_requires_complete_growing_same_process_prefixes(self):
        from modules.benchmarks.wasm_memory import metrics_producer

        body = b'{"ordinal":1}\n'
        frame = {'boot_id': UID, 'pid': 8, 'start_ticks': 3, 'writer_fd': 7,
                 'device': 21, 'inode': 12, 'prefix_bytes': len(body),
                 'size_after': len(body)+4, 'sha256': hashlib.sha256(body).hexdigest(),
                 'raw_ns': [100, 111], 'realtime_ns': [200, 211]}
        raw = json.dumps(frame).encode()+b'\n'+body
        self.assertEqual(metrics_producer.decode_prefix(raw, UID, 8), (frame, body))
        for invalid in (raw[:-1], raw.replace(b'"ordinal":1', b'"ordinal":2'),
                        raw.replace(UID.encode(), b'a'*36)):
            with self.subTest(raw=invalid), self.assertRaises(ValueError):
                metrics_producer.decode_prefix(invalid, UID, 8)
        before = metrics_producer.Snapshot({'producer': UID}, {'command': 'one'}, body)
        after = metrics_producer.Snapshot({'producer': UID}, {'command': 'two'},
                                          body+b'{"ordinal":2}\n')
        self.assertEqual(metrics_producer.reconcile(before, after)['after']['command'], 'two')
        for invalid in (before, replace(after, identity={'producer': 'replacement'}),
                        replace(after, body=b'{"ordinal":3}\n'+after.body)):
            with self.subTest(snapshot=invalid), self.assertRaises(ValueError):
                metrics_producer.reconcile(before, invalid)

    def test_private_producer_reads_use_an_independent_command_and_artifact_budget(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.native_bytes = runtime.NATIVE_BYTE_LIMIT
            run.serial = runtime.NATIVE_COMMAND_LIMIT
            with patch.object(runtime.execution, 'capture', return_value=(0, b'body', b'')):
                self.assertEqual(run.command(run.worker, ('read',), producer=True), b'body')
                with self.assertRaisesRegex(ValueError, 'command count'):
                    run.command(run.worker, ('read',))
            self.assertEqual(run.native_bytes, runtime.NATIVE_BYTE_LIMIT)
            self.assertEqual(run.serial, runtime.NATIVE_COMMAND_LIMIT)
            receipts = run.directory/'benchmark'
            self.assertFalse((receipts/'commands.jsonl').exists())
            self.assertEqual(json.loads((receipts/'producer-commands.jsonl').read_bytes()),
                {'receipt': 'producer-command-0001', 'vm_id': 2, 'argv': ['read'],
                 'returncode': 0})
            self.assertEqual((receipts/'producer-command-0001.stdout').read_bytes(), b'body')
            timeout = runtime.execution.CaptureFailure(TimeoutError('scoped timeout'),
                                                       b'partial', b'')
            with patch.object(runtime.execution, 'capture', side_effect=timeout), \
                    self.assertRaises(runtime.execution.CaptureFailure):
                run.command(run.worker, ('read',), producer=True)
            line = (receipts/'producer-commands.jsonl').read_bytes().splitlines()[1]
            self.assertEqual(json.loads(line),
                {'receipt': 'producer-command-0002', 'vm_id': 2, 'argv': ['read'],
                 'returncode': None, 'capture_failure': 'scoped timeout'})
            self.assertEqual((receipts/'producer-command-0002.stdout').read_bytes(), b'partial')

    def test_dense_producer_holds_partial_capture_and_keeps_the_exact_prefix_budget(self):
        from modules.benchmarks.wasm_memory import metrics_producer
        run = SimpleNamespace(producer_serial=0)
        producer = {'vm_id': 2, 'boot_id': UID}
        before = metrics_producer.Snapshot(producer, {'owner_boot_id': UID,
                    'owner_raw_ns': [10, 11], 'raw_ns': [20, 21]}, b'{"ordinal":1}\n')
        after = metrics_producer.Snapshot(producer, {'owner_boot_id': UID,
                    'owner_raw_ns': [30, 31], 'raw_ns': [40, 41]}, before.body+b'{}\n')
        for observations, expected in (((before, after), 'captured'),
                                       ((ValueError('limit'), after), 'held'),
                                       ((before, replace(after, identity={})), 'held')):
            with self.subTest(outcome=expected), patch.object(
                    metrics_producer, 'capture', side_effect=observations) as mounted:
                capture = metrics_producer.DenseCapture(run, REF, {})
                capture.observe('before')
                capture.observe('after')
                receipt = capture.receipt()
                self.assertEqual(receipt['capture_status'], expected)
                self.assertFalse(receipt['scientific_qualified'])
                self.assertEqual(mounted.call_count, 2)
                self.assertEqual(mounted.call_args.kwargs,
                                 {'prefix_limit': metrics_producer.DENSE_PREFIX_LIMIT})

    def test_dense_producer_larger_stdout_is_exactly_one_transport_and_summary_is_reserved(self):
        from modules.benchmarks.wasm_memory import metrics_producer, runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.dense_producer = True
            named = metrics_producer.PREFIX_COMMAND
            saved = b'x'*(runtime.NATIVE_STREAM_LIMIT+1)
            limit = metrics_producer.DENSE_PREFIX_LIMIT+4097
            with patch.object(runtime.execution, 'capture', return_value=(0, saved, b'')) as call:
                self.assertEqual(run.command(run.worker, named, payload=b'{}', producer=True),
                                 saved)
                self.assertEqual(call.call_args.kwargs, {
                    'stream_limit': runtime.NATIVE_STREAM_LIMIT, 'stdout_limit': limit})
                with self.assertRaisesRegex(ValueError, 'native receipt bound'):
                    run.command(run.worker, ('other',), producer=True)
                self.assertEqual(call.call_args.kwargs, {
                    'stream_limit': runtime.NATIVE_STREAM_LIMIT})
            self.assertEqual(run.dense_close_reserve(), runtime.DENSE_MEMORY_PHASE_CLOSE_SECONDS+20)
            run.producer_bytes = metrics_producer.DENSE_BYTE_LIMIT-metrics_producer.DENSE_RESERVE
            with self.assertRaisesRegex(ValueError, 'producer receipt bound'):
                run.save('overflow.json', b'{}', producer=True)
            run.save(metrics_producer.DENSE_ROLE, b'{"capture_status":"held"}', producer=True)
            self.assertIn(metrics_producer.DENSE_ROLE, run.artifacts)

    def test_private_400_prefix_bounds_preserve_the_ordinary_native_budget(self):
        from modules.benchmarks.wasm_memory import metrics_producer, replay, runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), count=400, memory=True, dense_producer=True)
            named = metrics_producer.PREFIX_COMMAND
            ordinary = runtime.NATIVE_STREAM_LIMIT
            wide = metrics_producer.DENSE_400_PREFIX_LIMIT + 4097
            self.assertEqual(run.memory_sample_contract('loaded'), (160, 19))
            self.assertEqual(replace(run, dense_producer=False).memory_sample_contract('loaded'),
                             (160, 19))
            with patch.object(runtime.execution, 'capture', return_value=(0, b'body', b'')) as call:
                run.command(run.worker, named, payload=b'{}', producer=True)
                self.assertEqual(call.call_args.kwargs, {'stream_limit': ordinary,
                                                         'stdout_limit': wide})
                run.command(run.controller, named, payload=b'{}', producer=True)
                self.assertEqual(call.call_args.kwargs, {'stream_limit': ordinary})
            role = 'producer-command-0001.stdout'
            ledger = [{'receipt': 'producer-command-0001', 'argv': list(named),
                       'vm_id': run.worker.vm_id, 'returncode': None}]
            result = {'artifacts': {role: {'size': wide, 'path': 'benchmark/'+role}}}
            inputs = SimpleNamespace(result=result,
                read=lambda _: b'\n'.join(json.dumps(row).encode() for row in ledger))
            binding = replay._private_400_wide_roles
            self.assertEqual(binding(inputs, {role: wide}, run.worker.vm_id), {role})
            for altered in ({'argv': ['other']}, {'vm_id': run.controller.vm_id}):
                with patch.dict(ledger[0], altered), self.assertRaisesRegex(
                        ValueError, 'outside the scoped prefix roles'):
                    binding(inputs, {role: wide}, run.worker.vm_id)
            for altered in ({'vm_id': 2.0}, {'receipt': 'producer-command-0002'},
                            {'argv': dict.fromkeys(named)}):
                with self.subTest(altered=altered), patch.dict(ledger[0], altered), \
                        self.assertRaises(ValueError):
                    binding(inputs, {role: wide}, run.worker.vm_id)
            result['artifacts'][role]['path'] = 'benchmark/foreign.stdout'
            with self.assertRaisesRegex(ValueError, 'producer artifact path differs'):
                binding(inputs, {role: wide}, run.worker.vm_id)
            native_bytes = run.native_bytes
            run.producer_bytes = (metrics_producer.DENSE_400_BYTE_LIMIT
                                  - metrics_producer.DENSE_RESERVE)
            with self.assertRaisesRegex(ValueError, 'producer receipt bound'):
                run.save('overflow.json', b'{}', producer=True)
            run.save(metrics_producer.DENSE_ROLE, b'{"capture_status":"held"}', producer=True)
            self.assertEqual(run.native_bytes, native_bytes)

    def test_private_400_only_accepts_a_final_exact_file_limit_marker(self):
        from modules.benchmarks.wasm_memory import producer_replay
        row = b'{"kind":"metrics_capture_limit"}\n'
        after = SimpleNamespace(identity={}, body=row)
        *_, report = producer_replay._decode_ledger(after, '', count=400)
        self.assertTrue(report['file_limit'])
        extra = b'{"kind":"metrics_capture_limit","extra":0}\n'
        for raw, dense in ((row, False), (row+row, True), (extra, True)):
            after.body = raw
            with self.subTest(raw=raw, dense=dense), self.assertRaisesRegex(
                    ValueError, 'capture file limit misplaced'):
                producer_replay._decode_ledger(after, '', count=400 if dense else 100)

    def test_private_400_scrape_preserves_a_larger_decoder_body(self):
        import gzip
        from modules.benchmarks.wasm_memory import producer_replay

        endpoint = 'https://192.0.2.2:10250/metrics/resource'
        body = b'# ' + b'x'*(128*1024) + b'\nnode_memory_working_set_bytes 8\n'
        row = {'status': 'decoder_input', 'request_time_ns': 1, 'observed_time_ns': 2,
               'ordinal': 1, 'node': 'worker', 'node_uid': UID, 'http_status': 200,
               'endpoint': endpoint, 'decoder_input_bytes': len(body),
               'decoder_input_sha256': hashlib.sha256(body).hexdigest(),
               'decoder_input_gzip': base64.b64encode(gzip.compress(body)).decode()}
        identity = {'node': 'worker', 'node_uid': UID}
        large = producer_replay._scrape(row, identity, endpoint, 1, dense_400=True)
        self.assertIn(('node_memory_working_set_bytes', '', '', ''), large['series'])
        with self.assertRaisesRegex(ValueError, 'decoder input bytes differ'):
            producer_replay._scrape(row, identity, endpoint, 1)

    def test_dense_capacity_checks_remaining_slots_requests_available_memory_and_cni(self):
        cases = [('runc-python', 100, fault) for fault in (
            None, 'slots', 'memory', 'available', 'cni', 'ready')]
        cases.extend((arm, 400, fault) for arm in ADDON_ARMS for fault in (None, 'tasks'))
        for arm, count, fault in cases:
            with self.subTest(arm=arm, fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.arm, run.count = arm, count
                run.nodes = {2: {'node_uid': UID, 'boot_id': UID}}
                node = {'metadata': {'name': 'worker', 'uid': UID}, 'spec': {
                    'podCIDR': '10.244.0.0/26' if fault == 'cni' else '10.244.0.0/24'},
                    'status': {'nodeInfo': {'bootID': UID}, 'allocatable': {
                        'pods': '100' if fault == 'slots' else '110', 'cpu': '8',
                        'memory': '10Gi' if fault == 'memory' else '100Gi'}}}
                commands = [b'MemAvailable: 1 kB\n' if fault == 'available'
                            else b'MemAvailable: 90000000 kB\n']
                if count == 400:
                    node['spec']['podCIDR'] = '10.244.0.0/22'
                    node['status']['allocatable']['pods'] = '500'
                    node['status']['conditions'] = [
                        {'type': key, 'status': 'True' if key == 'Ready' else 'False'}
                        for key in ('Ready', 'DiskPressure', 'PIDPressure')]
                    observed = self._worker_headroom()
                    for group in observed['groups'].values():
                        group['max'] = 'max'
                    available = 6399 if fault == 'tasks' else 6400
                    observed['task_limit'] = observed['task_current'] + available
                    commands.append(json.dumps(observed).encode())
                flannel = {'metadata': {'labels': {'app': 'flannel'}},
                    'spec': {'nodeName': 'worker', 'hostNetwork': True, 'containers': [{}]},
                    'status': {'phase': 'Running', 'conditions': [{'type': 'Ready',
                        'status': 'False' if fault == 'ready' else 'True'}]}}
                def kube(*args, **_kwargs):
                    rows = [node] if args[1] == 'nodes' else [flannel]
                    return json.dumps({'items': rows}).encode()
                with (patch.object(run, 'kube', side_effect=kube),
                      patch.object(run, 'command', side_effect=commands)):
                    if fault == 'tasks':
                        with self.assertRaisesRegex(ValueError, 'Linux task slots'):
                            run.dense_capacity()
                    elif fault:
                        with self.assertRaises(ValueError):
                            run.dense_capacity()
                    else:
                        run.dense_capacity()
                self.assertIn('dense-capacity.json', run.artifacts)
                self.assertFalse(run.attempted)
