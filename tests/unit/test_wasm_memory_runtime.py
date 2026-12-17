"""Finite R12 Python/runc control planning and current native identity checks."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel
# pylint: disable=too-many-public-methods
# Loop-local native fixture peers are consumed synchronously inside each subtest.
# pylint: disable=cell-var-from-loop,too-many-lines
from copy import deepcopy
from dataclasses import replace
import json
import io
import hashlib
import base64
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import subprocess
import sys
import shlex
from unittest.mock import Mock, patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration import yaml_io
from modules.benchmarks.execution import BenchmarkFailure
from modules.benchmarks.result_bundle import load_result_bundle
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit import test_kube_kata_runtime

ROOT = Path(__file__).resolve().parents[2]
PIN = {'source_ref': 'docker.io/macko99vu/pythonbase@sha256:'
       'fd610b24a34f7d30d573840fb513f320215ca57d4e75d52bc5abb537a7ef570f',
       'config_digest': 'sha256:'
       '965f6590cfe70f8493822da7a2dbe8dc6633497f1d8edcf50e54ca8844646b70'}
TOKEN = 'a'*32
UID = 'a0000000-0000-0000-0000-000000000001'
REF = '127.0.0.1:15300/r12-python-control@'+PIN['source_ref'].partition('@')[2]
MAPPED_ARMS = ('crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge')
SHIM_ARMS = ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge')
ADDON_ARMS = (*MAPPED_ARMS, *SHIM_ARMS, 'crun-python')


def run_fixture(root):
    from modules.benchmarks.wasm_memory import runtime
    directory = root/TOKEN
    directory.mkdir(mode=0o700)
    (directory/'benchmark').mkdir(mode=0o700)
    return runtime._Run(directory, SimpleNamespace(ssh_key=root/'key', known_hosts=root/'known'),
        SimpleNamespace(vm_id=1, name='controller', ip='192.0.2.1'),
        SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2'), REF, PIN['config_digest'])


def binding_fixture(root, arm, count, memory):
    from modules.benchmarks.wasm_memory import descriptor
    run = run_fixture(root)
    run.arm = arm
    run.count = count
    run.memory = memory
    run.runtime_owner = 'software.module:wasmtime'
    if (count in (10, 400) or memory) and arm in ADDON_ARMS:
        alias = 'r12-wamr' if arm == 'crun-wamr' else 'r12-'+arm
        if arm in SHIM_ARMS:
            alias = 'r12-'+arm.removeprefix('shim-')+'-shim'
        pin = descriptor.IMAGE_PIN if arm == 'crun-python' else descriptor.WAMR_PIN
        digest = pin['source_ref'].partition('@')[2]
        run.reference = f'127.0.0.1:15300/{alias}@{digest}'
        run.config_digest = pin['config_digest']
        run.runtime_owner = 'software.module:'+alias.removeprefix('r12-').removesuffix('-shim')
    run.uid = UID
    run.nodes = {2: {'boot_id': UID, 'node_uid': UID}}
    return run


def job_reply(run):
    record = deepcopy(run.request)
    record['metadata']['uid'] = UID
    return record


def pod_reply(run, index=0, *, phase='Running'):
    identifier = f'{index+10:064x}'
    uid = f'a0000000-0000-0000-0000-{index+10:012d}'
    spec = deepcopy(run.request['spec']['template']['spec'])
    if phase != 'Pending':
        spec['nodeName'] = 'worker'
    status = {'phase': phase}
    if phase == 'Running':
        status['containerStatuses'] = [{'name': 'empty', 'restartCount': 0,
            'containerID': 'containerd://'+identifier, 'state': {'running': {'startedAt': 'now'}}}]
    if phase in ('Succeeded', 'Failed'):
        status['containerStatuses'] = [{'name': 'empty', 'restartCount': 0,
            'containerID': 'containerd://'+identifier,
            'state': {'terminated': {'exitCode': 0 if phase == 'Succeeded' else 1,
                                     'containerID': 'containerd://'+identifier,
                                     'reason': 'Completed' if phase == 'Succeeded' else 'Error'}}}]
    return {'metadata': {'uid': uid, 'name': 'r12-pod-'+str(index), 'labels': run.labels,
                        'namespace': 'default',
                        'annotations': run.request['spec']['template']['metadata'].get(
                            'annotations', {}),
                        'ownerReferences': [{'kind': 'Job', 'name': run.name,
                                             'controller': True, 'uid': UID}]},
            'spec': spec, 'status': status}


def failed_native_replies(run, pod):
    """Exact failed attempt metadata and independently UID-bound raw CRI log bytes."""
    uid = pod['metadata']['uid']
    path = '/var/log/pods/default_'+pod['metadata']['name']+'_'+uid+'/empty/0.log'
    cid = pod['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
    inspect = {'status': {'id': cid, 'metadata': {'name': 'empty', 'attempt': 0},
        'state': 'CONTAINER_EXITED', 'imageRef': run.config_digest, 'logPath': path,
        'labels': {'io.kubernetes.pod.uid': uid, 'io.kubernetes.pod.namespace': 'default'}}}
    raw = b'2026-11-24T00:00:00Z stderr F original runtime failure\n'
    log = {'boot_id': UID, 'path': path, 'bytes': len(raw),
           'sha256': hashlib.sha256(raw).hexdigest(), 'data': base64.b64encode(raw).decode()}
    return json.dumps(inspect).encode(), json.dumps(log).encode(), raw


def prepared(root, *, arm='runc-python'):
    options = test_kube_kata_runtime.KubeKataRuntimeTests().options('runc', metrics=True)
    options.update(kube_deployment='pod', cache_worker=True)
    documents = {
        'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
            'provider': {'name': 'qemu', 'config': {'base_path': str(root/'runtime'),
                'cpu_pin': True, 'delete_on_exit': True, 'guest_release': '22.04'}}},
        'software': {'kind': 'ContinuumSoftware', 'schema_version': 1,
            'software': {'modules': [{'id': 'control', 'type': 'kube_kata',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': options}]}},
        'experiment': {'kind': 'ContinuumExperiment', 'schema_version': 1,
            'use': {'environment': './environment.yaml', 'software': './software.yaml'},
            'run': {'targets': ['infrastructure', 'software', 'benchmark']},
            'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                'resources': {'vms': {'count': 2, 'spec': {
                    'cores': 8, 'memory_gb': 100, 'cpu_quota': 1.0}}}}]},
            'benchmark': {'id': 'r12', 'type': 'wasm_memory',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': {
                    'arm': 'runc-python', 'pods': 10, 'pass': 'startup', 'sleep_time': 60,
                    'image_pins': {'worker': PIN}}}},
    }
    if arm in ('crun-python', 'crun-wamr', 'crun-wasmedge', 'crun-wasmtime', 'crun-wasmer',
               'shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
        from modules.benchmarks.wasm_memory.descriptor import IMAGE_PIN, WAMR_PIN
        from modules.software.wasm_runtime import descriptor
        engine_pins = {
            'crun-python': {'crun_python': descriptor.PYTHON_CRUN_SHA256},
            'crun-wamr': {'crun': descriptor.CRUN_SHA256,
                         'libiwasm': descriptor.LIBRARY_SHA256},
            'crun-wasmedge': {'crun_wasmedge': descriptor.WASMEDGE_CRUN_SHA256,
                             'libwasmedge': descriptor.WASMEDGE_LIBRARY_SHA256},
            'crun-wasmtime': {'crun_wasmtime': descriptor.WASMTIME_CRUN_SHA256,
                             'libwasmtime': descriptor.WASMTIME_LIBRARY_SHA256},
            'crun-wasmer': {'crun_wasmer': descriptor.WASMER_CRUN_SHA256,
                           'libwasmer': descriptor.WASMER_LIBRARY_SHA256},
            'shim-wasmtime': {'shim_wasmtime': descriptor.SHIM_SHA256},
            'shim-wasmer': {'shim_wasmer': descriptor.WASMER_SHIM_SHA256},
            'shim-wasmedge': {'shim_wasmedge': descriptor.WASMEDGE_SHIM_SHA256},
        }[arm]
        if arm.startswith('crun-'):
            engine_pins['libyajl'] = descriptor.YAJL_SHA256
        documents['software']['software']['modules'].append({
            'id': arm.removeprefix('crun-').removeprefix('shim-'), 'type': 'wasm_runtime',
            'assign_to': {'match': {'tier': 'cloud'}}, 'config': {
                name: {'path': str(root/name), 'sha256': digest}
                for name, digest in engine_pins.items()}})
        documents['experiment']['benchmark']['config'].update(
            arm=arm, image_pins={'worker': IMAGE_PIN if arm == 'crun-python' else WAMR_PIN})
    for name, document in documents.items():
        (root/(name+'.yaml')).write_text(yaml.safe_dump(document))
    return prepare_lock(resolve_experiment(root/'experiment.yaml'))


def shim_argv(spec, sid, mutation):
    from modules.benchmarks.wasm_memory import runtime
    argv = [spec['path'], '-namespace', 'k8s.io', '-id', sid,
            '-address', runtime.CONTAINERD]
    if mutation == 'wrong-address':
        argv[-1] = '/run/other.sock'
    if mutation == 'missing-address':
        return argv[:-2]
    if mutation == 'extra-shim-arg':
        argv.append('-debug')
    if mutation == 'wrong-argv0':
        argv[0] = '/other/shim'
    return argv


class WasmMemoryRuntimeTests(unittest.TestCase):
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

    def test_dense_wamr_replay_requires_the_adjacent_exact_controller_read(self):
        from input.configuration.runtime_receipt import canonical_json
        from modules.benchmarks.wasm_memory import dense_memory_replay

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', count=100, memory=True)
            raw, proof, request = b'{"records":[]}', b'{}', b'{"action":"bind"}'
            class_args = ('get', 'runtimeclass', 'crun-wamr', '-o', 'json')
            prefix = 'dense-001.'
            proof_role = prefix+'runtime-proof.json'
            batch = {'native': {'file': 'benchmark/command-0001.stdout',
                         'sha256': hashlib.sha256(raw).hexdigest()},
                     'proof': {'file': 'benchmark/'+proof_role,
                         'sha256': hashlib.sha256(proof).hexdigest()}}
            files = {'command-0001.stdin': request, 'command-0001.stdout': raw,
                     'command-0001.stderr': b'', 'command-0002.stdout': proof,
                     'command-0002.stderr': b'', proof_role: proof}
            inputs = SimpleNamespace(read=lambda role, _cap=None: files[role])
            inputs.native = lambda *args, **kwargs: dense_memory_replay.Inputs.native(
                inputs, *args, **kwargs)
            command = dense_memory_replay._DENSE_COMMAND
            controller = [*dense_memory_replay.memory_clock.KUBE, *class_args]
            initial = {'command-0001': {'argv': list(command), 'vm_id': 2, 'returncode': 0}}
            lookup = {'argv': controller, 'vm_id': 1, 'returncode': 0}

            def binding(rows, name, *, after):
                self.assertEqual((rows, name, after), ([], prefix, False))
                self.assertEqual(run.command(run.worker, command, payload=request), raw)
                self.assertEqual(run.kube(*class_args), proof)
                self.assertEqual(run.save(proof_role, canonical_json({})), proof)
                return SimpleNamespace(cri={}, proof={}), batch['native']

            with patch.object(run, 'dense_binding', side_effect=binding):
                answer = dense_memory_replay._binding(inputs,
                    {**initial, 'command-0002': lookup}, run, batch, [], prefix=prefix, after=False)
                self.assertEqual(answer[:2], ('command-0001', 'command-0002'))
                for bad in ({'command-0003': lookup},
                            {'command-0002': {**lookup, 'vm_id': 2}},
                            {'command-0002': {**lookup, 'argv': controller[:-1]}}):
                    with self.subTest(bad=bad), self.assertRaises((KeyError, ValueError)):
                        dense_memory_replay._binding(inputs, {**initial, **bad}, run, batch,
                                                     [], prefix=prefix, after=False)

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

    def test_wasmedge_memory_admits_only_ten_and_requires_exact_oci_hold(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        options = {**descriptor.MEMORY_OPTIONS, 'arm': 'crun-wasmedge',
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for changes in ({'pods': 100}, {'pods': 400}, {'sleep_time': 60}):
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
                self.assertTrue(memory_membership.binding_matches(arm, before, after, runtime_owner=owner))
                for raw in ('no library', f'1000-2000 r-xp 00000000 00:09 100 {library}\n',
                            engine['maps']+f'2000-3000 r--p 00000000 00:08 100 /foreign/{spec["library"]}\n'):
                    bad = deepcopy(after)
                    bad['application_processes'][cid][key]['maps'] = raw
                    with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, label+' mapping'):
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
                changed_class['runtime_class']['metadata']['uid'] = 'f0000000-0000-0000-0000-000000000001'
                self.assertFalse(memory_membership.binding_matches(
                    arm, before, changed_class, runtime_owner=owner))
                with self.assertRaisesRegex(ValueError, 'native process batch size'):
                    memory_membership.binding_matches(arm, before, after, runtime_owner=owner, expected_count=8)

    def test_wasmtime_memory10_binds_its_stock_case_and_native_hold(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime

        arm = 'crun-wasmtime'
        options = {**descriptor.MEMORY_OPTIONS, 'arm': arm,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'pods': 100}, {'pods': 400}, {'sleep_time': 60}, {'arm': 'unknown'}):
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

    def test_ten_memory_cases_select_the_startup_route_and_stock_metrics(self):
        from input.configuration.runtime_receipt import canonical_json
        from modules.benchmarks.wasm_memory import descriptor, memory_membership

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
                for count in (100, 400):
                    with self.assertRaises(ValueError):
                        descriptor.resolve_options({**options, 'pods': count}, 'fixture', 'config')
                for kind, name in start['use'].items():
                    profile = root/'.continuum/configs/profiles'/kind/(name+'.yaml')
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
                    changed = json.loads(lock.serialized)
                    payload = changed['payload']
                    control, _ = payload['settings']['software']['modules']
                    control['config']['resource_metrics']['kubelet_insecure_tls'] = 1
                    changed['payload_sha256'] = hashlib.sha256(canonical_json(payload)).hexdigest()
                    raw = canonical_json(changed)+b'\n'
                    portable['lock_sha256'] = 'sha256:'+hashlib.sha256(raw).hexdigest()
                    with self.assertRaisesRegex(ValueError, 'locked Metrics Server'):
                        memory_membership._locked_owner(lambda _name: raw, portable)
                    software = yaml.safe_load(profile.read_bytes())
                    cohort = software['software']['modules'][0]['config']
                    cohort['resource_metrics']['kubelet_insecure_tls'] = False
                    profile.write_text(yaml.safe_dump(software))
                    with self.assertRaisesRegex(ValueError, 'stock Metrics'):
                        altered = prepare_lock(resolve_experiment(case))
                        load_benchmark_runtime(altered, repo_root=ROOT)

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
        for arm in ('crun-wasmtime', 'runc-python'):
            with (self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary):
                run = replace(run_fixture(Path(temporary)), arm=arm, memory=True,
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
                pause.assert_called_once_with(.5)
                self.assertEqual([call.args[1][3] for call in native.call_args_list],
                                 ['pods', 'pods', 'ps'])
                self.assertEqual(native.call_args.args[1],
                                 ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json'))
                self.assertNotIn('cleanup.json', run.artifacts)

    def test_private_dense_loaded_phase_uses_its_bounded_extended_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            dense = replace(run, count=100, memory=True)
            private = replace(dense, dense_producer=True)
            for ordinary in (run, dense, replace(run, dense_producer=True)):
                self.assertEqual(ordinary.memory_sample_contract('loaded'), (110, 16))
            self.assertEqual(private.memory_sample_contract('baseline'), (80, 16))
            self.assertEqual(private.memory_sample_contract('loaded'), (160, 19))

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
        for changes in ({'pods': 401}, {'arm': 'crun-python'}, {'sleep_time': 60}):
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
            runtime.job('owned', {}, 'worker', REF, arm='crun-wasmtime', count=400, memory=True)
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
            with self.assertRaisesRegex(ValueError, 'requires stock or exact private'):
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
            self.assertTrue(load_software_runtimes(private.experiment, private.plan, repo_root=ROOT))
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

    def test_wamr_four_hundred_replay_requires_contiguous_container_absence_receipt(self):
        from modules.benchmarks.wasm_memory import dense_memory_replay

        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), arm='crun-wamr', count=400, memory=True)
            labels = {role: f'command-{idx:04d}' for idx, role in
                      enumerate(('job', 'pods', 'sandboxes', 'containers'), 2)}
            labels['processes'] = []
            profile = {'pods': {'poduid': {'sandbox_id': 'known-sid', 'container_id': 'known-cid'}}}
            replies = {labels['job']: b'', labels['pods']: b'{"items":[]}',
                       labels['sandboxes']: b'{"items":[]}',
                       labels['containers']: b'{"containers":[]}'}
            reads = []

            def native(_ledger, label, guest, argv, **_kwargs):
                reads.append((label, guest, argv))
                return replies[label]

            archive = SimpleNamespace(document=lambda _role: {'batches': []}, native=native)
            replay = dense_memory_replay._400_absence
            replay(archive, {}, run, 'command-0001', labels, profile)
            self.assertEqual(reads[-1], (labels['containers'], run.worker,
                                        ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json')))
            replies[labels['containers']] = b'{"containers":[{"id":"known-cid","labels":{}}]}'
            with self.assertRaisesRegex(ValueError, 'scoped container'):
                replay(archive, {}, run, 'command-0001', labels, profile)
            with self.assertRaisesRegex(ValueError, 'scope differs'):
                replay(archive, {}, run, 'command-0001',
                       {key: val for key, val in labels.items() if key != 'containers'}, profile)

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

    def test_private_wamr_producer_admits_exact_400_memory_only(self):
        from modules.benchmarks.wasm_memory import dense_producer_replay, descriptor, runtime
        from modules.runtime_dispatch import software_action_groups
        from modules.software.kube_kata import metrics
        from modules.software.kube_kata import runtime as kube_kata

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root, arm='crun-wamr')
            case_path, software_path = root/'experiment.yaml', root/'software.yaml'
            env_path = root/'environment.yaml'
            environment = yaml.safe_load(env_path.read_bytes())
            environment['provider']['config']['registry_port'] = 15300
            env_path.write_text(yaml.safe_dump(environment))
            case = yaml.safe_load(case_path.read_bytes())
            case['benchmark']['config'] = {
                **descriptor.MEMORY_OPTIONS, 'arm': 'crun-wamr', 'pods': 400,
                'image_pins': {'worker': descriptor.WAMR_PIN}}
            software = yaml.safe_load(software_path.read_bytes())
            config = software['software']['modules'][0]['config']
            config['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
            config['resource_metrics'][metrics.R12_DENSE_400_OPTION] = True
            config['image_pins']['metrics-server'] = {
                'source_ref': 'oci-archive:/tmp/private-400.oci.tar@'
                              +metrics.R12_DENSE_400_CAPTURE_LEAF,
                'config_digest': metrics.R12_DENSE_400_CAPTURE_CONFIG}
            case_path.write_text(yaml.safe_dump(case))
            software_path.write_text(yaml.safe_dump(software))
            current = prepare_lock(resolve_experiment(case_path))
            self.assertEqual(load_benchmark_runtime(current, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            group = software_action_groups(current.experiment, current.plan)
            module, addon = current.experiment.software
            actions, = (entries for owner, entries in group.items() if owner.id == module.id)
            kube_kata.preflight(current.experiment, current.plan, module, actions)
            executable = json.loads(current.serialized)
            provider = current.experiment.provider.config
            port = provider['registry_port']
            binding = SimpleNamespace(arm='crun-wamr', count=400, nodes={1: {}, 2: {}},
                controller=SimpleNamespace(ip='192.168.190.2'),
                worker=SimpleNamespace(ip='192.168.190.3'))
            invocation = {'kind': 'ContinuumInvocation', 'registry_port': port,
                          'workspace': provider['base_path'],
                          'reserved_ips': ['192.168.190.2', '192.168.190.3']}
            inputs = SimpleNamespace(document=lambda role, *_args:
                executable if role == 'experiment.lock' else invocation,
                read=lambda *_args: b'192.168.190.2 ssh-ed25519 key\n'
                                    b'192.168.190.3 ssh-ed25519 key\n')
            reference, capture = dense_producer_replay._scope(inputs, binding)
            self.assertEqual(reference, f'127.0.0.1:{port}/metrics-server@'
                             +metrics.R12_DENSE_400_CAPTURE_LEAF)
            self.assertTrue(capture[metrics.R12_DENSE_400_OPTION])
            binding.count = 100
            with self.assertRaisesRegex(ValueError, 'arm or density'):
                dense_producer_replay._scope(inputs, binding)
            forbidden = replace(module, config={**module.config, 'resource_metrics': {
                'kubelet_insecure_tls': True, 'r12_dense_selection_capture': True}})
            with self.assertRaisesRegex(ValueError, 'WAMR memory requires stock Metrics Server'):
                runtime.planned_scope(replace(current.experiment, software=(forbidden, addon)),
                                      current.plan)
            case['benchmark']['config']['pods'] = 100
            case_path.write_text(yaml.safe_dump(case))
            wrong_count = prepare_lock(resolve_experiment(case_path))
            with self.assertRaisesRegex(ValueError, '400-Pod'):
                load_software_runtimes(wrong_count.experiment, wrong_count.plan, repo_root=ROOT)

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

    @staticmethod
    def _worker_headroom():
        from modules.benchmarks.wasm_memory import dense_capacity

        paths = ['/kubepods.slice', '/system.slice/kubelet.service',
                 '/system.slice/containerd.service']
        return {'filesystems': {path: {'bytes': 800 * 1024**2, 'inodes': 12000,
                    'device': 1} for path in dense_capacity.FILESYSTEMS},
            'paths': paths, 'groups': {path: {'current': 60, 'max': '2000'}
                                      for path in [*paths, '/system.slice']},
            'task_current': 555, 'task_limit': 99999}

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

        observed = self._bind_ten('runc-python', dense=True, realistic=True, cohort=400,
                                  memory=True)
        self.assertEqual(observed['records'], 59)
        self.assertLess(observed['decoded_bytes'], 1024**2)
        self.assertLess(observed['receipt_bytes'], runtime.NATIVE_STREAM_LIMIT)
        self.assertLess(100 * observed['artifact_bytes'],
                        runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES)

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
                observed.proof['application_processes']['a'*64]['start_ticks'] = 78
                with self.assertRaisesRegex(ValueError, 'native container or process binding'):
                    run.dense_memory_rebind(rows)
                self.assertEqual(run.dense_batches, [initial])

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
                self.assertEqual(call.call_args.kwargs, {'stream_limit': runtime.NATIVE_STREAM_LIMIT,
                                                         'stdout_limit': limit})
                with self.assertRaisesRegex(ValueError, 'native receipt bound'):
                    run.command(run.worker, ('other',), producer=True)
                self.assertEqual(call.call_args.kwargs, {'stream_limit': runtime.NATIVE_STREAM_LIMIT})
            self.assertEqual(run.dense_close_reserve(), runtime.DENSE_MEMORY_PHASE_CLOSE_SECONDS+20)
            run.producer_bytes = metrics_producer.DENSE_BYTE_LIMIT-metrics_producer.DENSE_RESERVE
            with self.assertRaisesRegex(ValueError, 'producer receipt bound'):
                run.save('overflow.json', b'{}', producer=True)
            run.save(metrics_producer.DENSE_ROLE, b'{"capture_status":"held"}', producer=True)
            self.assertIn(metrics_producer.DENSE_ROLE, run.artifacts)

    def test_private_400_prefix_bounds_preserve_the_ordinary_native_budget(self):
        from modules.benchmarks.wasm_memory import dense_memory_replay, metrics_producer, runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), count=400, memory=True, dense_producer=True)
            named = metrics_producer.PREFIX_COMMAND
            ordinary = runtime.NATIVE_STREAM_LIMIT
            wide = metrics_producer.DENSE_400_PREFIX_LIMIT + 4097
            self.assertEqual(run.memory_sample_contract('loaded'), (160, 19))
            self.assertEqual(replace(run, dense_producer=False).memory_sample_contract('loaded'),
                             (110, 16))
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
            binding = dense_memory_replay._private_400_wide_roles
            self.assertEqual(binding(inputs, {role: wide}, run.worker.vm_id), {role})
            for altered in ({'argv': ['other']}, {'vm_id': run.controller.vm_id}):
                with patch.dict(ledger[0], altered), self.assertRaisesRegex(
                        ValueError, 'outside the scoped prefix roles'):
                    binding(inputs, {role: wide}, run.worker.vm_id)
            result['artifacts'][role]['path'] = 'benchmark/foreign.stdout'
            with self.assertRaisesRegex(ValueError, 'producer artifact path differs'):
                binding(inputs, {role: wide}, run.worker.vm_id)
            native_bytes = run.native_bytes
            run.producer_bytes = metrics_producer.DENSE_400_BYTE_LIMIT-metrics_producer.DENSE_RESERVE
            with self.assertRaisesRegex(ValueError, 'producer receipt bound'):
                run.save('overflow.json', b'{}', producer=True)
            run.save(metrics_producer.DENSE_ROLE, b'{"capture_status":"held"}', producer=True)
            self.assertEqual(run.native_bytes, native_bytes)

    def test_private_400_only_accepts_a_final_exact_file_limit_marker(self):
        from modules.benchmarks.wasm_memory import dense_producer_replay
        row = b'{"kind":"metrics_capture_limit"}\n'
        after = SimpleNamespace(identity={}, body=row)
        *_, report = dense_producer_replay._decode_ledger(after, '', dense_400=True)
        self.assertTrue(report['file_limit'])
        extra = b'{"kind":"metrics_capture_limit","extra":0}\n'
        for raw, dense in ((row, False), (row+row, True), (extra, True)):
            after.body = raw
            with self.subTest(raw=raw, dense=dense), self.assertRaisesRegex(
                    ValueError, 'capture file limit misplaced'):
                dense_producer_replay._decode_ledger(after, '', dense_400=dense)

    def test_private_400_scrape_preserves_a_larger_decoder_body(self):
        import gzip
        from modules.benchmarks.wasm_memory import dense_producer_replay

        endpoint = 'https://192.0.2.2:10250/metrics/resource'
        body = b'# ' + b'x'*(128*1024) + b'\nnode_memory_working_set_bytes 8\n'
        row = {'status': 'decoder_input', 'request_time_ns': 1, 'observed_time_ns': 2,
               'ordinal': 1, 'node': 'worker', 'node_uid': UID, 'http_status': 200,
               'endpoint': endpoint, 'decoder_input_bytes': len(body),
               'decoder_input_sha256': hashlib.sha256(body).hexdigest(),
               'decoder_input_gzip': base64.b64encode(gzip.compress(body)).decode()}
        identity = {'node': 'worker', 'node_uid': UID}
        large = dense_producer_replay._scrape(row, identity, endpoint, 1, dense_400=True)
        self.assertIn(('node_memory_working_set_bytes', '', '', ''), large['series'])
        with self.assertRaisesRegex(ValueError, 'decoder input bytes differ'):
            dense_producer_replay._scrape(row, identity, endpoint, 1)

    def test_dense_portable_samples_replay_both_exact_active_guards(self):
        from modules.benchmarks.wasm_memory import dense_memory_replay as replay
        from input.configuration.runtime_receipt import canonical_json
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.count, run.memory, run.uid = 100, True, UID
            data = run.request
            data['metadata']['uid'] = UID
            data['status'] = {'active': 100}
            roles = ('node', 'pods', 'free', 'meminfo')
            sample = {'raw_commands': {role: {'receipt': f'command-{number:04d}'}
                                       for number,role in enumerate(roles, 12)}}
            checks = {'before_loaded': {'pods_receipt': 'command-0010'},
                      'after_loaded': {'job_receipt': 'command-0017'}}
            calls = []
            current = {'command-0011': 100, 'command-0016': 100}

            def native(_ledger, label, guest, argv):
                self.assertEqual(guest, run.controller)
                self.assertEqual(tuple(argv), tuple(replay._job_args(run)))
                calls.append(label)
                return canonical_json({**data, 'status': {'active': current[label]}})

            inputs = SimpleNamespace(native=native)
            replay._sample_guards(inputs, {}, run, [sample], checks)
            self.assertEqual(calls, ['command-0011', 'command-0016'])
            current['command-0016'] = 99
            with self.assertRaisesRegex(ValueError, 'active count differs'):
                replay._sample_guards(inputs, {}, run, [sample], checks)
            sample['raw_commands']['pods']['receipt'] = 'command-0014'
            with self.assertRaisesRegex(ValueError, 'guard order differs'):
                replay._sample_guards(inputs, {}, run, [sample], checks)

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

    def test_wasmedge_startup100_only_admits_exact_case_and_stock_dense_profile(self):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        arm = 'crun-wasmedge'
        options = {**descriptor.OPTIONS, 'arm': arm, 'pods': 100,
                   'image_pins': {'worker': descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'pods': 401}, {'pods': True}, {'sleep_time': 6000},
                       {'pass': 'memory', 'sleep_time': 6000},
                       {'image_pins': {'worker': PIN}}):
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
                    patch.object(runtime._Run, 'command', return_value=b'{"records":[]}') as command,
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

    def _check_scoped_startup100(self, arm, library_bytes):
        from modules.benchmarks.wasm_memory import descriptor, runtime
        native_python = arm == 'crun-python'
        shim = runtime.wamr.check_runtime.shim_spec(arm) if arm.startswith('shim-') else None
        options = {**descriptor.OPTIONS, 'arm': arm, 'pods': 100,
                   'image_pins': {'worker': descriptor.IMAGE_PIN if native_python
                                  else descriptor.WAMR_PIN}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for change in ({'pods': 401}, {'pods': True},
                       {'pass': 'memory', 'sleep_time': 6000},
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

    def test_shipped_wamr_cases_use_existing_private_software_and_wasi(self):
        from modules.benchmarks.wasm_memory import (
            dense_memory_replay, memory_clock, memory_membership, runtime,
        )
        from modules.benchmarks.wasm_memory.descriptor import WAMR_PIN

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
                        dense_result = {'procedure_id': 'wasm_memory',
                            'resolved_inputs': {'arm': 'crun-wamr', 'pods': count,
                                                'pass': 'memory', 'sleep_time': 6000},
                            'counts': {'applications.requested': count,
                                       'applications.started': count,
                                       'applications.completed': 0,
                                       'runtime.bound_sandboxes': count},
                            'placements': [{'role': 'worker', 'vm_id': 2,
                                            'guest_name': 'cloud2_user', 'runtime_node': 'cloud2user'}],
                            'observed_images': [{'role': 'worker', 'vm_id': 2, **WAMR_PIN,
                                'manifest_digest': WAMR_PIN['source_ref'].partition('@')[2],
                                'staged_ref': WAMR_PIN['source_ref']}]}
                        dense_result.update({key: {'status': 'succeeded'} for key
                            in ('outcome', 'workload_cleanup', 'deployment_teardown')})
                        raw_lock = lock.serialized
                        dense_result['lock_sha256'] = 'sha256:'+hashlib.sha256(raw_lock).hexdigest()
                        dense_inputs = SimpleNamespace(count=count, result=dense_result,
                            private_400=False, read=lambda _role: raw_lock)
                        self.assertEqual(dense_memory_replay._scope(dense_inputs)[-1],
                                         'software.module:wamr')
                        changed = json.loads(raw_lock)
                        addons = changed['payload']['settings']['software']['modules']
                        addons[1]['config']['libiwasm']['sha256'] = '0'*64
                        changed['payload_sha256'] = hashlib.sha256(runtime.canonical_json(
                            changed['payload'])).hexdigest()
                        raw_lock = runtime.canonical_json(changed)+b'\n'
                        dense_result['lock_sha256'] = 'sha256:'+hashlib.sha256(raw_lock).hexdigest()
                        with self.assertRaises(ValueError):
                            dense_memory_replay._scope(dense_inputs)
            module, addon = lock.experiment.software
            private = replace(module, config={**module.config, 'resource_metrics': {
                'kubelet_insecure_tls': True, 'r12_dense_400_selection_capture': True}})
            with self.assertRaisesRegex(ValueError, 'WAMR memory requires stock Metrics Server'):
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

    def test_wamr_executable_requires_stable_exact_installed_inode_for_both_paths(self):
        from modules.benchmarks.wasm_memory import runtime
        metadata = {'device': 64768, 'inode': 6981769, 'bytes': 3503016,
                    'mode': 0o100755, 'mtime_ns': 100, 'ctime_ns': 100}
        for path in (runtime.wamr.PREFIX+'/bin/crun', '/'):
            record = {'boot_id': UID, 'host_pid': 1000, 'namespace_pid': 1,
                      'start_ticks': 10, 'cgroup': '0::/kubepods/'+('c'*64),
                      'cmdline_sha256': 'b'*64, 'executable': path,
                      'executable_sha256': runtime.wamr_descriptor.CRUN_SHA256}
            stamp = {key: record[key] for key in ('boot_id', 'host_pid', 'namespace_pid',
                                                 'start_ticks', 'cgroup', 'cmdline_sha256')}
            record['executable_file'] = {'installed_path': runtime.wamr.PREFIX+'/bin/crun',
                'installed_sha256': runtime.wamr_descriptor.CRUN_SHA256,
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
        import io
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
                'sha256': runtime.wamr_descriptor.SHIM_SHA256,
                'host_pid_namespace': True,
                'argv': ['shim', '-namespace', 'k8s.io', '-id', sid]}}}
        sandbox = {sid: {'boot_id': UID, 'host_pid': 200, 'start_ticks': 20,
                        'executable': runtime.wamr.check_runtime.SHIM_PATH,
                        'executable_sha256': runtime.wamr_descriptor.SHIM_SHA256}}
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
                        patch.object(sys, 'stdout', output), self.assertRaises(SystemExit) as exited:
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

    def test_success_requires_a_guarded_delete_before_absence(self):
        for count in (10, 100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), uid=UID, count=count, attempted=True)
                with (patch.object(run, 'get_job', return_value=None),
                      patch.object(run, 'kube') as delete):
                    with self.assertRaisesRegex(ValueError, 'Job disappeared'):
                        run.cleanup(require_delete=True)
                    self.assertNotIn('cleanup.json', run.artifacts)
                    delete.assert_not_called()

    def test_first_container_id_is_stable_while_waiting_for_other_pods(self):
        for memory, count in ((False, 10), (True, 10), (True, 100)):
            with (self.subTest(memory=memory, count=count),
                  tempfile.TemporaryDirectory() as temporary):
                run = replace(run_fixture(Path(temporary)), memory=memory, uid=UID, count=count)
                running = pod_reply(run)
                pending = pod_reply(run, 1, phase='Pending')
                run.check_pods([running, pending])
                other = deepcopy(running)
                other['status']['containerStatuses'][0]['containerID'] = 'containerd://'+'f'*64
                for first in (other, pod_reply(run, phase='Pending')):
                    with self.assertRaises(ValueError):
                        run.check_pods([first, pod_reply(run, 1)])
                ran = pod_reply(run, 1, phase='Succeeded')
                ran['status']['phase'] = 'Pending'
                with self.assertRaises(ValueError):
                    run.check_pods([running, ran])
                restarted = pod_reply(run, 1)
                restarted['status']['containerStatuses'][0]['lastState'] = {'terminated': {}}
                with self.assertRaises(ValueError):
                    run.check_pods([running, restarted])
                run.check_pods([running, pod_reply(run, 1)])

    def test_job_status_rejects_invalid_counts_failed_conditions_and_early_success(self):
        for memory in (False, True):
            with tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), memory=memory)
                record = job_reply(run)
                for state in ({'succeeded': 1}, {'succeeded': 0.0}, {'failed': False},
                              {'failed': 0.0}, {'active': False}, {'active': 10.0},
                              {'conditions': [{'type': 'Failed', 'status': True}]},
                              {'conditions': [{'type': 'FailureTarget', 'status': 'True'}]},
                              {'conditions': [{'type': 'Complete', 'status': 'True'}]}):
                    record['status'] = state
                    with self.subTest(memory=memory, state=state), self.assertRaises(ValueError):
                        if memory:
                            with patch.object(run, 'get_job', return_value=record):
                                run.memory_job()
                        else:
                            run.job_completions(record)

    def test_cleanup_rejects_mismatched_deletion_even_if_job_then_disappears(self):
        for count in (10, 100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = replace(run_fixture(Path(temporary)), uid=UID, count=count, attempted=True)
                bad = json.dumps({'kind': 'Job', 'metadata': {'uid': 'other'}}).encode()
                with patch.object(run, 'get_job', side_effect=[job_reply(run), None, None]), \
                        patch.object(run, 'kube', return_value=bad) as delete, \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'command', side_effect=[
                            b'{"items":[]}', b'{"containers":[]}']):
                    with self.assertRaisesRegex(ValueError, 'deletion UID'):
                        run.cleanup()
                    self.assertNotIn('cleanup.json', run.artifacts)
                    if count == 10:
                        with self.assertRaisesRegex(ValueError, 'initial binding incomplete'):
                            run.cleanup()
                        self.assertNotIn('cleanup.json', run.artifacts)
                    else:
                        run.cleanup()
                        self.assertIn('cleanup.json', run.artifacts)
                    delete.assert_called_once()

    def test_cleanup_requires_real_inventory_lists_and_no_extra_attempts(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = replace(run_fixture(Path(temporary)), uid=UID)
            run.pod_uids = {f'pod-{n}': f'uid-{n}' for n in range(run.count)}
            extra = pod_reply(run)
            with self.assertRaisesRegex(ValueError, 'additional Pod'):
                run.check_pods([extra], deleting=True)
            self.assertNotIn(extra['metadata']['name'], run.pod_uids)
            for raw in (b'{"items":{}}', b'{"items":""}', b'{"items":false}', b'{"items":null}'):
                with self.subTest(raw=raw), patch.object(run, 'command', return_value=raw):
                    with self.assertRaisesRegex(ValueError, 'sandbox inventory'):
                        run._worker_sandboxes()
                    with self.assertRaisesRegex(ValueError, 'unexpected Pod'):
                        run.pods(deleting=True)
                    with patch.object(run, 'get_job', return_value=None), \
                            self.assertRaisesRegex(ValueError, 'preexisting labelled'):
                        run.execute()
                    self.assertFalse(run.attempted)

    def test_cleanup_accepts_only_consistent_ordered_live_pid_subsets(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.nodes = {2: {'boot_id': UID}}
            query = json.dumps({'action': 'gone', 'processes': [
                {'pid': pid, 'start_ticks': 100+pid} for pid in (1, 2, 2, 3)]}).encode()
            for absent, alive, expected in (
                    (True, [], True), (False, [1, 2, 2], False), (False, [2, 3], False),
                    (True, [3], None), (False, [], None), (1, [], None), (True, {}, None),
                    (False, [True], None), (False, [1.0], None), (False, [2, 2, 2], None),
                    (False, [3, 1], None), (False, [4], None)):
                reply = json.dumps({'boot_id': UID, 'absent': absent, 'alive': alive}).encode()
                with self.subTest(reply=reply), patch.object(run, 'command', return_value=reply):
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, 'process absence'):
                            run._processes_gone(query, grouped=True)
                    else:
                        self.assertIs(run._processes_gone(query), expected)

    def test_cleanup_uses_uid_precondition_and_waits_for_all_owned_sandboxes(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid, run.attempted = UID, True
            run.proof, _ = self._bind_ten('runc-python')
            run.cri = run.proof['pods']
            run.pod_uids = {f'pod-{n}': uid for n, uid in enumerate(run.cri)}
            run.nodes = {run.worker.vm_id: {'boot_id': UID}}
            seen = []
            reply = {'kind': 'Status', 'status': 'Success', 'details': {'uid': UID}}
            def command(_guest, argv, **_kwargs):
                seen.append(argv)
                if argv[2:4] == ('crictl', 'ps'):
                    return b'{"containers":[]}'
                if argv[2:4] == ('crictl', 'pods'):
                    late = {'id': 'a'*64, 'metadata': {
                        'namespace': 'default', 'name': run.name+'-other'}}
                    owned = {'id': 'a'*64, 'metadata': {'uid': next(iter(run.cri))}}
                    return json.dumps({'items': ([owned], [late], [])[len(seen)-1]}).encode()
                return json.dumps({'boot_id': UID, 'absent': True, 'alive': []}).encode()
            with patch.object(runtime._Run, 'get_job', side_effect=[job_reply(run), *[None]*3]), \
                    patch.object(runtime._Run, 'pods', return_value=[]), \
                    patch.object(runtime._Run, 'kube',
                                 return_value=json.dumps(reply).encode()) as delete, \
                    patch.object(runtime._Run, 'command', side_effect=command), \
                    patch.object(runtime.time, 'sleep'):
                run.cleanup()
            self.assertEqual(len(seen), 5)
            self.assertEqual(seen[-2][2:4], ('crictl', 'ps'))
            self.assertEqual(json.loads(delete.call_args.kwargs['payload'])['preconditions'],
                             {'uid': UID})
            self.assertIn('cleanup.json', run.artifacts)

    def test_shim_cleanup_counts_shared_sandbox_daemon_once(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.arm, run.uid, run.attempted = 'shim-wasmtime', UID, True
            run.nodes = {2: {'boot_id': UID}}
            run.proof, _ = self._bind_ten(run.arm)
            run.cri = run.proof['pods']
            run.pod_uids = {f'pod-{n}': uid for n, uid in enumerate(run.cri)}
            def command(_guest, argv, *, payload=None, **_kwargs):
                if argv[2:4] == ('crictl', 'pods'):
                    return b'{"items":[]}'
                if argv[2:4] == ('crictl', 'ps'):
                    return b'{"containers":[]}'
                request = json.loads(payload)
                self.assertEqual(request['processes'], [
                    {'pid': base+i, 'start_ticks': ticks+i}
                    for base, ticks in ((1000, 10), (2000, 20)) for i in range(10)])
                return json.dumps({'boot_id': UID, 'absent': True, 'alive': []}).encode()
            with patch.object(runtime._Run, 'get_job', return_value=None), \
                    patch.object(runtime._Run, 'pods', return_value=[]), \
                    patch.object(runtime._Run, 'command', side_effect=command):
                run.cleanup()
            self.assertIn('cleanup.json', run.artifacts)

    def test_primary_failure_and_cleanup_uncertainty_are_independent(self):
        from modules.benchmarks.wasm_memory import runtime
        timeout = subprocess.TimeoutExpired(['ssh', '-i', '/private/owner-key'], 35)
        for primary, detail in (
            (RuntimeError('lost create reply'), 'lost create reply'),
            (runtime.execution.CaptureFailure(timeout, b'', b''),
             'Scoped benchmark command timed out'),
        ):
            with self.subTest(primary=primary):
                self._unconfirmed_create(primary, detail)

    def test_interrupted_clock_write_preserves_failed_creation_and_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        primary = RuntimeError('lost create reply')
        with patch.object(runtime.startup_clock.Capture, 'save', side_effect=KeyboardInterrupt):
            self._unconfirmed_create(primary, 'lost create reply')
        self.assertIn('KeyboardInterrupt', str(getattr(primary, '__notes__', ())))

    def _unconfirmed_create(self, primary, detail):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock = prepared(root)
            run = run_fixture(root)
            (run.directory/'benchmark').rmdir()
            image = SimpleNamespace(immutable_ref=REF, identity=SimpleNamespace(
                config_digest=PIN['config_digest'],
                manifest_digest=PIN['source_ref'].split('@')[1]))
            def execute():
                run.attempted = True
                raise primary
            with patch.object(runtime.shared, '_bound_images', return_value=(
                    {1: run.controller, 2: run.worker}, {'worker': (None, image)})), \
                    patch.object(runtime, '_Run', return_value=run), \
                    patch.object(run, 'node_identities'), patch.object(run, 'snapshot'), \
                    patch.object(run, 'command', return_value=b'{"status":{"id":"native"}}'), \
                    patch.object(runtime, 'check_cri_image'), \
                    patch.object(run, 'execute', side_effect=execute), \
                    self.assertRaises(BenchmarkFailure) as caught:
                runtime.run_benchmark(lock.experiment, lock.plan, None, None,
                                      (), None, run.directory)
            self.assertIs(caught.exception.__cause__, primary)
            self.assertEqual(caught.exception.evidence.detail, detail)
            self.assertEqual(caught.exception.evidence.cleanup, 'failed')
            self.assertIn('Unconfirmed create', caught.exception.evidence.cleanup_detail)
            self.assertEqual(caught.exception.evidence.metrics, {'runtime.bound_sandboxes': 0.0})

    def test_normal_completion_publishes_portable_counts_without_timing_metrics(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock = prepared(root)
            run = run_fixture(root)
            (run.directory/'benchmark').rmdir()
            declaration = lock.plan.phases[-1].images[0]
            image = SimpleNamespace(immutable_ref=REF, identity=SimpleNamespace(
                config_digest=PIN['config_digest'],
                manifest_digest=PIN['source_ref'].partition('@')[2]))
            events = []
            def command(_guest, argv, **_kwargs):
                events.append(argv[3])
                if 'commands.jsonl' not in run.artifacts:
                    run.save('commands.jsonl', b'{}\n')
                return json.dumps({'status': {'id': PIN['config_digest'],
                                              'repoDigests': [REF]}}).encode()
            def snapshot(phase):
                events.append(phase)
                run.save(phase+'.json', b'{"synthetic":true}\n')
            def execute():
                events.append('execute')
                snapshot('loaded')
                run.completed = 10
                run.cri = {str(index): {} for index in range(10)}
                for role in ('running.json', 'runtime-proof.json', 'completed.json',
                             'submission.json'):
                    run.save(role, b'{"synthetic":true}\n')
            def cleanup(*, require_delete=False):
                self.assertTrue(require_delete)
                events.append('cleanup')
                run.save('cleanup.json', b'{"synthetic":true}\n')
            with patch.object(runtime.shared, '_bound_images', return_value=(
                    {1: run.controller, 2: run.worker}, {'worker': (declaration, image)})), \
                    patch.object(runtime, '_Run', return_value=run), \
                    patch.object(run, 'node_identities'), \
                    patch.object(run, 'snapshot', side_effect=snapshot), \
                    patch.object(run, 'command', side_effect=command), \
                    patch.object(run, 'execute', side_effect=execute), \
                    patch.object(run, 'cleanup', side_effect=cleanup):
                evidence = runtime.run_benchmark(lock.experiment, lock.plan, None, None,
                                                 (), None, run.directory)
            self.assertEqual(events,
                             ['pull', 'inspecti', 'baseline', 'execute', 'loaded', 'cleanup'])
            (run.directory/'experiment_lock.json').write_bytes(lock.serialized)
            completion = SimpleNamespace(primary_failure=None, benchmark=evidence,
                directory=run.directory, phase_completed='benchmark', cleanup='verified',
                teardown_failure=None, delete_requested=True, run_id=TOKEN,
                lock_sha256=hashlib.sha256(lock.serialized).hexdigest())
            runtime.finalize_result(completion)
            bundle = load_result_bundle(run.directory)
            result = json.loads((run.directory/'result.json').read_bytes())
            self.assertTrue(result['acceptance']['passed'])
            self.assertEqual(result['counts']['applications.completed'], 10)
            self.assertEqual(result['metrics'], {'runtime.bound_sandboxes': 10.0})
            self.assertFalse(any('seconds' in key for key in result['metrics']))
            self.assertTrue(bundle)
            self.assertIn('startup-clock.json', result['expected_artifact_roles'])
            clock = json.loads((run.directory/'benchmark/startup-clock.json').read_bytes())
            self.assertTrue(clock['errors'])
            self.assertIsNone(clock['observer'])
            qualification = json.loads((run.directory/'benchmark/qualification.json').read_bytes())
            self.assertFalse(qualification['scientific_qualified'])
            self.assertFalse(qualification['memory_window_qualified'])

    def test_fixed_native_process_exit_check_uses_start_ticks_not_pid_reuse(self):
        from modules.benchmarks.wasm_memory import runtime
        raw = Path('/proc/self/stat').read_bytes()
        ticks = int(raw[raw.rfind(b')')+2:].split()[19])
        for expected, absent in ((ticks, False), (ticks+1, True)):
            status, output, error = runtime.execution.capture(
                [sys.executable, '-I', '-B', '-c', runtime.NATIVE],
                json.dumps({'action': 'gone', 'processes': [
                    {'pid': os.getpid(), 'start_ticks': expected}]}).encode(), 5)
            self.assertEqual((status, error), (0, b''))
            self.assertEqual(json.loads(output)['absent'], absent)

    def test_running_phase_can_lag_only_an_already_bound_clean_termination(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            active = pod_reply(run)
            done = pod_reply(run, phase='Succeeded')
            transitional = deepcopy(done)
            transitional['status']['phase'] = 'Running'
            uid = active['metadata']['uid']
            run.cri[uid] = {'container_id': f'{10:064x}'}
            self.assertTrue(runtime.running_container(active))
            self.assertFalse(runtime.running_container(transitional))
            for change in ({'exitCode': 1}, {'exitCode': False},
                           {'containerID': 'containerd://'+'b'*64}):
                failed = deepcopy(transitional)
                failed['status']['containerStatuses'][0]['state']['terminated'].update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    run.check_pods([failed])
            run.check_pods([active])
            run.check_pods([transitional])
            with self.assertRaisesRegex(ValueError, 'ran again'):
                run.check_pods([active])
            run.check_pods([done])

    def test_running_requires_one_current_container_attempt_on_the_worker(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            for change in ('empty', 'node', 'scheme', 'malformed', 'stopped', 'mixed'):
                row = pod_reply(run)
                states = row['status']['containerStatuses']
                if change == 'empty':
                    states.clear()
                elif change == 'node':
                    del row['spec']['nodeName']
                elif change == 'scheme':
                    states[0]['containerID'] = 'a'*64
                elif change == 'malformed':
                    states[0]['containerID'] = 'containerd://other'
                elif change == 'stopped':
                    states[0]['state'] = {'terminated': {'exitCode': 0}}
                else:
                    states[0]['state']['waiting'] = {}
                with self.subTest(change=change), self.assertRaises(ValueError):
                    run.check_pods([row])
            self.assertFalse(run.pod_uids)

    def test_native_json_rejects_duplicate_keys_and_invalid_return_code_types(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            for status in (False, 0.0):
                with self.subTest(status=status), patch.object(runtime.execution, 'capture',
                        return_value=(status, b'body', b'')), self.assertRaises(ValueError):
                    run.command(run.worker, ('/usr/bin/true',))
            response = b'{"items":[],"items":[{"metadata":{"name":"worker"}}]}'
            with patch.object(run, 'kube', return_value=response), self.assertRaises(ValueError):
                runtime.worker_metrics(run.kube, 'worker', run.deadline, baseline=False)
        with self.assertRaises(ValueError):
            self._bind_ten('runc-python', 'duplicate-config')
        with self.assertRaises(ValueError):
            self._bind_ten('runc-python', 'id-overlap')

    def test_pod_must_have_one_current_job_controller_in_the_default_namespace(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            row = pod_reply(run, phase='Pending')
            row['metadata']['ownerReferences'].append({'kind': 'Test', 'controller': False})
            run.check_pods([row])
            for mutation in ('namespace', 'name', 'duplicate', 'second-controller'):
                bad = deepcopy(row)
                references = bad['metadata']['ownerReferences']
                if mutation == 'namespace':
                    bad['metadata']['namespace'] = 'another'
                elif mutation == 'name':
                    references[0]['name'] = 'another'
                elif mutation == 'duplicate':
                    references.append(deepcopy(references[0]))
                else:
                    references[1]['controller'] = True
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    run.check_pods([bad], deleting=True)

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

    def test_current_pods_refuse_replacement_restarts_and_injected_workloads(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            rows = [pod_reply(run, index) for index in range(10)]
            with patch.object(run, 'command') as native:
                run.check_pods(rows)
            native.assert_not_called()
            for mutation in ('uid', 'restart', 'bool', 'float', 'node', 'image', 'extra', 'init'):
                bad = deepcopy(rows)
                if mutation == 'uid':
                    bad[0]['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
                elif mutation in ('restart', 'bool', 'float'):
                    restarts = {'restart': 1, 'bool': False, 'float': 0.0}
                    bad[0]['status']['containerStatuses'][0]['restartCount'] = restarts[mutation]
                elif mutation == 'node':
                    bad[0]['spec']['nodeName'] = 'foreign'
                elif mutation == 'image':
                    bad[0]['spec']['containers'][0]['image'] = 'foreign:latest'
                elif mutation == 'extra':
                    bad.append(pod_reply(run, 10))
                else:
                    bad[0]['spec']['initContainers'] = [{'name': 'foreign'}]
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    run.check_pods(bad)
            self.assertEqual(len(run.pod_uids), 10)

    def test_failed_pod_diagnostics_wait_for_admission_of_the_entire_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            rows = [pod_reply(run, phase='Failed'), pod_reply(run, 1)]
            rows[1]['metadata']['ownerReferences'][0]['uid'] = 'foreign'
            with patch.object(run, 'command') as native, \
                    self.assertRaisesRegex(ValueError, 'foreign/replaced Pod UID'):
                run.check_pods(rows)
            native.assert_not_called()
            self.assertEqual(run.pod_uids, {})

    def test_owned_failed_pod_diagnostics_precede_unverified_process_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid, run.attempted = UID, True
            run.nodes = {run.worker.vm_id: {'boot_id': UID}}
            first = pod_reply(run, phase='Failed')
            rows = [pod_reply(run, 1, phase='Failed'), first]
            inspect, log, raw = failed_native_replies(run, first)
            events, limits = [], []
            original_deadline = run.deadline
            def capture(argv, _payload, timeout):
                arguments = shlex.split(argv[-1])
                if arguments[2:4] == ['crictl', 'inspect']:
                    self.assertEqual(arguments[-1], '0'*63+'a')
                    events.append('inspect')
                    limits.append(timeout)
                    return 0, inspect, b''
                if arguments[2:4] == ['crictl', 'pods']:
                    events.append('cleanup-pods')
                    return 0, b'{"items":[]}', b''
                if arguments[2:4] == ['crictl', 'ps']:
                    events.append('cleanup-containers')
                    return 0, b'{"containers":[]}', b''
                events.append('log')
                limits.append(timeout)
                return 0, log, b''
            reply = json.dumps(job_reply(run)).encode()
            with patch.object(runtime.execution, 'capture', side_effect=capture):
                with self.assertRaisesRegex(ValueError, 'R12 control: Pod failed or unknown'):
                    run.check_pods(rows)
                self.assertEqual(run.deadline, original_deadline)
                with patch.object(run, 'get_job', side_effect=[job_reply(run), None]), \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'kube', side_effect=lambda *_args, **_kwargs:
                                     events.append('delete') or reply):
                    with self.assertRaisesRegex(ValueError, 'initial binding incomplete'):
                        run.cleanup()
            self.assertEqual(events, ['inspect', 'log', 'delete', 'cleanup-pods',
                                      'cleanup-containers'])
            self.assertTrue(0 < limits[1] <= limits[0] <= 12)
            self.assertEqual((run.directory/'benchmark'/(
                first['metadata']['uid']+'.failed.application.cri')).read_bytes(), raw)
            diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                    .read_bytes())
            self.assertTrue(diagnostic['inspect']['verified'])
            self.assertTrue(diagnostic['log']['captured'])
            self.assertEqual(run.cri, {})
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_failed_diagnostics_preserve_primary_and_independent_missing_or_timeout_results(self):
        from modules.benchmarks.wasm_memory import runtime
        for fault in ('inspect-missing', 'inspect-timeout', 'log-missing'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.uid = UID
                run.nodes = {run.worker.vm_id: {'boot_id': UID}}
                pod = pod_reply(run, phase='Failed')
                inspect, log, _raw = failed_native_replies(run, pod)
                replies = [(0, inspect, b''), (0, log, b'')]
                if fault == 'inspect-missing':
                    replies[0] = (1, b'', b'container no longer exists')
                elif fault == 'inspect-timeout':
                    replies[0] = runtime.execution.CaptureFailure(
                        TimeoutError('inspect timed out'), b'partial', b'timeout diagnostic')
                else:
                    replies[1] = (1, b'', b'log missing')
                deadline = run.deadline
                with patch.object(runtime.execution, 'capture', side_effect=replies) as native, \
                        self.assertRaisesRegex(ValueError, '^R12 control: Pod failed or unknown$'):
                    run.check_pods([pod])
                self.assertEqual(native.call_count, 2)
                self.assertEqual(run.deadline, deadline)
                diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                        .read_bytes())
                self.assertEqual(diagnostic['inspect']['verified'], fault == 'log-missing')
                self.assertEqual(diagnostic['log']['captured'], fault != 'log-missing')
                self.assertIn('command-0001.stderr', run.artifacts)
                self.assertIn('command-0002.stderr', run.artifacts)

    def test_failed_inspect_identity_is_not_inferred_from_the_independent_pod_log(self):
        from modules.benchmarks.wasm_memory import runtime
        for field in ('id', 'uid', 'namespace', 'image', 'attempt', 'logPath'):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.uid = UID
                run.nodes = {run.worker.vm_id: {'boot_id': UID}}
                pod = pod_reply(run, phase='Failed')
                inspect, log, _raw = failed_native_replies(run, pod)
                record = json.loads(inspect)
                status = record['status']
                if field in ('uid', 'namespace'):
                    status['labels']['io.kubernetes.pod.'+field] = 'foreign'
                elif field == 'attempt':
                    status['metadata']['attempt'] = 1
                else:
                    status['imageRef' if field == 'image' else field] = 'foreign'
                with patch.object(runtime.execution, 'capture', side_effect=[
                    (0, json.dumps(record).encode(), b''), (0, log, b'')]), \
                        self.assertRaisesRegex(ValueError, '^R12 control: Pod failed or unknown$'):
                    run.check_pods([pod])
                diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                        .read_bytes())
                self.assertFalse(diagnostic['inspect']['verified'])
                self.assertTrue(diagnostic['log']['captured'])

    def test_failed_diagnostics_share_the_remaining_deadline_and_restore_it(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid = UID
            run.deadline = 105
            now = [100]
            def expired(_argv, _payload, timeout):
                self.assertEqual(timeout, 5)
                now[0] = 105
                raise runtime.execution.CaptureFailure(TimeoutError('elapsed'), b'partial', b'')
            with patch.object(runtime.time, 'monotonic', side_effect=lambda: now[0]), \
                    patch.object(runtime.execution, 'capture', side_effect=expired) as native, \
                    self.assertRaisesRegex(ValueError, '^R12 control: Pod failed or unknown$'):
                run.check_pods([pod_reply(run, phase='Failed')])
            native.assert_called_once()
            self.assertEqual(run.deadline, 105)
            diagnostic = json.loads((run.directory/'benchmark/failed-pod-diagnostics.json')
                                    .read_bytes())
            self.assertIn('elapsed', diagnostic['inspect']['error'])
            self.assertIn('deadline expired', diagnostic['log']['error'])

    def test_create_clock_errors_preserve_ownership_for_cleanup(self):
        from modules.benchmarks.wasm_memory import runtime
        for count in (10, 100, 400):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.count = count
                reply = json.dumps(job_reply(run)).encode()
                with (
                    patch.object(run, 'kube', return_value=reply) as create,
                    patch.object(runtime.time, 'clock_gettime_ns',
                                 side_effect=[OSError('before'), 1, OSError('after')]),
                ):
                    with self.assertRaisesRegex(OSError, 'before'):
                        run.create_job()
                    create.assert_not_called()
                    self.assertFalse(run.attempted)
                    with self.assertRaisesRegex(OSError, 'after'):
                        run.create_job()
                    self.assertTrue(run.attempted)
                    self.assertEqual(run.uid, UID)
                    create.assert_called_once()

    def test_create_submission_binds_exact_command_only_for_published_densities(self):
        from modules.benchmarks.wasm_memory import runtime
        for count, memory in ((10, False), (100, False), (400, False), (10, True)):
            with self.subTest(count=count, memory=memory), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.count, run.memory, run.serial = count, memory, 7
                reply = json.dumps(job_reply(run)).encode()
                with (
                    patch.object(runtime.execution, 'capture', return_value=(0, reply, b'')),
                    patch.object(runtime.time, 'clock_gettime_ns', side_effect=[3, 5]) as stamp,
                ):
                    run.create_job()
                if memory:
                    self.assertNotIn('submission.json', run.artifacts)
                    stamp.assert_not_called()
                    continue
                receipt = json.loads((run.directory/run.artifacts['submission.json']).read_bytes())
                original = (run.directory/run.artifacts['command-0008.stdin']).read_bytes()
                self.assertEqual(receipt['request_sha256'], hashlib.sha256(original).hexdigest())
                self.assertEqual(receipt['job_uid'], UID)
                self.assertEqual((receipt['owner_before_ns'], receipt['owner_after_ns']), (3, 5))
                self.assertEqual(receipt.get('command'), None if count == 100 else 'command-0008')

    def test_create_uid_is_bound_before_any_reread_and_unbound_cleanup_refuses_adoption(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            def reread():
                if not run.attempted:
                    self.assertIsNone(run.uid)
                    return None
                self.assertEqual(run.uid, UID)
                replacement = job_reply(run)
                replacement['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
                return run.check_job(replacement)
            reply = json.dumps(job_reply(run)).encode()
            with patch.object(runtime._Run, 'kube', side_effect=[b'{"items":[]}', reply]), \
                    patch.object(runtime._Run, 'get_job', side_effect=reread):
                with self.assertRaisesRegex(ValueError, 'Job UID'):
                    run.execute()
            run.uid = None
            with patch.object(runtime._Run, 'get_job') as query:
                with self.assertRaisesRegex(ValueError, 'Unconfirmed create'):
                    run.cleanup()
                query.assert_not_called()

    def test_execute_waits_for_job_accounting_after_exact_ten_pods_complete(self):
        for fault in (None, 'lagged', 'nested', 'post-logs', 'reverted', 'count', 'failed',
                      'premature', 'created', 'overlap'):
            with self.subTest(fault=fault):
                self._exercise_ten_accounting_lag(fault)

    def _exercise_ten_accounting_lag(self, fault):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            pending = [pod_reply(run, 0, phase='Pending')]
            running = [pod_reply(run, index) for index in range(10)]
            completed = [pod_reply(run, index, phase='Succeeded') for index in range(10)]
            record = job_reply(run)
            record['status'] = {'succeeded': 10.0 if fault == 'count' else 10}
            created, first, lagged = job_reply(run), job_reply(run), job_reply(run)
            if fault == 'failed':
                first['status'] = {'failed': 1}
            if fault == 'premature':
                first['status'] = {'succeeded': 1}
            if fault == 'created':
                created['status'] = {'failed': 1}
            if fault == 'overlap':
                record['status']['active'] = 1
            def pods():
                return run.check_pods(next(observations))
            def bind(rows):
                run.cri = {pod['metadata']['uid']: {'container_id':
                    pod['status']['containerStatuses'][0]['containerID'].partition('://')[2]}
                    for pod in rows}
            early, final = deepcopy(completed), deepcopy(completed)
            terminal = early[0]['status']['containerStatuses'][0]['state']['terminated']
            if fault == 'lagged':
                terminal['exitCode'] = False
            if fault == 'nested':
                del terminal['containerID']
            if fault == 'post-logs':
                final[0]['status']['containerStatuses'][0]['state']['terminated']['exitCode'] = 1
            if fault == 'reverted':
                final[0] = running[0]
            observations = iter([pending, running, running, running, early, completed, final])
            replies = [b'{"items":[]}', json.dumps(created).encode()]
            with patch.object(runtime._Run, 'kube', side_effect=replies) as api, \
                    patch.object(runtime._Run, 'get_job',
                                 side_effect=[None, first, lagged, lagged, record]), \
                    patch.object(runtime._Run, 'pods', side_effect=pods), \
                    patch.object(runtime._Run, 'bind', side_effect=bind) as bound, \
                    patch.object(runtime._Run, 'snapshot') as snapshot, \
                    patch.object(runtime._Run, 'application_log', return_value=[
                        'Hello, World!', 'Sleeping for 60 seconds', 'Goodbye, World!']), \
                    patch.object(runtime.time, 'sleep'):
                if fault:
                    with self.assertRaises(ValueError):
                        run.execute()
                    self.assertNotIn('completed.json', run.artifacts)
                    return
                run.execute()
            self.assertEqual(bound.call_count, 1)
            self.assertEqual(snapshot.call_args.args[0], 'loaded')
            self.assertEqual(run.completed, 10)
            self.assertEqual(len(run.pod_uids), 10)
            self.assertIn('completed.json', run.artifacts)
            self.assertEqual(api.call_args_list[1].args, ('create', '-f', '-', '-o', 'json'))

    def test_partial_running_set_never_becomes_a_successful_control(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.deadline = 1000
            record = job_reply(run)
            partial = [pod_reply(run, index) for index in range(9)]
            with patch.object(runtime._Run, 'kube', side_effect=[
                    b'{"items":[]}', json.dumps(record).encode()]), \
                    patch.object(runtime._Run, 'get_job', side_effect=[None, record]), \
                    patch.object(runtime._Run, 'pods', return_value=partial), \
                    patch.object(runtime._Run, 'bind') as bind, \
                    patch.object(runtime.time, 'monotonic', side_effect=[0, 0, 301]), \
                    patch.object(runtime.time, 'sleep'), self.assertRaises(TimeoutError):
                run.execute()
            bind.assert_not_called()
            self.assertEqual(run.completed, 0)
            self.assertEqual(run.uid, UID)

    def test_cleanup_refuses_replaced_job_without_sending_delete(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.uid, run.attempted = UID, True
            record = job_reply(run)
            record['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
            reply = json.dumps(record).encode()
            with patch.object(runtime._Run, 'kube', return_value=reply) as api:
                with self.assertRaisesRegex(ValueError, 'Job UID'):
                    run.cleanup()
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.args[:2], ('get', 'job'))

    def test_existing_job_or_labelled_pods_are_refused_before_any_create(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            with patch.object(runtime._Run, 'get_job', return_value=job_reply(run)), \
                    patch.object(runtime._Run, 'kube') as api, \
                    self.assertRaisesRegex(ValueError, 'already exists'):
                run.execute()
            api.assert_not_called()
            self.assertFalse(run.attempted)
            with patch.object(runtime._Run, 'get_job', return_value=None), \
                    patch.object(runtime._Run, 'kube', return_value=b'{"items":[{}]}') as api, \
                    self.assertRaisesRegex(ValueError, 'labelled Pods'):
                run.execute()
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.args[:2], ('get', 'pods'))
            self.assertFalse(run.attempted)
            self.assertIsNone(run.uid)

    def test_current_create_uses_existing_two_record_policy_after_zero_status(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            lines = []
            for index, (source, code) in enumerate((('kubectl.go:32', '0400'),
                                                   ('kubectl.go:38', '0402'))):
                lines.append(f'I1123 19:00:00.123456    1234 {source}] '
                    f'%!s(int64={1795460400000000000+index}) [CONTINUUM] {code}\n')
            stderr = ''.join(lines).encode()
            with patch.object(runtime.execution, 'capture', return_value=(0, b'{}', stderr)):
                self.assertEqual(run.kube('create', '-f', '-', '-o', 'json',
                    payload=json.dumps(run.request).encode()), b'{}')
            self.assertEqual((run.directory/'benchmark/command-0001.stderr').read_bytes(), stderr)
            for code, wrong in ((1, stderr), (0, stderr.replace(b'0402', b'0401 job=foreign')),
                                (0, stderr+b'warning\n')):
                result = (code, b'{}', wrong)
                with self.subTest(code=code, wrong=wrong), \
                        patch.object(runtime.execution, 'capture', return_value=result), \
                        self.assertRaises(ValueError):
                    run.kube('create', '-f', '-', '-o', 'json',
                             payload=json.dumps(run.request).encode())

    def test_create_conflict_or_lost_reply_never_adopts_a_readback_uid(self):
        from modules.benchmarks.wasm_memory import runtime
        replies = ((1, b'', b'Error from server (AlreadyExists): jobs.batch already exists\n'),
                   (0, b'invalid JSON', b''),
                   runtime.execution.CaptureFailure(RuntimeError('lost reply'), b'partial', b''))
        for reply in replies:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                with patch.object(runtime.execution, 'capture', side_effect=[
                        (0, b'', b''), (0, b'{"items":[]}', b''), reply]), \
                        self.assertRaises(Exception):
                    run.execute()
                self.assertTrue(run.attempted)
                self.assertIsNone(run.uid)
                self.assertIn('command-0003.stdout', run.artifacts)
                with patch.object(runtime._Run, 'get_job') as reread, \
                        self.assertRaisesRegex(ValueError, 'Unconfirmed create'):
                    run.cleanup()
                reread.assert_not_called()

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
            with patch.object(run, 'node_identities'), patch.object(runtime.time, 'sleep') as sleep, \
                    patch.object(runtime.execution, 'capture', side_effect=[
                        (0, empty, b''), (0, present, b''), (0, empty, b''),
                        (0, b'Mem: 1000 200 500 0 300 700\n', b''), (0, b'', b'')]) as capture:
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
            with patch.object(run, 'node_identities'), patch.object(runtime.time, 'sleep') as sleep, \
                    patch.object(runtime.time, 'monotonic', side_effect=[100, 100, 102.5, 103]), \
                    patch.object(run, 'kube', return_value=b'{"items":[]}') as query, \
                    self.assertRaisesRegex(ValueError, 'acquisition deadline exceeded'):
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
                    self.assertEqual(clock[0], 110)
                if fault in ('quarantine', 'quarantine_all'):
                    self.assertEqual(len(saved['observations']), 16)
                    source = 'pod/pod-0' if fault == 'quarantine' else 'node'
                    attempts = [1, 2, 3] if fault == 'quarantine' else list(range(1, 17))
                    self.assertEqual(saved['metrics_quarantine'], [
                        {'source': source, 'attempts': attempts, 'timestamp_ns':
                         runtime.analysis.timestamp('2026-11-23T12:00:00Z')}])
                if fault is None:
                    self.assertNotIn('metrics_quarantine', saved)
                    self.assertEqual(len(saved['observations']), 16)
                    self.assertEqual(clock[0], 110)
                    self.assertEqual(saved['requested_duration_seconds'], 110)
                    self.assertEqual(saved['max_attempts'], 16)
                    first_read, second_read = saved['observations'][:2]
                    self.assertEqual(second_read['capture_before']['monotonic_ns']
                                     - first_read['capture_before']['monotonic_ns'], 7 * 10**9)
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
                    run.membership.watch.assert_called_once()
                    self.assertEqual(run.membership.watch.call_args.args, ('baseline',))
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

    def test_worker_capture_timeout_keeps_the_request_and_next_cleanup_serial(self):
        from modules.benchmarks.wasm_memory import runtime

        for seconds, streams in ((35, (b'', b'')), (30, (b'partial', b'error'))):
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'shim-wasmer', 400, False)
                run.serial = 64
                run.deadline = 130+seconds
                pods = run.check_pods([pod_reply(run, index) for index in range(24)])
                timeout = subprocess.TimeoutExpired(['ssh', '-i', '/private/owner-key'], seconds)
                failure = runtime.execution.CaptureFailure(timeout, *streams)

                def fail(*_args, **_kwargs):
                    raise failure from timeout

                with (patch.object(runtime.time, 'monotonic', return_value=130),
                      patch.object(runtime.execution, 'capture', side_effect=fail) as call,
                      self.assertRaises(runtime.execution.CaptureFailure) as raised):
                    run.dense_bind(pods)
                self.assertIs(raised.exception, failure)
                self.assertIs(failure.__cause__, timeout)
                self.assertTrue(run.cleanup_rebind_incomplete)
                self.assertFalse(run.cri or run.dense_batches)
                self.assertNotIn('/private/', str(failure))
                self.assertEqual(call.call_args.args[2], seconds)
                run.dense_cleanup_started = True
                with patch.object(runtime.execution, 'capture', return_value=(0, b'', b'')):
                    run.deadline = runtime.time.monotonic()+120
                    self.assertIsNone(run.get_job())
                root = run.directory/'benchmark'
                first, second = map(json.loads, (root/'commands.jsonl').read_bytes().splitlines())
                self.assertEqual(first, {'receipt': 'command-0065', 'vm_id': 2, 'argv': [
                    'sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                    runtime._STARTUP_GROUPS[run.arm]], 'returncode': None,
                    'capture_failure': 'Scoped benchmark command timed out',
                    'timeout_seconds': seconds})
                self.assertEqual(second['receipt'], 'command-0066')
                self.assertEqual(second['returncode'], 0)
                self.assertNotIn('capture_failure', second)
                self.assertEqual((root/'command-0065.stdin').read_bytes(), call.call_args.args[1])
                self.assertEqual((root/'command-0065.stdout').read_bytes(), streams[0])
                self.assertEqual((root/'command-0065.stderr').read_bytes(), streams[1])
                self.assertEqual(run.command_ledger_bytes, (root/'commands.jsonl').stat().st_size)
                self.assertEqual(run.native_bytes,
                                 sum(file.stat().st_size for file in root.iterdir()))

    def test_failed_capture_preserves_primary_even_if_one_receipt_fails(self):
        from modules.benchmarks.wasm_memory import runtime

        for blocked in ('ledger', 'stdout', 'stderr', 'stream-cap'):
            with self.subTest(blocked=blocked), tempfile.TemporaryDirectory() as temporary:
                run = binding_fixture(Path(temporary), 'shim-wasmer', 400, False)
                if blocked == 'stream-cap':
                    primary = RuntimeError('Scoped benchmark command output exceeded its limit')
                    stdout = b'x'*(runtime.NATIVE_STREAM_LIMIT+1)
                else:
                    primary = TimeoutError('elapsed')
                    stdout = b'out'
                failure = runtime.execution.CaptureFailure(primary, stdout, b'err')
                save = run.save

                def store(role, raw, **options):
                    if role.endswith('.'+blocked):
                        raise OSError('write failed')
                    return save(role, raw, **options)

                if blocked == 'ledger':
                    run.command_ledger_bytes = runtime.DENSE_400_LEDGER_LIMIT
                with (patch.object(run, 'save', side_effect=store),
                      patch.object(runtime.execution, 'capture', side_effect=failure),
                      self.assertRaises(runtime.execution.CaptureFailure) as raised):
                    run.command(run.worker, ('read',))
                self.assertIs(raised.exception, failure)
                failed_key = 'stdout' if blocked == 'stream-cap' else blocked
                name = 'commands.jsonl' if blocked == 'ledger' else 'command-0001.'+failed_key
                notes = getattr(failure, '__notes__', ())
                self.assertEqual(len(notes), 1)
                self.assertTrue(notes[0].startswith(name+' unavailable: '))
                for key, name in (('ledger', 'commands.jsonl'), ('stdout', 'command-0001.stdout'),
                                  ('stderr', 'command-0001.stderr')):
                    self.assertEqual(name in run.artifacts, key != failed_key)
                self.assertLessEqual(run.command_ledger_bytes, runtime.DENSE_400_LEDGER_LIMIT)

    def test_real_capture_retains_nonzero_and_unexpected_stderr_before_refusal(self):
        from modules.benchmarks.wasm_memory import runtime
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            capture = runtime.execution.capture
            for code, stderr in ((1, b''), (0, b'unknown warning\n')):
                def child(_argv, payload, timeout, code=code, stderr=stderr):
                    return capture([sys.executable, '-c',
                        'import os;os.write(1,b"native");os.write(2,'+repr(stderr)+
                        ');raise SystemExit('+str(code)+')'], payload, timeout)
                with patch.object(runtime.execution, 'capture', side_effect=child), \
                        self.assertRaises(ValueError):
                    run.command(run.worker, ('/usr/bin/true',))
                self.assertEqual((run.directory/f'benchmark/command-{run.serial:04d}.stdout')
                                 .read_bytes(), b'native')
                self.assertEqual(json.loads((run.directory/'benchmark/commands.jsonl')
                    .read_bytes().splitlines()[-1])['returncode'], code)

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

    def _assert_python_route(self, run, crun, route_calls):
        binary = crun['prefix']+'/bin/crun'
        env = ('/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', 'LANG=C', 'LC_ALL=C',
               'LD_BIND_NOW=1', 'LD_LIBRARY_PATH='+crun['prefix']+'/lib')
        self.assertEqual(route_calls, [(run.worker, argv, None) for argv in (
            ('sudo', '-n', 'cat', crun['wrapper']),
            ('sudo', '-n', 'sha256sum', binary),
            (*env, crun['wrapper'], '--version'),
            (*env, '/usr/bin/ldd', '-r', binary),
        )])

    @staticmethod
    def _task_list(cids, sids, mutation, capacity):
        tasks = 'TASK PID STATUS\n'+''.join(cid+' '+str(1000+i)+' RUNNING\n'
            for i, cid in enumerate(cids) if i or mutation != 'missing-task')
        if mutation == 'extra-task':
            tasks += cids[0]+' 1000 RUNNING\n'
        elif mutation == 'bad-task':
            tasks = tasks.replace('1000 RUNNING', '1000', 1)
        elif mutation == 'wrong-pid':
            tasks = tasks.replace('1000 RUNNING', '3200 RUNNING', 1)
        elif mutation == 'stopped-task':
            tasks = tasks.replace('1000 RUNNING', '1000 STOPPED', 1)
        tasks += ''.join(sid+' '+str(2000+i)+
            (' STOPPED\n' if mutation == 'pause-task' else ' RUNNING\n')
            for i, sid in enumerate(sids))
        if capacity:
            tasks += ''.join(f'{90000+i:064x} {10000+i} RUNNING\n'
                             for i in range(2 * (capacity-len(cids))))
        return tasks.encode()

    def _route_batch(self, run, command, payload, mutation):
        from modules.benchmarks.wasm_memory import runtime
        crun = runtime.wamr.check_runtime.crun_spec('crun-python')
        original = (run.directory/run.artifacts['command-0001.stdout']).read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        self.assertEqual(payload, runtime.canonical_json({'bind_sha256': digest}))
        replies = []
        for step in runtime._python_route_commands(crun):
            raw = command(run.worker, step)
            replies.append({'argv': list(step), 'input': None, 'returncode': 0,
                'stdout': base64.b64encode(raw).decode(), 'stderr': ''})
        report = {'bind_sha256': digest, 'records': replies}
        if mutation == 'route-stale':
            report['bind_sha256'] = '0'*64
        elif mutation == 'route-reorder':
            replies.reverse()
        elif mutation == 'route-truncated':
            replies[0]['output_truncated'] = True
        elif mutation == 'route-failure':
            report['error_type'] = 'TimeoutError'
        elif mutation == 'route-error':
            replies[2]['stderr'] = 'YQ=='
        elif mutation == 'route-status':
            replies[3]['returncode'] = False
        elif mutation == 'route-duplicate':
            replies.append(replies[1])
        elif mutation == 'route-missing':
            replies.pop()
        elif mutation == 'route-large':
            raw = raw+b'\n'*runtime._ROUTE_LIMIT
            replies[-1]['stdout'] = base64.b64encode(raw).decode()
        elif mutation in ('bad-digest', 'bad-version', 'bad-library'):
            position = ('bad-digest', 'bad-version', 'bad-library').index(mutation)
            replies[1+position]['stdout'] = 'YQ=='
        return runtime.canonical_json(report)

    def _bind_ten(self, arm, mutation=None, *, dense=False, batch_size=8, realistic=False,
                  cohort=100, memory=False):
        # pylint: disable=too-many-statements
        from modules.benchmarks.wasm_memory import runtime
        spec = (runtime.wamr.check_runtime.shim_spec(arm)
                if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge') else None)
        crun = (runtime.wamr.check_runtime.crun_spec(arm)
                if arm in ('crun-python', 'crun-wamr', 'crun-wasmtime',
                           'crun-wasmer', 'crun-wasmedge') else None)
        with tempfile.TemporaryDirectory() as temporary:
            run = binding_fixture(Path(temporary), arm, cohort if dense else 10, memory)
            width = batch_size if dense else 10
            startup_400 = dense and cohort == 400 and not memory
            grouped = startup_400 and width > 8
            cached = grouped or (
                dense and cohort == 100 and not memory and arm.endswith('-wasmedge')) or (
                startup_400 and (spec is not None or arm in ('crun-wasmer', 'crun-wasmedge')))
            strict_shim = spec is not None and (cached or memory or not dense)
            handler = spec['handler'] if spec else '' if arm == 'runc-python' else arm
            hold = 6000 if run.memory else 60
            pods = run.check_pods([pod_reply(run, i) for i in range(width)])
            cids = [f'{i+10:064x}' for i in range(width)]
            sids = [f'{i+100:064x}' for i in range(width)]
            if mutation == 'id-overlap':
                sids[0] = cids[0]
            measurements = {}
            route_calls = []

            def dense_reply(_guest):
                records = []
                def observe(arguments, request=None):
                    output = command(_guest, arguments, payload=(
                        runtime.canonical_json(request) if request is not None else None))
                    actual = list(arguments)
                    if actual[-1] == runtime.raw_trace.NATIVE:
                        actual[-1] = (runtime.DENSE_SHIM_READER if cached and spec
                                      else runtime.DENSE_READER)
                    if cached and actual[-1] == runtime.WASMEDGE_EXECUTABLE:
                        actual[-1] = runtime.DENSE_GROUP_WASMEDGE_EXECUTABLE
                    if cached and actual[-1] == runtime.WASMER_EXECUTABLE:
                        actual[-1] = runtime.DENSE_GROUP_WASMER_EXECUTABLE
                    if grouped and actual[-1] == runtime.WAMR_EXECUTABLE:
                        actual[-1] = runtime.DENSE_GROUP_WAMR_EXECUTABLE
                    if grouped and actual[-1] == runtime.WASMTIME_EXECUTABLE:
                        actual[-1] = runtime.DENSE_GROUP_EXECUTABLE
                    records.append({'argv': actual, 'input': request, 'returncode': 0,
                                    'stdout': base64.b64encode(output).decode(), 'stderr': ''})
                observe(('sudo', '-n', 'crictl', 'info'))
                for i, cid in enumerate(cids):
                    observe(('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid))
                    observe(('sudo', '-n', 'crictl', 'inspectp', '-o', 'json', sids[i]))
                    for identifier in (sids[i], cid):
                        observe(('sudo', '-n', 'ctr', '--address', runtime.CONTAINERD,
                                 '-n', 'k8s.io', 'containers', 'info', identifier))
                    for pid in (1000+i, 2000+i):
                        observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                            {'crun-wamr': runtime.WAMR_EXECUTABLE,
                             'crun-wasmedge': runtime.WASMEDGE_EXECUTABLE,
                             'crun-wasmtime': runtime.WASMTIME_EXECUTABLE,
                             'crun-wasmer': runtime.WASMER_EXECUTABLE}.get(
                                arm, runtime.raw_trace.NATIVE) if pid < 2000
                            else runtime.raw_trace.NATIVE), {'action': 'process', 'pid': pid})
                    metadata = pods[i]['metadata']
                    reader = (runtime._WASMER_START_LOG if startup_400 and arm == 'shim-wasmer'
                              else runtime.raw_trace.NATIVE)
                    observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                        reader), {'action': 'log', 'path':
                        '/var/log/pods/default_'+metadata['name']+'_'+metadata['uid']+
                        '/empty/0.log'})
                observe(('sudo', '-n', 'ctr', '--address', runtime.CONTAINERD,
                         '-n', 'k8s.io', 'tasks', 'list'))
                observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', runtime.NATIVE),
                    {'action': 'runtime', 'sandboxes': sorted(sids), 'binary': '',
                     'arm': arm, 'task_pids': list(range(1000, 1000+width)),
                     'shim_path': spec['path'] if spec else ''})
                if spec:
                    records[-1]['argv'][-1] = runtime._SHIM_RUNTIMES[arm]
                if cached:
                    if spec:
                        census = (runtime._SHIM_GROUP_CENSUS if grouped
                                  else runtime._SHIM_CENSUS)[arm]
                    else:
                        census = (runtime.DENSE_GROUP_CENSUS if grouped
                                  else runtime.DENSE_CACHED_CENSUS)
                    if mutation == 'wrong-census':
                        census = runtime.NATIVE
                    records[-1]['argv'][-1] = census
                wasm_batch = arm in ('crun-wamr', 'crun-wasmedge', 'crun-wasmtime', 'crun-wasmer')
                if wasm_batch:
                    engine = arm.removeprefix('crun-').upper()
                    normal_program = getattr(runtime, engine+'_PROCESS')
                    prefix = 'DENSE_GROUP_' if cached else 'DENSE_'
                    batch_program = getattr(runtime, prefix+engine+'_PROCESS')
                    step = 4 if cached else width
                    for first in range(0, width, step):
                        observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                                 normal_program), {'processes': {
                            cids[i]: {'pid': 1000+i, 'start_ticks': 10+i}
                            for i in range(first, min(first+step, width))}})
                        records[-1]['argv'][-1] = batch_program
                if arm == 'shim-wasmer' or cached and spec:
                    records.sort(key=lambda row: (row['input'] or {}).get('action') == 'log')
                maps = (width+3)//4 if wasm_batch and cached else int(wasm_batch)
                self.assertEqual(len(records), 7*width+3+maps)
                if mutation == 'missing-map':
                    records.pop()
                if mutation == 'shift-map':
                    records[-1]['stdout'] = records[-2]['stdout']
                if mutation == 'changed-request':
                    identity = next(iter(records[-1]['input']['processes'].values()))
                    identity['start_ticks'] = float(identity['start_ticks'])
                if mutation == 'truncated':
                    records[0]['output_truncated'] = True
                if mutation in ('batch-bytes', 'exact-batch-bytes'):
                    from tests.unit.test_empty_runtime import CTR_WARNINGS
                    task = next(r for r in records if r['argv'][-2:] == ['tasks', 'list'])
                    task['stderr'] = base64.b64encode(CTR_WARNINGS).decode()
                    remaining = (3 if grouped else 1)*1024**2-len(CTR_WARNINGS)
                    remaining -= sum(len(base64.b64decode(r['stdout'])) for r in records[1:])
                    data = base64.b64decode(records[0]['stdout'])
                    raw = data.ljust(remaining+int(mutation == 'batch-bytes'))
                    records[0]['stdout'] = base64.b64encode(raw).decode()
                document = {'records': records}
                if cached:
                    reads = 3 if spec else 4 if wasm_batch else 1
                    document['digest_reads'] = reads*width+1
                    if mutation == 'short-digests':
                        document['digest_reads'] -= 1
                if mutation == 'dense-raw':
                    records[-1]['stdout'] = 'invalid!'
                if mutation == 'dense-extra':
                    records.append(deepcopy(records[-1]))
                if mutation == 'dense-error':
                    document['error_type'] = 'TimeoutError'
                raw = runtime.canonical_json(document)
                measurements.update(records=len(records), receipt_bytes=len(raw),
                    decoded_bytes=sum(len(base64.b64decode(row['stdout']))
                                      for row in records))
                run.serial += 1
                limit = runtime.DENSE_400_LIST_LIMIT if grouped else runtime.NATIVE_STREAM_LIMIT
                runtime._Run.save(run, f'command-{run.serial:04d}.stdout', raw, stream_limit=limit)
                return raw

            def command(_guest, argv, *, payload=None, **_kwargs):
                # Native-shaped replies cover the fixed command matrix, not an execution mock API.
                # pylint: disable=too-many-return-statements
                if dense:
                    dense_program = (getattr(runtime,
                        'DENSE_'+arm.removeprefix('crun-').upper()+'_NATIVE')
                        if arm in ('crun-wasmedge', 'crun-wasmtime', 'crun-wasmer')
                        else runtime.DENSE_CRUN_PYTHON_NATIVE if arm == 'crun-python'
                        else runtime.DENSE_SHIM_WASMER_BIND_NATIVE if arm == 'shim-wasmer'
                        else getattr(runtime, f'DENSE_SHIM_{spec["handler"].upper()}_NATIVE') if spec
                        else runtime.DENSE_NATIVE)
                else:
                    dense_program = None
                if grouped:
                    dense_program = runtime._STARTUP_GROUPS[arm]
                elif cached:
                    dense_program = runtime._CACHED_BIND[arm]
                elif startup_400:
                    dense_program = {'runc-python': runtime.DENSE_STARTUP_400_TIMED_NATIVE,
                                     'crun-python': runtime.DENSE_CRUN_PYTHON_BIND_NATIVE,
                                     'crun-wamr': runtime.DENSE_STARTUP_400_WAMR_NATIVE,
                                     'crun-wasmtime': runtime.DENSE_STARTUP_400_WASMTIME_NATIVE
                                     }[arm]
                if dense_program is not None and argv[-1] == dense_program:
                    self.assertEqual(json.loads(payload)['arm'], arm)
                    return dense_reply(_guest)
                if arm == 'crun-python':
                    if startup_400 and argv[:4] == ('/usr/bin/python3', '-I', '-B', '-c'):
                        self.assertEqual(argv[-1], runtime.CRUN_PYTHON_ROUTE)
                        self.assertEqual(_guest, run.worker)
                        self.assertEqual(_kwargs['timeout'], 20)
                        return self._route_batch(run, command, payload, mutation)
                    if argv[:3] == ('sudo', '-n', 'cat'):
                        route_calls.append((_guest, argv, payload))
                        return (b'wrong wrapper' if mutation == 'wrapper' else
                            runtime.wamr.check_runtime.WRAPPER_BYTES.replace(
                                runtime.wamr.PREFIX.encode(), crun['prefix'].encode()))
                    if argv[:3] == ('sudo', '-n', 'sha256sum'):
                        route_calls.append((_guest, argv, payload))
                        return (crun['sha256']+'  '+crun['prefix']+'/bin/crun\n').encode()
                    if argv[0] == '/usr/bin/env':
                        route_calls.append((_guest, argv, payload))
                        if argv[-1] == '--version':
                            return ('crun version '+crun['version']+'\ncommit: '+crun['commit']+
                                    '\n+WASM:wamr\n').encode()
                        return ('libyajl.so.2 => '+crun['prefix']+'/lib/libyajl.so.2 (0x123)\n'
                                ).encode()
                if argv[-1] == 'info' and argv[2] == 'crictl':
                    live = {'config': {'sandboxImage': 'pinned-pause',
                        'containerd': {'defaultRuntimeName': 'runc',
                        'snapshotter': 'overlayfs', 'runtimes': {'runc': {
                            'runtimeType': 'io.containerd.runc.v2', 'runtimeEngine': '',
                            'runtimePath': '', 'runtimeRoot': '', 'baseRuntimeSpec': '',
                            'options': {'SystemdCgroup': True, 'BinaryName':
                                '/foreign' if mutation == 'runc-options' else ''}}}}}}
                    if mutation == 'dense-route':
                        live['config']['containerd']['defaultRuntimeName'] = 'foreign'
                    if arm in ('crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge'):
                        live['config']['containerd']['runtimes'][arm] = {
                            'runtimeType': 'io.containerd.runc.v2',
                            'PodAnnotations': ([] if mutation == 'old-allowances' else
                                               ['module.wasm.image/variant']),
                            'ContainerAnnotations': (['module.wasm.image/variant']
                                                     if mutation == 'old-allowances' else []),
                            'options': {'BinaryName': crun['wrapper'], 'SystemdCgroup': True}}
                    if arm == 'crun-python':
                        live['config']['containerd']['runtimes'][arm] = {
                            'runtimeType': 'io.containerd.runc.v2', 'PodAnnotations': [],
                            'ContainerAnnotations': [], 'options': {'BinaryName': crun['wrapper'],
                                                                   'SystemdCgroup': True}}
                        if mutation == 'native-route':
                            live['config']['containerd']['runtimes'][arm]['options'][
                                'BinaryName'] = '/foreign'
                    if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
                        live['config']['containerd']['runtimes'][spec['handler']] = {
                            'runtimeType': spec['runtime_type'],
                            'runtimePath': spec['path']}
                    raw = json.dumps(live).encode()
                    return b'{"config":{},'+raw[1:] if mutation == 'duplicate-config' else raw
                if argv[2:4] == ('crictl', 'inspect'):
                    cid = argv[-1]
                    index = cids.index(cid)
                    pod = pods[index]
                    return json.dumps({'status': {'id': cid, 'metadata': {'name': 'empty',
                        'attempt': False if mutation == 'app-attempt' else 0},
                        'state': 'CONTAINER_RUNNING',
                        'createdAt': '2026-11-23T12:00:00.01+01:00',
                        'startedAt': ('2026-11-23T11:00:00Z' if mutation == 'cri-started'
                                      else '2026-11-23T11:00:00.010000001Z'),
                        'exitCode': False if mutation == 'cri-exit' else 0,
                        'finishedAt': ('2026-11-23T11:00:01Z' if mutation == 'cri-finished'
                                       else '0001-01-01T00:00:00Z'),
                        'imageRef': run.config_digest,
                        'labels': {'io.kubernetes.pod.uid': pod['metadata']['uid']},
                        'logPath': '/var/log/pods/default_'+pod['metadata']['name']+'_'+
                            pod['metadata']['uid']+'/empty/0.log'},
                        'info': {'sandboxID': sids[index], 'pid': 1000+index}}).encode()
                if argv[2:4] == ('crictl', 'inspectp'):
                    index = sids.index(argv[-1])
                    pod = pods[index]
                    return json.dumps({'status': {'id': argv[-1], 'state': 'SANDBOX_READY',
                        'runtimeHandler': 'other' if mutation == 'cri-handler' else handler,
                        'createdAt': ('2026-11-23T11:00:01Z' if mutation == 'cri-created'
                                      else '2026-11-23T11:00:00Z'),
                        'metadata': {'uid': pod['metadata']['uid'], 'name': pod['metadata']['name'],
                                     'namespace': 'default',
                                     'attempt': 0.0 if mutation == 'sandbox-attempt' else 0}},
                        'info': {'runtimeHandler': (
                                    'other' if mutation == 'info-handler' else handler),
                                 'pid': (1000+index if mutation == 'task-overlap'
                                         else 2000+index)}}).encode()
                if argv[-2:] == ('tasks', 'list'):
                    return self._task_list(cids, sids,
                        mutation, cohort if dense and (run.memory or startup_400) else 0)
                if 'containers' in argv:
                    sandbox = argv[-1] in sids
                    annotations = {'io.kubernetes.cri.container-type':
                                   'sandbox' if sandbox else 'container'}
                    if arm in ('crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge'):
                        annotations['module.wasm.image/variant'] = 'compat-smart'
                    if mutation == ('sid-annotation' if sandbox else 'cid-annotation'):
                        annotations.pop('module.wasm.image/variant', None)
                    if mutation == 'null-variant':
                        annotations['module.wasm.image/variant'] = None
                    if (mutation == 'cid-compat' and not sandbox
                        or mutation == 'sid-compat' and sandbox):
                        annotations['module.wasm.image/variant'] = 'compat'
                    if (mutation == 'competing-cid' and not sandbox
                        or mutation == 'competing-sid' and sandbox):
                        annotations['run.oci.handler'] = 'wasm'
                    entrypoint = '/pause' if sandbox else '/main.wasm'
                    python = arm in ('crun-python', 'runc-python')
                    if python and not sandbox:
                        entrypoint = 'python3'
                    if (mutation == 'cid-entrypoint' and not sandbox
                        or mutation == 'sid-entrypoint' and sandbox):
                        entrypoint = '/main.wasm' if sandbox else '/pause'
                    environment = [f'SLEEP_TIME={hold}']
                    if mutation == 'plugin-oci':
                        environment.append('WASMEDGE_PLUGIN_PATH=/foreign')
                    if mutation == 'duplicate-hold':
                        environment.append('SLEEP_TIME=6000')
                    if mutation == 'missing-hold':
                        environment = []
                    if mutation == 'short-hold':
                        environment = ['SLEEP_TIME=60']
                    if mutation == 'wrong-hold':
                        environment = ['SLEEP_TIME=6000']
                    result = {'ID': argv[-1], 'Runtime': {'Name':
                        spec['runtime_type'] if spec
                        and mutation != 'runtime-name' else 'io.containerd.runc.v2'},
                        'Image': ('foreign-pause' if mutation == 'pause-image' else 'pinned-pause')
                            if sandbox else run.reference,
                        'Spec': {'annotations': annotations,
                                 'process': {'args': [entrypoint], 'env': environment,
                                             'cwd': '/'}},
                        'Snapshotter': 'overlayfs',
                        'SnapshotKey': argv[-1]}
                    if python:
                        process = result['Spec']['process']
                        process.update(args=[entrypoint] if sandbox else [entrypoint, 'app.py'],
                                       cwd='/' if sandbox else '/app')
                    if realistic:
                        result['Spec']['annotations']['fixture.padding'] = 'x'*16384
                    if mutation == 'pause-cwd' and sandbox:
                        result['Spec']['process']['cwd'] = '/tmp'
                    if mutation == 'wrong-cwd' and not sandbox:
                        result['Spec']['process']['cwd'] = '/tmp'
                    if mutation == ('pause-arg' if sandbox else 'extra-arg'):
                        result['Spec']['process']['args'].append('other')
                    if arm == 'crun-python' or (startup_400 or memory or not dense) and (
                            arm in MAPPED_ARMS):
                        wrapper = crun['wrapper'].encode()
                        options = b'\x32'+bytes([len(wrapper)])+wrapper+b'\x48\x01'
                        if ((mutation in ('python-options', 'app-options') and not sandbox)
                            or (mutation == 'pause-options' and sandbox)):
                            options = options[:-1]+b'\x00'
                        result['Runtime']['Options'] = {'type_url': 'containerd.runc.v1.Options',
                                                       'value': base64.b64encode(options).decode()}
                    if arm == 'runc-python' and not dense:
                        altered = mutation == ('pause-options' if sandbox else 'app-options')
                        result['Runtime']['Options'] = {'type_url': 'containerd.runc.v1.Options',
                                                       'value': 'SAA=' if altered else 'SAE='}
                    if spec:
                        altered = mutation == ('pause-options' if sandbox else 'app-options')
                        result['Runtime']['Options'] = {} if altered else None
                    return json.dumps(result).encode()
                request = json.loads(payload)
                if request.get('action') == 'process':
                    pause = request['pid'] >= 2000
                    index = request['pid']-(2000 if pause else 1000)
                    path = crun['prefix']+'/bin/crun' if crun and arm != 'crun-python' \
                        else '/usr/local/bin/python3.9'
                    digest = crun['sha256'] if crun and arm != 'crun-python' else 'a'*64
                    if pause:
                        path = '/pause'
                    if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
                        path = spec['path']
                        digest = spec['sha256']
                    if mutation == 'executable':
                        digest = 'a'*64
                        if arm == 'crun-python':
                            path = '/foreign'
                    if mutation == 'detached-executable' and not pause:
                        path = '/'
                    if not pause and mutation == 'foreign-exe':
                        path = '/other/bin/'+Path(path).name
                    native = {'boot_id': 'foreign' if pause and mutation == 'pause-boot' else UID,
                        'host_pid': request['pid'],
                        'namespace_pid': request['pid'] if pause and spec else 1,
                        'start_ticks': (20 if pause else 10)+index, 'executable': path,
                        'executable_sha256': digest, 'cmdline_sha256': 'b'*64,
                        'cgroup': '0::/kubepods/'+(sids[index] if pause else cids[index])}
                    if strict_shim:
                        command_line = shim_argv(spec, sids[index], mutation)
                        if mutation != ('shim-cmdline' if pause else 'app-cmdline'):
                            raw = ('\0'.join(command_line)+'\0').encode()
                            native['cmdline_sha256'] = hashlib.sha256(raw).hexdigest()
                    if not pause and mutation == 'app-namespace':
                        native['namespace_pid'] = 7
                    if pause and strict_shim and mutation == 'sandbox-namespace':
                        native['namespace_pid'] = 1
                    if (mutation == 'python-cgroup' and not pause
                        or mutation == 'pause-cgroup' and pause):
                        native['cgroup'] = '0::/kubepods/foreign'
                    if arm in ('crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge') \
                            and not pause:
                        self.assertEqual(argv[-1], runtime.WASMTIME_EXECUTABLE
                                         if arm == 'crun-wasmtime' else runtime.WASMER_EXECUTABLE
                                         if arm == 'crun-wasmer' else runtime.WASMEDGE_EXECUTABLE
                                         if arm == 'crun-wasmedge' else runtime.WAMR_EXECUTABLE)
                        if arm == 'crun-wasmedge':
                            native['plugin_environment_absent'] = mutation != 'plugin-process'
                        stamp = {key: native[key] for key in ('boot_id', 'host_pid',
                            'namespace_pid', 'start_ticks', 'cgroup', 'cmdline_sha256')}
                        native['executable_file'] = {
                            'installed_path': crun['prefix']+'/bin/crun',
                            'installed_sha256': crun['sha256'],
                            'readlink_after': path, 'process_before': stamp,
                            'process_after': deepcopy(stamp), **{key: {
                                'device': 64768, 'inode': 100+index, 'bytes': crun['bytes'],
                                'mode': 0o100755, 'mtime_ns': 100, 'ctime_ns': 100}
                                for key in ('actual_before', 'actual_after',
                                            'installed_before', 'installed_after',
                                            'actual_current', 'installed_current')}}
                    else:
                        self.assertEqual(argv[-1], runtime.raw_trace.NATIVE)
                    return json.dumps(native).encode()
                if request.get('action') == 'log':
                    raw = (b'2026-11-23T12:00:00.000000001Z stdout F Hello, World!\n'
                           + f'2026-11-23T12:00:00.000000002Z stdout F Sleeping for {hold} seconds\n'
                           .encode())
                    return json.dumps({'boot_id': UID, 'path': request['path'], 'bytes': len(raw),
                        'device': 10, 'inode': 20 if mutation == 'log-reused' else
                            int(request['path'].split('/')[-3].split('-')[-1]),
                        'sha256': hashlib.sha256(raw).hexdigest(),
                        'data': base64.b64encode(raw).decode()}).encode()
                if 'processes' in request:
                    maps = ('x'*32768 if realistic else 'native maps')+str(run.serial)
                    if arm in MAPPED_ARMS and (
                            arm != 'crun-wamr' or not dense or memory or startup_400):
                        inode = 101 if mutation == 'raw-map-inode' else 100
                        maps += (f'\n1000-2000 r--p 00000000 00:08 {inode} '
                                 +crun['prefix']+'/lib/'+crun['library']+'\n')
                    if mutation == 'stale-map':
                        next(iter(request['processes'].values()))['start_ticks'] += 1
                    if mutation in ('map-pid-type', 'map-ticks-type'):
                        field = 'pid' if mutation == 'map-pid-type' else 'start_ticks'
                        row = next(iter(request['processes'].values()))
                        row[field] = float(row[field])
                    return json.dumps({'boot_id': UID, 'processes': {cid: {**row,
                        'library_sha256': crun['library_sha256']
                            if mutation != 'library' else 'f'*64,
                        'library_path': crun['prefix']+'/lib/'+crun['library'],
                        'mapped_inode': 100, 'mapped_device': 8,
                        'maps': maps}
                        for cid, row in request['processes'].items()}}).encode()
                if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
                    self.assertEqual(request['task_pids'], list(range(1000, 1000+width)))
                native = {'boot_id': UID, 'containerd': {'pid': 100, 'start_ticks': 10,
                    'executable': '/usr/bin/containerd', 'sha256': 'b'*64}, 'runc': {
                    'path': '/usr/bin/runc', 'sha256': 'a'*64, 'configured_binary': '',
                    'version': 'runc version 1.1.12'},
                    'shims': {sid: {'pid': (2000+i if mutation != 'unrelated-shim' else 3000+i)
                        if arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge') else 200+i,
                        'start_ticks': (21 if mutation == 'shim-start-ticks' else 20)+i,
                        'sha256': spec['sha256'] if spec and mutation != 'shim-hash' else 'c'*64,
                        'executable': spec['path'] if spec else '/usr/bin/containerd-shim-runc-v2',
                        'host_pid_namespace': True,
                        'argv': ['containerd-shim-runc-v2', '-id', sid, '-namespace', 'k8s.io']}
                        for i, sid in enumerate(sids)}}
                if spec:
                    del native['runc']
                    native['shim_census'] = {'candidates': [], 'accepted_sandboxes': sorted(sids),
                        'missing_sandboxes': [], 'duplicate_sandboxes': [],
                        'truncated': mutation == 'shim-truncated'}
                    if strict_shim:
                        candidates = native['shim_census']['candidates']
                        for index, (sid, shim) in enumerate(native['shims'].items()):
                            shim['argv'] = shim_argv(spec, sid, mutation)
                            candidates.append(dict(shim, reason='selected', sandbox_id=sid,
                                                   argv_truncated=False, bound_task_pid=False))
                            candidates.append(dict(shim, reason='bound-task-pid', sandbox_id=sid,
                                pid=1000+index, start_ticks=10+index, host_pid_namespace=False,
                                argv_truncated=False, bound_task_pid=True))
                        if mutation == 'duplicate-candidate':
                            candidates.append(deepcopy(candidates[0]))
                        if mutation == 'changed-argv':
                            candidates[0]['argv'].append('other')
                        if mutation == 'missing-candidate':
                            candidates.pop()
                        if mutation == 'swapped-sids':
                            candidates[1]['sandbox_id'] = sids[1]
                            candidates[3]['sandbox_id'] = sids[0]
                        if mutation == 'stale-candidate':
                            candidates[1]['start_ticks'] += 1
                        if mutation == 'wrong-shim':
                            candidates[0]['pid'] += 1
                        if mutation == 'candidate-namespace':
                            candidates[1]['host_pid_namespace'] = True
                        if mutation == 'candidate-argv':
                            candidates[1]['argv_truncated'] = True
                return json.dumps(native).encode()
            api = None
            if arm != 'runc-python':
                api = runtime.wamr.runtime_class(run.runtime_owner, arm=arm)
                api['metadata']['uid'] = UID
                if mutation == 'wrong-kind':
                    api['kind'] = 'other'
                if mutation == 'deleting-class':
                    api['metadata']['deletionTimestamp'] = 'now'
                if mutation == 'wrong-class':
                    api['metadata']['name'] = 'another-class'
                if mutation == 'wrong-handler':
                    api['handler'] = 'another-handler'
                if mutation == 'runtime-owner':
                    api['metadata']['annotations']['io.continuum.owner'] = 'foreign'
                if mutation == 'runtime-artifact':
                    key = 'io.continuum.crun' if crun else 'io.continuum.artifact'
                    api['metadata']['annotations'][key] = 'f'*64
                if mutation == 'runtime-env-patch':
                    api['metadata']['annotations']['io.continuum.environment-patch'] = 'f'*64
            with patch.object(runtime._Run, 'command', side_effect=command) as worker_call, \
                    patch.object(runtime._Run, 'kube',
                                 return_value=json.dumps(api).encode()) as api_call:
                if dense:
                    run.dense_bind(pods)
                    self.assertEqual(len(run.dense_starts), width)
                    self.assertEqual(len(run.dense_batches), 1)
                    if startup_400 and arm in ADDON_ARMS:
                        self.assertEqual(worker_call.call_count, 2 if arm == 'crun-python' else 1)
                        self.assertEqual(api_call.call_count, 1)
                        self.assertEqual(len(run.dense_processes), width*(2 if spec else 3))
                    if arm == 'crun-python':
                        self._assert_python_route(run, crun, route_calls)
                    if arm == 'crun-wamr' and run.memory:
                        rebound = run.dense_memory_rebind(pods)
                        self.assertEqual(len(rebound), 1)
                        self.assertNotEqual(rebound[0]['proof']['sha256'],
                                            run.dense_batches[0]['proof']['sha256'])
                        self.assertIsNone(run.cleanup_rebind)
                    return {**measurements, 'artifact_bytes': run.native_bytes}
                run.bind(pods)
            self.assertEqual(len(run.cri), 10)
            self.assertEqual(len(run.proof['application_processes']), 10)
            if mutation == 'detached-executable':
                self.assertEqual({row['executable'] for row in
                                  run.proof['application_processes'].values()}, {'/'})
            self.assertEqual(len(run.proof['containerd']), 20)
            self.assertEqual(len(run.proof['sandbox_processes']), 10)
            if arm in ADDON_ARMS:
                self.assertEqual(run.proof['runtime_class'], api)
            self.assertIn('runtime-proof.json', run.artifacts)
            compile(runtime.NATIVE, '<fixed-native>', 'exec')
            compile(runtime.WAMR_EXECUTABLE, '<wamr-executable-native>', 'exec')
            compile(runtime.WAMR_PROCESS, '<wamr-native>', 'exec')
            return run.proof, run.runtime_owner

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
