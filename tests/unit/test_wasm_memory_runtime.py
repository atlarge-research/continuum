"""R12 memory controls, collection, identity and lifecycle."""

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
from unittest.mock import Mock, patch

import yaml

from input.configuration import yaml_io
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.wasm_memory_fixtures import (
    ADDON_ARMS, MAPPED_ARMS, PIN, REF, ROOT, SHIM_ARMS, UID, WasmRuntimeCase, binding_fixture,
    job_reply, pod_reply, prepared, run_fixture,
)


class WasmMemoryRuntimeTests(WasmRuntimeCase):
    def test_wamr_ten_pod_memory_uses_its_pinned_long_hold(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        options = {**descriptor.MEMORY_OPTIONS, 'arm': 'crun-wamr',
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        request = runtime.job('owned', {}, 'worker', REF, arm='crun-wamr', memory=True)
        spec = request['spec']
        template = spec['template']
        self.assertEqual(spec['completions'], 10)
        self.assertEqual(spec['activeDeadlineSeconds'], 300)
        self.assertEqual(template['spec']['runtimeClassName'], 'crun-wamr')
        self.assertEqual(template['metadata']['annotations'],
                         {'module.wasm.image/variant': 'compat-smart'})
        container, = template['spec']['containers']
        self.assertNotIn('resources', container)
        self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        for changes in ({'pods': 99}, {'pods': 399}, {'sleep_time': 60},
                        {'arm': 'crun-unknown'}, {'image_pins': {'worker': PIN}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **changes}, 'fixture', 'config')

    def test_wasmedge_worker_metrics_reappearance_precedes_measured_baseline(self):
        from modules.benchmarks.wasm_memory import runtime

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wasmedge', memory=True)
            run.deadline = 180
            queries = []
            controller_only = {'items': [{'metadata': {'name': 'controller'}}]}
            both = {'items': [*controller_only['items'], {'metadata': {'name': 'worker'}}]}

            def kube(*args, timeout):
                self.assertEqual(args, ('get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes'))
                self.assertEqual(timeout, 45)
                queries.append('unmeasured-node-metrics')
                return json.dumps(controller_only if len(queries) == 1 else both).encode()

            with (patch.object(runtime.time, 'monotonic', return_value=100),
                  patch.object(runtime.time, 'sleep') as sleep,
                  patch.object(run, 'kube', side_effect=kube),
                  patch.object(run, 'memory_samples', side_effect=queries.append)):
                run.snapshot('baseline')
                run.snapshot('loaded')
                run.arm = 'crun-wamr'
                run.snapshot('baseline')
            self.assertEqual(queries, ['unmeasured-node-metrics', 'unmeasured-node-metrics',
                                       'baseline', 'loaded', 'baseline'])
            sleep.assert_called_once_with(3)
            run.arm, run.deadline = 'crun-wasmedge', 105
            raw = json.dumps(controller_only).encode()
            with (patch.object(runtime.time, 'monotonic', side_effect=(100, 100, 104, 105)),
                  patch.object(runtime.time, 'sleep') as sleep,
                  patch.object(run, 'kube', return_value=raw) as kube_call,
                  patch.object(run, 'memory_samples') as measured,
                  self.assertRaisesRegex(ValueError, 'metrics acquisition deadline exceeded')):
                run.snapshot('baseline')
            kube_call.assert_called_once_with(
                'get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes', timeout=5)
            sleep.assert_called_once_with(1)
            measured.assert_not_called()

    def test_hundred_pod_controls_wait_for_worker_outside_the_idle_clock(self):
        from modules.benchmarks.wasm_memory import runtime

        missing = b'{"items":[{"metadata":{"name":"controller"}}]}'
        ready = b'{"items":[{"metadata":{"name":"worker"}}]}'
        for arm in ('crun-wamr', 'runc-python'):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), arm=arm, memory=True, count=100)
                run.deadline = 180
                events = []

                def respond(*args, timeout):
                    self.assertEqual(args, ('get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes'))
                    events.append(timeout)
                    return missing if len(events) <= 10 else ready

                with (patch.object(runtime.time, 'monotonic', return_value=100),
                      patch.object(run, '_pause') as wait,
                      patch.object(run, 'kube', side_effect=respond),
                      patch.object(run, 'memory_samples', side_effect=events.append)):
                    run.snapshot('baseline')
                    run.snapshot('loaded')
                    for count in (10, 400):
                        run.count = count
                        run.snapshot('baseline')
                self.assertEqual(events, [45]*11+['baseline', 'loaded', 'baseline', 'baseline'])
                self.assertEqual([call.args for call in wait.call_args_list], [(3,)]*10)

    def test_malformed_hundred_pod_readiness_cannot_start_the_baseline(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', memory=True, count=100)
            with (patch.object(run, 'kube', return_value=b'{"items":{}}'),
                  patch.object(run, 'memory_samples') as measured,
                  self.assertRaisesRegex(ValueError, 'Invalid Node metrics list')):
                run.snapshot('baseline')
            measured.assert_not_called()

    def test_wamr_memory_membership_preserves_runtime_identity_across_map_changes(self):
        from modules.benchmarks.wasm_memory import memory_membership, runtime

        spec = runtime.wamr.check_runtime.crun_spec('crun-wamr')
        owner = 'software.module:wamr_addon'
        class_info = runtime.wamr.runtime_class(owner)
        class_info['metadata']['uid'] = UID
        before = {'runtime_class': class_info, 'pods': {}, 'application_processes': {}}
        for index in range(10):
            cid = f'{index:064x}'
            before['pods'][str(index)] = {'container_id': cid}
            before['application_processes'][cid] = {'host_pid': 1000+index, 'start_ticks': 30,
                'wamr': {'pid': 1000+index, 'start_ticks': 30, 'mapped_inode': 100,
                         'mapped_device': 8, 'library_sha256': spec['library_sha256'],
                         'library_path': spec['prefix']+'/lib/'+spec['library'],
                         'maps': '1000-2000 r-xp 00000000 00:08 100 '+
                             spec['prefix']+'/lib/'+spec['library']+'\n'}}
        after = deepcopy(before)
        maps = before['application_processes'][cid]['wamr']['maps']
        after['application_processes'][cid]['wamr']['maps'] = maps+'[heap]\n'
        self.assertTrue(memory_membership.binding_matches('crun-wamr', before, after,
                                                          runtime_owner=owner))
        self.assertFalse(memory_membership.binding_matches('runc-python', before, after))
        self.assertEqual(before['application_processes'][cid]['wamr']['maps'], maps)
        for key, value in (('mapped_inode', 101), ('mapped_device', 9)):
            drift = deepcopy(after)
            drift['application_processes'][cid]['wamr'][key] = value
            with self.assertRaisesRegex(ValueError, 'mapping device/inode'):
                memory_membership.binding_matches('crun-wamr', before, drift, runtime_owner=owner)
        after['runtime_class']['metadata']['uid'] = 'a0000000-0000-0000-0000-000000000002'
        self.assertFalse(memory_membership.binding_matches('crun-wamr', before, after,
                                                           runtime_owner=owner))
        for key, value in (('application_processes', {}), ('runtime_class', {})):
            incomplete = {**before, key: value}
            with self.assertRaises((KeyError, ValueError)):
                memory_membership.binding_matches('crun-wamr', incomplete, incomplete,
                                                  runtime_owner=owner)
        with self.assertRaisesRegex(ValueError, 'RuntimeClass ownership'):
            memory_membership.binding_matches('crun-wamr', before, before,
                                              runtime_owner='software.module:foreign')

    def test_wamr_memory_binds_owned_runtime_and_exact_oci_hold(self):
        self._bind_ten('crun-wamr', memory=True)
        for mutation, error in (('runtime-owner', 'RuntimeClass ownership'),
                                ('duplicate-hold', 'WAMR memory OCI hold'),
                                ('short-hold', 'WAMR memory OCI hold')):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, error):
                self._bind_ten('crun-wamr', mutation, memory=True)

    def test_wasmedge_ten_pod_memory_requires_exact_oci_hold(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        options = {**descriptor.MEMORY_OPTIONS, 'arm': 'crun-wasmedge',
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for changes in ({'pods': 99}, {'pods': 401}, {'sleep_time': 60}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **changes}, 'fixture', 'config')
        request = runtime.job('owned', {}, 'worker', REF, arm='crun-wasmedge', memory=True)
        pod = request['spec']['template']['spec']
        self.assertEqual(pod['runtimeClassName'], 'crun-wasmedge')
        self.assertEqual(pod['containers'][0]['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        self.assertNotIn('resources', pod['containers'][0])
        self._bind_ten('crun-wasmedge', memory=True)
        for mutation, error in (('runtime-owner', 'RuntimeClass ownership'),
                                ('duplicate-hold', 'memory OCI hold'),
                                ('short-hold', 'memory OCI hold'),
                                ('plugin-oci', 'plugin override'),
                                ('plugin-process', 'plugin override')):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, error):
                self._bind_ten('crun-wasmedge', mutation, memory=True)

    def test_crun_stock_memory_normalizes_only_authenticated_volatile_map_text(self):
        from modules.benchmarks.wasm_memory import memory_membership, runtime

        for key, label in (('wasmedge', 'WasmEdge'), ('wasmtime', 'Wasmtime'),
                           ('wasmer', 'Wasmer')):
            with self.subTest(arm=key):
                arm = 'crun-'+key
                spec = runtime.wamr.check_runtime.crun_spec(arm)
                library = spec['prefix']+'/lib/'+spec['library']
                owner = 'software.module:'+key+'_addon'
                class_info = runtime.wamr.runtime_class(owner, arm=arm)
                class_info['metadata']['uid'] = UID
                before = {'runtime_class': class_info, 'pods': {}, 'application_processes': {}}
                for index in range(10):
                    cid = f'{index:064x}'
                    before['pods'][str(index)] = {'container_id': cid}
                    before['application_processes'][cid] = {
                        **({'plugin_environment_absent': True} if key == 'wasmedge' else {}),
                        'host_pid': 1000+index, 'start_ticks': 30,
                        key: {'pid': 1000+index, 'start_ticks': 30, 'mapped_inode': 100,
                                     'mapped_device': 8, 'library_sha256': spec['library_sha256'],
                                     'library_path': library,
                                     'maps': f'1000-2000 r-xp 00000000 00:08 100 {library}\n'}}
                after = deepcopy(before)
                engine = after['application_processes'][cid][key]
                engine['maps'] += '9000-a000 rw-p 00000000 00:00 0 [stack]\n'
                self.assertTrue(memory_membership.binding_matches(
                    arm, before, after, runtime_owner=owner))
                foreign = f'2000-3000 r--p 00000000 00:08 100 /foreign/{spec["library"]}\n'
                for raw in ('no library', f'1000-2000 r-xp 00000000 00:09 100 {library}\n',
                            engine['maps']+foreign):
                    bad = deepcopy(after)
                    bad['application_processes'][cid][key]['maps'] = raw
                    with (self.subTest(raw=raw),
                          self.assertRaisesRegex(ValueError, label+' mapping')):
                        memory_membership.binding_matches(arm, before, bad, runtime_owner=owner)
                changes = [('start_ticks', 31)]
                if key == 'wasmedge':
                    changes.append(('plugin_environment_absent', False))
                for field, value in changes:
                    bad = deepcopy(after)
                    bad['application_processes'][cid][field] = value
                    with self.subTest(field=field), self.assertRaises(ValueError):
                        memory_membership.binding_matches(arm, before, bad, runtime_owner=owner)
                changed_class = deepcopy(after)
                meta = changed_class['runtime_class']['metadata']
                meta['uid'] = 'f0000000-0000-0000-0000-000000000001'
                self.assertFalse(memory_membership.binding_matches(
                    arm, before, changed_class, runtime_owner=owner))
                with self.assertRaisesRegex(ValueError, 'native process batch size'):
                    memory_membership.binding_matches(
                        arm, before, after, runtime_owner=owner, expected_count=9)
                with self.assertRaisesRegex(ValueError, 'application process set'):
                    memory_membership.binding_matches(
                        arm, before, after, runtime_owner=owner, expected_count=8)

    def test_wasmtime_memory10_binds_its_stock_case_and_native_hold(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        arm = 'crun-wasmtime'
        options = {**descriptor.MEMORY_OPTIONS, 'arm': arm,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'pods': 99}, {'pods': 401}, {'sleep_time': 60}, {'arm': 'unknown'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        request = runtime.job('owned', {}, 'worker', REF, arm=arm, memory=True)
        pod = request['spec']['template']['spec']
        self.assertEqual(pod['runtimeClassName'], arm)
        self.assertEqual(pod['containers'][0]['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
        self.assertNotIn('resources', pod['containers'][0])
        self._bind_ten(arm, memory=True)
        for mutation, error in (('runtime-owner', 'RuntimeClass ownership'),
                                ('duplicate-hold', 'Wasmtime memory OCI hold'),
                                ('short-hold', 'Wasmtime memory OCI hold'),
                                ('raw-map-inode', 'Wasmtime mapping')):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, error):
                self._bind_ten(arm, mutation, memory=True)

    @staticmethod
    def _changed_metrics_owner(lock, result, field, change):
        from input.configuration.runtime_receipt import canonical_json
        from modules.benchmarks.wasm_memory import memory_membership

        changed = json.loads(lock.serialized)
        payload = changed['payload']
        provider, _ = payload['settings']['software']['modules']
        provider['config'][field].update(change)
        changed['payload_sha256'] = hashlib.sha256(canonical_json(payload)).hexdigest()
        raw = canonical_json(changed)+b'\n'
        pin = 'sha256:'+hashlib.sha256(raw).hexdigest()
        return memory_membership._locked_owner(lambda _: raw, dict(result, lock_sha256=pin))

    def test_stock_memory_cases_select_the_startup_route_and_stock_metrics(self):
        from modules.benchmarks.wasm_memory import descriptor, memory_membership, metrics_producer
        from modules.software.kube_kata import metrics

        def benchmark_runtime(path):
            resolved = prepare_lock(resolve_experiment(path))
            return load_benchmark_runtime(resolved, repo_root=ROOT)

        for arm in (*SHIM_ARMS, *MAPPED_ARMS[1:], 'crun-python'):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                prepared(root, arm=arm)
                cases = ROOT/'projects/wasm-memory'
                case = cases/f'r12-{arm}-memory-pods010.yaml'
                start = yaml.safe_load((cases/f'r12-{arm}-pods010.yaml').read_bytes())
                benchmark = start['benchmark']
                benchmark['id'] += '-memory'
                benchmark['config'].update({'pass': 'memory', 'sleep_time': 6000})
                self.assertEqual(yaml.safe_load(case.read_bytes()), start)
                options = benchmark['config']
                invalid_counts = (101, 400) if arm == 'shim-wasmer' else (101, 401)
                for count in invalid_counts:
                    with self.assertRaises(ValueError):
                        descriptor.resolve_options({**options, 'pods': count}, 'fixture', 'config')
                profiles = {kind: root/'.continuum/configs/profiles'/kind/(name+'.yaml')
                            for kind, name in start['use'].items()}
                for kind, profile in profiles.items():
                    profile.parent.mkdir(parents=True)
                    profile.write_bytes((root/(kind+'.yaml')).read_bytes())
                with patch.object(yaml_io.Path, 'home', return_value=root):
                    lock = prepare_lock(resolve_experiment(case))
                    self.assertEqual(lock.experiment.benchmark.config, options)
                    self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                                     'wasm_memory')
                    addon, = (row for row in lock.experiment.software
                              if row.descriptor.name == 'wasm_runtime')
                    portable = {
                        'lock_sha256': 'sha256:'+hashlib.sha256(lock.serialized).hexdigest(),
                        'resolved_inputs': {key: options[key] for key in descriptor.OPTIONS},
                    }
                    self.assertEqual(memory_membership._locked_owner(
                        lambda _name: lock.serialized, portable), 'software.module:'+addon.id)
                    with self.assertRaisesRegex(ValueError, 'locked Metrics Server'):
                        self._changed_metrics_owner(lock, portable, 'resource_metrics',
                                                    {'kubelet_insecure_tls': 1})
                    pin = {'source_ref': 'oci-archive:/tmp/metrics.oci.tar@'+metrics.CAPTURE_LEAF,
                           'config_digest': metrics.CAPTURE_CONFIG}
                    with self.assertRaisesRegex(ValueError, 'pinned Metrics'):
                        self._changed_metrics_owner(lock, portable, 'image_pins',
                                                    {'metrics-server': pin})
                    profile = profiles['software']
                    software = yaml.safe_load(profile.read_bytes())
                    cohort = software['software']['modules'][0]['config']
                    for count in ((100,) if arm == 'shim-wasmer' else (100, 400)):
                        dense = cases/f'r12-{arm}-memory-pods{count}.yaml'
                        options['pods'] = count
                        self.assertEqual(yaml.safe_load(dense.read_bytes()), start)
                        cohort.pop('pod_capacity', None)
                        cohort['resource_metrics']['kubelet_insecure_tls'] = True
                        profile.write_text(yaml.safe_dump(software))
                        with self.assertRaisesRegex(ValueError, '500-Pod'):
                            benchmark_runtime(dense)
                        cohort['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
                        profile.write_text(yaml.safe_dump(software))
                        self.assertEqual(benchmark_runtime(dense).procedure_id, 'wasm_memory')
                        option = (metrics_producer.DENSE_OPTION if count == 100
                                  else metrics.R12_DENSE_400_OPTION)
                        with (patch.dict(cohort['resource_metrics'], {option: True}),
                              patch.dict(cohort['image_pins'])):
                            leaf, digest = metrics.image_identity(cohort['resource_metrics'])
                            cohort['image_pins']['metrics-server'] = {
                                'source_ref': 'oci-archive:/tmp/metrics.oci.tar@'+leaf,
                                'config_digest': digest}
                            profile.write_text(yaml.safe_dump(software))
                            if count == 100:
                                self.assertEqual(benchmark_runtime(dense).procedure_id,
                                                 'wasm_memory')
                            else:
                                with self.assertRaisesRegex(ValueError, 'stock Metrics'):
                                    benchmark_runtime(dense)
                        cohort['resource_metrics']['kubelet_insecure_tls'] = False
                        profile.write_text(yaml.safe_dump(software))
                        for path in (case, dense):
                            with self.assertRaisesRegex(ValueError, 'stock Metrics'):
                                benchmark_runtime(path)

    @staticmethod
    def _preflight_metrics(lock):
        from modules.runtime_dispatch import software_action_groups
        from modules.software.kube_kata import runtime as kube_kata

        primary = lock.experiment.software[0]
        groups = software_action_groups(lock.experiment, lock.plan)
        actions, = (entries for owner, entries in groups.items() if owner.id == primary.id)
        kube_kata.preflight(lock.experiment, lock.plan, primary, actions)

    def test_private_ten_addons_reuse_their_exact_locked_route(self):
        from modules.benchmarks.wasm_memory import memory_membership, replay
        from modules.software.kube_kata import metrics
        from tests.unit.test_wasm_startup_replay import _profile

        for arm in (*SHIM_ARMS, *MAPPED_ARMS[1:], 'crun-python'):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                profile = Path(temporary)/'profile'
                inputs = _profile(profile, arm, memory=True, producer=True)
                lock = prepare_lock(resolve_experiment(profile/'experiment.yaml'))
                self._preflight_metrics(lock)
                _, addon = lock.experiment.software
                scope = replay._workload(inputs, memory_pass=True, ten_producer=True)
                self.assertEqual((scope['arm'], scope['runtime_owner']),
                                 (arm, 'software.module:'+addon.id))
                self.assertEqual(memory_membership._locked_owner(inputs.read, inputs.result),
                                 scope['runtime_owner'])
                with self.assertRaisesRegex(ValueError, 'private producer'):
                    replay._workload(inputs, memory_pass=True)

                for key in ('r12_selection_capture', 'kubelet_insecure_tls'):
                    with self.assertRaisesRegex(ValueError, 'Metrics Server'):
                        self._changed_metrics_owner(lock, inputs.result, 'resource_metrics',
                                                    {key: 1})
                pin = {'source_ref': metrics.SOURCE, 'config_digest': metrics.CONFIG}
                with self.assertRaisesRegex(ValueError, 'pinned Metrics'):
                    self._changed_metrics_owner(lock, inputs.result, 'image_pins',
                                                {'metrics-server': pin})

    def test_hundred_memory_admits_only_the_matching_private_capture_and_tls(self):
        from modules.benchmarks.wasm_memory import replay, runtime
        from tests.unit.test_wasm_startup_replay import _profile

        for arm in ('runc-python', *ADDON_ARMS):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                profile = Path(temporary)/'profile'
                inputs = _profile(profile, arm, 100, memory=True, producer=True)
                lock = prepare_lock(resolve_experiment(profile/'experiment.yaml'))
                self._preflight_metrics(lock)
                self.assertTrue(replay._workload(inputs, memory_pass=True)['dense_producer'])
                module, *addons = lock.experiment.software
                for key in ('r12_selection_capture', 'r12_dense_400_selection_capture',
                            'r04_selection_capture', 'r12_dense_selection_capture',
                            'kubelet_insecure_tls'):
                    option = {'kubelet_insecure_tls': True, 'r12_dense_selection_capture': True}
                    option[key] = 1 if key in option else True
                    bad = replace(module, config={**module.config, 'resource_metrics': option})
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'stock Metrics'):
                        runtime.planned_scope(replace(lock.experiment, software=(bad, *addons)),
                                              lock.plan)

    def test_ten_memory_addons_bind_both_tasks_and_the_selected_handler(self):
        from modules.benchmarks.wasm_memory import memory_membership

        for arm in ADDON_ARMS:
            with self.subTest(arm=arm):
                proof, owner = self._bind_ten(arm, memory=True)
                self.assertTrue(memory_membership.binding_matches(
                    arm, proof, deepcopy(proof), runtime_owner=owner))
                foreign = deepcopy(proof)
                foreign['runtime_class']['handler'] = 'another'
                with self.assertRaises(ValueError):
                    memory_membership.binding_matches(arm, foreign, foreign, runtime_owner=owner)
            faults = ['pause-options', 'app-options', 'short-hold', 'duplicate-hold',
                      'pause-arg', 'extra-arg', 'wrong-cwd', 'wrong-handler']
            if arm in MAPPED_ARMS:
                faults.append('raw-map-inode')
            if arm in SHIM_ARMS:
                faults += ['missing-candidate', 'stale-candidate', 'wrong-address', 'app-cmdline',
                           'shim-cmdline', 'app-namespace', 'sandbox-namespace', 'python-cgroup']
            for fault in faults:
                with self.subTest(arm=arm, fault=fault), self.assertRaises(ValueError):
                    self._bind_ten(arm, fault, memory=True)

    def test_memory_binding_comparison_limits_volatile_fields(self):
        from modules.benchmarks.wasm_memory import memory_membership

        arm = 'crun-python'
        first, owner = self._bind_ten(arm, memory=True)
        second = deepcopy(first)
        closure = first['native_crun']['closure']
        next_closure = closure.replace('(0x123)', '(0xabc)')
        self.assertNotEqual(closure, next_closure)
        second['native_crun']['closure'] = next_closure
        self.assertTrue(memory_membership.binding_matches(arm, first, second, runtime_owner=owner))
        self.assertEqual(first['native_crun']['closure'], closure)
        self.assertEqual(second['native_crun']['closure'], next_closure)
        second['native_crun']['closure'] += 'libc.so.6 => /changed/libc.so.6 (0x123)'+'\n'
        self.assertFalse(memory_membership.binding_matches(arm, first, second, runtime_owner=owner))
        for bad in (closure.replace('/lib/', '/other/'), closure+'undefined symbol: foreign'):
            second['native_crun']['closure'] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                memory_membership.binding_matches(arm, second, second, runtime_owner=owner)
        arm = 'shim-wasmer'
        first, owner = self._bind_ten(arm, memory=True)
        second = deepcopy(first)
        second['runtime']['shim_census']['candidates'].reverse()
        self.assertTrue(memory_membership.binding_matches(arm, first, second, runtime_owner=owner))
        second['runtime']['shim_census']['candidates'][0]['pid'] += 1
        self.assertFalse(memory_membership.binding_matches(arm, first, second, runtime_owner=owner))

    def test_ten_memory_requires_verified_initial_process_cleanup(self):
        for arm, memory, delay in (('crun-wasmtime', True, 5), ('crun-wasmtime', False, .5),
                                   ('crun-wamr', True, 5), ('runc-python', True, 5)):
            with (self.subTest(arm=arm, memory=memory), tempfile.TemporaryDirectory() as temporary):
                run = replace(run_fixture(Path(temporary)), arm=arm, memory=memory,
                              uid=UID, attempted=True)
                late = {'id': 'e'*64, 'metadata': {
                    'name': run.name+'-abc12', 'uid': 'late', 'namespace': 'default'}}
                other = {**late, 'metadata': {**late['metadata'], 'namespace': 'other'}}
                inventories = [json.dumps({'items': [row]}).encode() for row in (late, other)]
                with (
                    patch.object(run, 'get_job', side_effect=[{}, None, None]),
                    patch.object(run, 'pods', return_value=[]),
                    patch.object(run, 'kube',
                                 return_value=json.dumps(job_reply(run)).encode()) as delete,
                    patch.object(run, 'command',
                                 side_effect=[*inventories, b'{"containers":[]}']) as native,
                    patch.object(run, '_pause') as pause,
                    self.assertRaisesRegex(ValueError, 'initial binding incomplete'),
                ):
                    run.cleanup()
                self.assertEqual(json.loads(delete.call_args.kwargs['payload'])['preconditions'],
                                 {'uid': UID})
                pause.assert_called_once_with(delay)
                self.assertEqual([call.args[1][3] for call in native.call_args_list],
                                 ['pods', 'pods', 'ps'])
                self.assertEqual(native.call_args.args[1],
                                 ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json'))
                self.assertNotIn('cleanup.json', run.artifacts)

    def test_ten_memory_cleanup_keeps_commands_for_loaded_watches(self):
        for arm in ('crun-python', 'crun-wamr', 'runc-python'):
            with self.subTest(arm=arm):
                self._check_memory_cleanup(arm)

    def _check_memory_cleanup(self, arm):
        from modules.benchmarks.wasm_memory import memory_membership, runtime

        proof, _ = self._bind_ten(arm, memory=True)
        for delete_seconds, stuck in ((0, False), (4, False), (1, True)):
            with self.subTest(delete=delete_seconds), tempfile.TemporaryDirectory() as temp:
                run = binding_fixture(Path(temp), arm, 10, True)
                run.attempted, run.proof, run.cri = True, proof, proof['pods']
                # Allow 87 calls from the last sample to delete prep, as on crun/Python.
                run.serial = run.native_command_limit - runtime.LOADED_COMMAND_RESERVE + 87
                run.membership = memory_membership.Capture(run)
                resources = ('jobs', 'pods')
                run.membership.lists['loaded'] = {key: {'version': '42'} for key in resources}
                now, polls = 0, []

                def advance(seconds):
                    nonlocal now
                    now += seconds

                def capture(_guest, argv, payload, _timeout):
                    if argv[3] == 'delete':
                        advance(delete_seconds)
                    if argv[3] == 'delete' or not run.membership.commands:
                        return 0, json.dumps(job_reply(run)).encode(), b''
                    if argv[3:5] == ('get', 'job'):
                        polls.append(now)
                        return 0, b'', b''
                    if argv[3:5] == ('get', '--raw'):
                        self.assertIn('watch=true', argv[-1])
                        return 0, b'', b''
                    if argv[3] == 'pods' or argv[3:5] == ('get', 'pods'):
                        return 0, b'{"items":[]}', b''
                    if argv[3] == 'ps':
                        row = next(iter(run.cri.values()))
                        active = [{'id': row['container_id']}] if len(polls) == 1 else []
                        return 0, json.dumps({'containers': active}).encode(), b''
                    pid = json.loads(payload)['processes'][0]['pid']
                    alive = [pid] if stuck or now < delete_seconds+100 else []
                    return 0, json.dumps({'boot_id': UID, 'absent': not alive,
                                          'alive': alive}).encode(), b''

                with (patch.object(runtime.time, 'monotonic', side_effect=lambda: now),
                      patch.object(run, '_pause', side_effect=advance),
                      patch.object(run, '_capture', side_effect=capture)):
                    if stuck:
                        with self.assertRaisesRegex(TimeoutError, 'cleanup is unverified'):
                            run.cleanup(require_delete=True)
                        self.assertNotIn('cleanup.json', run.artifacts)
                        self.assertEqual(now, 120)
                    else:
                        run.cleanup(require_delete=True)
                        run.membership.finish()
                        self.assertIn('cleanup.json', run.artifacts)
                        if delete_seconds:
                            self.assertEqual(run.membership.errors,
                                ['loaded: insufficient deadline for optional watches'])
                        else:
                            self.assertEqual(set(run.membership.watches['loaded']), set(resources))
                            self.assertFalse(run.membership.errors)
                self.assertEqual(polls, list(range(delete_seconds, 120 if stuck else 105, 5)))
                self.assertLess(run.serial, run.native_command_limit)

    def test_shipped_wamr_cases_use_existing_private_software_and_wasi(self):
        from modules.benchmarks.wasm_memory import (
            memory_clock, memory_membership, replay, runtime,
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root, arm='crun-wamr')
            home = root/'operator-home'
            for kind, name in (('environment', 'wasm-r12-local'),
                               ('software', 'wasm-r12-wamr-local')):
                path = home/'.continuum/configs/profiles'/kind/(name+'.yaml')
                path.parent.mkdir(parents=True)
                path.write_bytes((root/(kind+'.yaml')).read_bytes())
            profile = home/'.continuum/configs/profiles/software/wasm-r12-wamr-local.yaml'
            live = yaml.safe_load(profile.read_bytes())
            live['software']['modules'][0]['config']['pod_capacity'] = {
                'max_pods': 500, 'node_cidr_prefix': 22}
            profile.write_text(yaml.safe_dump(live))
            for case, count in (('pods100', 100), ('memory-pods100', 100),
                                ('memory-pods400', 400), ('memory-pods010', 10)):
                with self.subTest(case=case), patch.object(yaml_io.Path, 'home', return_value=home):
                    lock = prepare_lock(resolve_experiment(
                        ROOT/f'projects/wasm-memory/r12-crun-wamr-{case}.yaml'))
                    self.assertEqual(lock.experiment.benchmark.config['pods'], count)
                    self.assertEqual(lock.experiment.benchmark.config['arm'], 'crun-wamr')
                    self.assertEqual(lock.plan.phases[-1].images[0].platform, 'wasi/wasm')
                    self.assertEqual(load_benchmark_runtime(lock, repo_root=ROOT).procedure_id,
                                     'wasm_memory')
                    if case in ('memory-pods100', 'memory-pods400'):
                        raw_lock = lock.serialized
                        dense_result = {
                            'resolved_inputs': {'arm': 'crun-wamr', 'pods': count,
                                                'pass': 'memory', 'sleep_time': 6000},
                            'lock_sha256': 'sha256:'+hashlib.sha256(raw_lock).hexdigest()}
                        dense_inputs = SimpleNamespace(count=count, result=dense_result,
                            private_400=False, read=lambda _role: raw_lock)
                        self.assertEqual(replay._resolve(dense_inputs, True)[-2:],
                                         ('software.module:wamr', False))
                        changed = json.loads(raw_lock)
                        addons = changed['payload']['settings']['software']['modules']
                        addons[1]['config']['libiwasm']['sha256'] = '0'*64
                        changed['payload_sha256'] = hashlib.sha256(runtime.canonical_json(
                            changed['payload'])).hexdigest()
                        raw_lock = runtime.canonical_json(changed)+b'\n'
                        dense_result['lock_sha256'] = 'sha256:'+hashlib.sha256(raw_lock).hexdigest()
                        with self.assertRaises(ValueError):
                            replay._resolve(dense_inputs, True)
            module, addon = lock.experiment.software
            for option in ('r12_dense_selection_capture', 'r12_dense_400_selection_capture',
                           'r04_selection_capture'):
                private = replace(module, config={**module.config, 'resource_metrics': {
                    'kubelet_insecure_tls': True, option: True}})
                with self.subTest(option=option), self.assertRaisesRegex(
                        ValueError, 'stock Metrics Server or exact private'):
                    runtime.planned_scope(replace(lock.experiment, software=(private, addon)),
                                          lock.plan)
            lock_path = root/'experiment_lock.json'
            lock_path.write_bytes(lock.serialized)
            fingerprint = 'sha256:'+hashlib.sha256(lock.serialized).hexdigest()
            result = {'lock_sha256': fingerprint, 'resolved_inputs': {
                'arm': 'crun-wamr', 'pods': 10, 'pass': 'memory', 'sleep_time': 6000},
                'artifacts': {'experiment.lock': {'path': lock_path.name,
                    'size': len(lock.serialized), 'sha256': fingerprint}}}
            read = memory_clock._artifact_reader(root, result)
            self.assertEqual(memory_membership._locked_owner(read, result),
                             'software.module:'+addon.id)
            result['artifacts']['experiment.lock']['path'] = 'benchmark/experiment.lock'
            with self.assertRaisesRegex(ValueError, 'artifact path differs'):
                memory_membership._locked_owner(read, result)

    def test_memory_first_poll_refuses_deletion_or_mixed_state_without_losing_create_uid(self):
        for fault in ('create', 'job', 'deletion', 'worker', 'mixed'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), memory=True)
                created = job_reply(run)
                current = deepcopy(created)
                rows = [pod_reply(run, index) for index in range(10)]
                if fault == 'create':
                    created['metadata']['deletionTimestamp'] = 'now'
                elif fault == 'job':
                    current['metadata']['deletionTimestamp'] = 'now'
                elif fault == 'deletion':
                    rows[0]['metadata']['deletionTimestamp'] = 'now'
                elif fault == 'worker':
                    del rows[0]['spec']['nodeName']
                else:
                    rows[0]['status']['containerStatuses'][0]['state']['terminated'] = {}
                replies = [b'', b'{"items":[]}', json.dumps(created).encode(),
                           json.dumps(current).encode(), json.dumps({'items': rows}).encode()]
                with (patch.object(run, 'kube', side_effect=replies),
                      patch.object(run, 'bind', side_effect=AssertionError('unexpected bind')),
                      self.assertRaises(ValueError)):
                    run.execute()
                self.assertEqual(run.uid, UID)
                reply = json.dumps(created).encode()
                with (patch.object(run, 'get_job', return_value=created),
                      patch.object(run, 'kube', return_value=reply) as delete):
                    run._delete_job()
                self.assertEqual(json.loads(delete.call_args.kwargs['payload'])['preconditions'],
                                 {'uid': UID})
                retiring = pod_reply(run, phase='Succeeded')
                retiring['metadata']['deletionTimestamp'] = 'now'
                run.check_pods([retiring], deleting=True)

    def test_baseline_retries_missing_worker_and_retains_both_native_replies(self):
        from modules.benchmarks.wasm_memory import runtime
        empty = b'{"items":[]}'
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            worker = runtime.shared._hostname(run.worker)
            node = {'metadata': {'name': worker}, 'timestamp': '2026-11-23T12:00:00Z',
                    'window': '15s', 'usage': {'cpu': '1m', 'memory': '200Ki'}}
            present = json.dumps({'items': [node]}).encode()
            run.nodes = {run.worker.vm_id: {'name': worker}}
            with (patch.object(run, 'node_identities'),
                  patch.object(runtime.time, 'sleep') as sleep,
                  patch.object(runtime.execution, 'capture', side_effect=[
                      (0, empty, b''), (0, present, b''), (0, empty, b''),
                      (0, b'Mem: 1000 200 500 0 300 700\n', b''), (0, b'', b'')]) as capture):
                run.snapshot('baseline')
            sleep.assert_called_once()
            self.assertLessEqual(capture.call_args_list[0].args[2], 20)
            self.assertEqual((run.directory/'benchmark/command-0001.stdout').read_bytes(), empty)
            self.assertEqual((run.directory/'benchmark/command-0002.stdout').read_bytes(), present)
            observed = json.loads((run.directory/'benchmark/baseline.json').read_bytes())
            self.assertEqual(observed['node_metrics'], node)

    def test_snapshot_fails_closed_on_missing_loaded_worker_or_invalid_node_metrics(self):
        from modules.benchmarks.wasm_memory import runtime
        for phase, code, kind in (('loaded', 0, 'missing'), ('baseline', 0, 'duplicate'),
                                  ('baseline', 0, 'malformed'), ('baseline', 1, 'command')):
            with self.subTest(phase=phase, kind=kind), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                worker = {'metadata': {'name': runtime.shared._hostname(run.worker)}}
                rows = {'duplicate': [worker, worker], 'malformed': {}}.get(kind, [])
                reply = json.dumps({'items': rows}).encode()
                with patch.object(run, 'node_identities'), patch.object(runtime.time, 'sleep'), \
                        patch.object(runtime.execution, 'capture', return_value=(
                            code, reply, b'')) as capture, self.assertRaises(ValueError):
                    run.snapshot(phase)
                capture.assert_called_once()
                self.assertNotIn(phase+'.json', run.artifacts)

    def test_baseline_worker_metrics_wait_expires_within_the_run_deadline(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.deadline = 103
            with (patch.object(run, 'node_identities'),
                  patch.object(runtime.time, 'sleep') as sleep,
                  patch.object(runtime.time, 'monotonic', side_effect=[100, 100, 102.5, 103]),
                  patch.object(run, 'kube', return_value=b'{"items":[]}') as query,
                  self.assertRaisesRegex(ValueError, 'acquisition deadline exceeded')):
                run.snapshot('baseline')
            query.assert_called_once_with('get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes',
                                          timeout=3)
            sleep.assert_called_once_with(0.5)

    def test_discrete_resource_snapshot_binds_current_nodes_and_exact_loaded_names(self):
        from modules.benchmarks.wasm_memory import runtime
        node = {'metadata': {'name': 'worker'}, 'timestamp': '2026-11-23T12:00:00Z',
                'window': '15s', 'usage': {'cpu': '100000n', 'memory': '200000Ki'}}
        pods = {'items': [{'metadata': {'name': 'pod-'+str(index), 'namespace': 'default'},
            'timestamp': node['timestamp'], 'window': '15s', 'containers': [{'name': 'empty',
                'usage': {'cpu': '1m', 'memory': '12Mi'}}]} for index in range(10)]}
        raw = (b'              total used free shared buff/cache available\n'
               b'Mem: 1000 200 500 0 300 700\nSwap: 0 0 0\n')
        result = runtime.resource_observation(node, pods, raw, 'worker',
                                              {'pod-'+str(i) for i in range(10)})
        self.assertEqual(result['free_memory_bytes'], 500)
        self.assertEqual(len(result['pod_metrics']), 10)
        self.assertFalse(result['continuous_coverage'])
        for mutation in ('unit', 'missing', 'duplicate', 'foreign', 'negative'):
            changed = deepcopy(pods)
            if mutation == 'unit':
                changed['items'][0]['containers'][0]['usage']['memory'] = '12unknown'
            elif mutation == 'missing':
                changed['items'].pop()
            elif mutation == 'duplicate':
                changed['items'][1] = changed['items'][0]
            elif mutation == 'foreign':
                changed['items'][0]['containers'][0]['name'] = 'foreign'
            else:
                changed['items'][0]['containers'][0]['usage']['cpu'] = '-1m'
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                runtime.resource_observation(node, changed, raw, 'worker',
                                              {'pod-'+str(i) for i in range(10)})

    def test_memory_pilot_selector_preserves_startup_and_rejects_other_arms(self):
        from modules.benchmarks.wasm_memory import descriptor
        options = {**descriptor.MEMORY_OPTIONS, 'image_pins': {'worker': PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'arm': 'unknown'}, {'pods': 800}, {'sleep_time': 60},
                       {'pass': 'startup'}, {'pods': True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor.resolve_options({**options, **change}, 'fixture', 'config')
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            startup = deepcopy(run.request)
            run.memory = True
            container = run.request['spec']['template']['spec']['containers'][0]
            self.assertNotIn('resources', container)
            self.assertEqual(container['env'], [{'name': 'SLEEP_TIME', 'value': '6000'}])
            record = job_reply(run)
            record['spec']['template']['spec']['containers'][0]['resources'] = {
                'requests': {'memory': '200Mi'}}
            with self.assertRaises(ValueError):
                run.check_job(record)
            run.memory = False
            self.assertEqual(run.request, startup)

    def test_memory_collection_advances_and_retains_partial_failures(self):
        from modules.benchmarks.wasm_memory import runtime
        for fault in (None, 'stale', 'missing', 'meminfo', 'duplicate', 'window', 'regression',
                      'budget', 'quarantine', 'quarantine_all'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.memory, run.deadline = True, 1000

                if fault in ('quarantine', 'quarantine_all'):
                    run.arm = 'crun-wasmtime'
                if fault == 'budget':
                    run.serial = 265
                run.nodes = {2: {'boot_id': UID, 'node_uid': UID}}
                run.pod_uids = {'pod-'+str(i): str(i) for i in range(10)}
                clock, attempt = [0], [0]
                def kube(*args, **_kwargs):
                    if args[-1].endswith('/nodes'):
                        attempt[0] += 1
                        second = 0 if fault in ('stale', 'quarantine_all') else (attempt[0]-1)//3*10
                        if fault == 'regression':
                            second = 20-attempt[0]
                        node = {'metadata': {'name': 'worker',
                            'creationTimestamp': f'2026-11-23T12:01:{attempt[0]:02d}Z'},
                            'timestamp': f'2026-11-23T12:00:{second:02d}Z', 'window': '15s',
                            'usage': {'cpu': '1m', 'memory': '200Mi'}}
                        if fault in ('duplicate', 'quarantine_all'):
                            node['usage']['memory'] = str(attempt[0])+'Mi'
                        if fault == 'window':
                            node['window'] = str(attempt[0]+14)+'s'
                        return json.dumps({'items': [node]}).encode()
                    pods = [{'metadata': {'name': name, 'namespace': 'default',
                        'creationTimestamp': f'2026-11-23T12:01:{attempt[0]:02d}Z'},
                        'timestamp': f'2026-11-23T12:00:{(attempt[0]-1)//3*10:02d}Z',
                        'window': '15s',
                        'containers': [{'name': 'empty', 'usage': {'cpu': '1m', 'memory': '12Mi'}}]}
                        for name in run.pod_uids]
                    if fault == 'quarantine' and attempt[0] == 2:
                        pods[0]['containers'][0]['usage']['memory'] = '13Mi'
                    return json.dumps({'items': [] if fault == 'missing' else pods}).encode()
                def command(_guest, args, **_kwargs):
                    if args[-1] == '/proc/meminfo':
                        return b'MemTotal: 1000 kB\n' if fault == 'meminfo' else (
                            b'MemTotal: 1000 kB\nMemFree: 500 kB\nMemAvailable: 700 kB\n')
                    return b'Mem: 1000 200 500 0 300 700\n'
                def sleep(seconds):
                    clock[0] += seconds
                with patch.object(run, 'node_identities'), \
                        patch.object(run, 'memory_running'), \
                        patch.object(run, 'kube', side_effect=kube), \
                        patch.object(run, 'command', side_effect=command), \
                        patch.object(runtime.time, 'monotonic', side_effect=lambda: clock[0]), \
                        patch.object(runtime.time, 'monotonic_ns',
                                     side_effect=lambda: int(clock[0]*10**9)), \
                        patch.object(runtime.time, 'sleep', side_effect=sleep):
                    if fault and fault != 'quarantine':
                        with self.assertRaises(ValueError):
                            run.snapshot('loaded')
                    else:
                        run.snapshot('loaded')
                saved = json.loads((run.directory/'benchmark/loaded.json').read_bytes())
                self.assertFalse(saved['continuous_coverage'])
                self.assertFalse(saved['producer_window_enclosed'])
                self.assertEqual(saved['clock_capture']['reference'], 'CLOCK_MONOTONIC_RAW')
                if fault == 'budget':
                    self.assertEqual(saved['sample_stop_reason'], 'loaded_command_reserve')
                    self.assertEqual(saved['observations'], [])
                    self.assertEqual(clock[0], 150)
                if fault in ('quarantine', 'quarantine_all'):
                    self.assertEqual(len(saved['observations']), 12)
                    source = 'pod/pod-0' if fault == 'quarantine' else 'node'
                    attempts = [1, 2, 3] if fault == 'quarantine' else list(range(1, 13))
                    self.assertEqual(saved['metrics_quarantine'], [
                        {'source': source, 'attempts': attempts, 'timestamp_ns':
                         runtime.analysis.timestamp('2026-11-23T12:00:00Z')}])
                if fault is None:
                    self.assertNotIn('metrics_quarantine', saved)
                    self.assertEqual(len(saved['observations']), 12)
                    self.assertEqual(clock[0], 150)
                    self.assertEqual(saved['requested_duration_seconds'], 150)
                    self.assertEqual(saved['max_attempts'], 12)
                    first_read, second_read = saved['observations'][:2]
                    self.assertEqual(second_read['capture_before']['monotonic_ns']
                                     - first_read['capture_before']['monotonic_ns'], 11 * 10**9)
                    self.assertEqual(saved['pod_uids'], run.pod_uids)
                    self.assertIn('meminfo_raw', saved['observations'][0])
                    first, second = (row['node_metrics'] for row in saved['observations'][:2])
                    self.assertEqual(first['timestamp'], second['timestamp'])
                    self.assertNotEqual(first['metadata']['creationTimestamp'],
                                        second['metadata']['creationTimestamp'])

    def test_memory_pass_rechecks_native_identity_and_does_not_wait_for_goodbye(self):
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.memory, run.uid = True, UID
                run.membership = Mock()
                run.proof = {'nodes': {run.worker.vm_id: {'node_uid': UID, 'boot_id': UID}},
                             'pods': {}, 'application_processes': {'cid': {'start_ticks': 10}}}
                def bind(_rows, **kwargs):
                    self.assertTrue(kwargs['after'])
                    if changed:
                        run.proof['application_processes']['cid']['start_ticks'] += 1
                def snapshot_after_idle(phase):
                    self.assertEqual(phase, 'loaded')
                    run.membership.watch.assert_called_once_with('baseline', reserve=200)
                with patch.object(run, 'memory_running', return_value=[{}]*10), \
                        patch.object(run, 'snapshot', side_effect=snapshot_after_idle), \
                        patch.object(run, 'node_identities'), \
                        patch.object(run, 'bind', side_effect=bind):
                    if changed:
                        with self.assertRaisesRegex(
                                ValueError, 'memory native task/process/runtime identity changed'):
                            run.execute_memory()
                    else:
                        run.execute_memory()
                        self.assertEqual(run.completed, 0)
                        saved = json.loads((run.directory/'benchmark/completed.json').read_bytes())
                        self.assertEqual(saved['application_started'], 10)

    def test_wasmedge_memory_preserves_known_generations_on_failed_rebind(self):
        from modules.benchmarks.wasm_memory import memory_membership

        for complete in (True, False):
            with self.subTest(complete=complete), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), arm='crun-wasmedge', memory=True)
                original = {'pods': {'before': {'sandbox_id': 'first'}}}
                replacement = {'pods': {'after': {'sandbox_id': 'second'}}}
                run.cri = original['pods']
                run.proof = original

                def bind(_rows, *, after):
                    self.assertTrue(after)
                    run.cri = replacement['pods']
                    if not complete:
                        raise ValueError('unfinished native rebind')
                    run.proof = replacement

                with (patch.object(run, 'memory_running', return_value=[{}]*10),
                      patch.object(run, 'snapshot'),
                      patch.object(run, 'node_identities'),
                      patch.object(run, 'bind', side_effect=bind),
                      patch.object(memory_membership, 'binding_matches', return_value=False),
                      self.assertRaises(ValueError)):
                    run.execute_memory()
                self.assertEqual(run.proof, original)
                self.assertEqual(run.cri, {**original['pods'], **replacement['pods']})
                self.assertEqual(run.cleanup_rebind, replacement if complete else None)
                self.assertEqual(run.cleanup_rebind_incomplete, not complete)

    def test_ten_memory_cleanup_proves_all_distinct_generations_and_both_sandbox_ids(self):
        for arm in ('shim-wasmer', 'crun-wasmer', 'crun-python', 'runc-python'):
            initial, _ = self._bind_ten(arm, memory=True)
            for complete in (False, True):
                with (self.subTest(arm=arm, complete=complete),
                      tempfile.TemporaryDirectory() as temp):
                    run = binding_fixture(Path(temp), arm, 10, True)
                    run.attempted = True
                    run.proof = deepcopy(initial)
                    run.cri = run.proof['pods']
                    first = next(iter(run.cri.values()))
                    original = first['sandbox_id']
                    other = 'e'*64

                    def bind(_rows, *, after):
                        self.assertTrue(after)
                        first['sandbox_id'] = other
                        if not complete:
                            raise ValueError('incomplete read')
                        run.proof = deepcopy(run.proof)
                        for tasks in (run.proof['runtime']['shims'],
                                      run.proof['sandbox_processes']):
                            tasks[other] = tasks.pop(original)
                            tasks[other]['start_ticks'] += 1

                    with (patch.object(run, 'memory_running', return_value=[]),
                          patch.object(run, 'snapshot'), patch.object(run, 'node_identities'),
                          patch.object(run, 'bind', side_effect=bind),
                          self.assertRaises(ValueError)):
                        run.execute_memory()
                    self.assertEqual(run.proof, initial)
                    self.assertEqual(run.cleanup_rebind_incomplete, not complete)
                    inventories = [original, other, None]
                    cids = [original, other, None]
                    gone = []

                    def command(_guest, argv, *, payload=None):
                        if argv[2:4] == ('crictl', 'pods'):
                            sid = inventories.pop(0) if inventories else None
                            return json.dumps({'items': [{'id': sid}] if sid else []}).encode()
                        if argv[2:4] == ('crictl', 'ps'):
                            sid = cids.pop(0)
                            row = {'id': 'a'*64, 'podSandboxId': sid}
                            return json.dumps({'containers': [row]}).encode()
                        gone.append(json.loads(payload)['processes'])
                        return json.dumps({'boot_id': UID, 'absent': True, 'alive': []}).encode()

                    with (patch.object(run, 'get_job', return_value=None),
                          patch.object(run, 'pods', return_value=[]),
                          patch.object(run, 'command', side_effect=command),
                          patch.object(run, '_pause')):
                        if complete:
                            run.cleanup()
                            saved = run.directory/'benchmark/cleanup.json'
                            result = json.loads(saved.read_bytes())
                            self.assertEqual(set(result['sandbox_ids']),
                                             set(initial['sandbox_processes']) | {other})
                        else:
                            with self.assertRaisesRegex(ValueError, 'rebind incomplete'):
                                run.cleanup()
                            self.assertNotIn('cleanup.json', run.artifacts)
                    self.assertFalse(inventories or cids)
                    self.assertEqual(len(gone), 2 if complete else 1)
                    for query in gone:
                        self.assertEqual(len(query), 20 if arm in SHIM_ARMS else 30)
                        self.assertEqual(len({row['pid'] for row in query}), len(query))
                    if complete:
                        self.assertNotEqual(gone[0], gone[1])

    def test_memory_hold_requires_the_same_two_log_frames_and_generation(self):
        for fault in ('prefix', 'inode', 'stream', 'omitted', None):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'shim-wasmer', 10, True)
                pod = pod_reply(run)
                original = (b'2026-11-23T12:00:00.000000001Z stdout F Hello, World!\n'
                            b'2026-11-23T12:00:00.000000002Z stdout F Sleeping for 6000 seconds\n')

                def command(_guest, _argv, *, payload):
                    raw = original
                    if run.startup_logs and fault == 'prefix':
                        raw = raw.replace(b'00.000000001', b'00.000000000')
                    if fault == 'stream':
                        raw = raw.replace(b'stdout', b'stderr')
                    return json.dumps({'boot_id': UID, 'path': json.loads(payload)['path'],
                        'bytes': len(raw), 'device': 10, 'inode': 2 if fault == 'inode'
                        and run.startup_logs else 1, 'sha256': hashlib.sha256(raw).hexdigest(),
                        'data': base64.b64encode(raw).decode()}).encode()

                def pair():
                    if fault != 'omitted':
                        run.application_log(pod, stage='started')
                    run.application_log(pod, stage='after')

                with patch.object(run, 'command', side_effect=command):
                    if fault:
                        with self.assertRaises(ValueError):
                            pair()
                    else:
                        pair()
