"""Shared inputs and native command fixtures for R12 unit tests."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
# pylint: disable=import-outside-toplevel
import base64
import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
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


def pod_reply(run, index=0, *, phase='Running', prefix='r12-pod'):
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
    return {'metadata': {'uid': uid, 'name': prefix+'-'+str(index), 'labels': run.labels,
                        'namespace': 'default',
                        'annotations': run.request['spec']['template']['metadata'].get(
                            'annotations', {}),
                        'ownerReferences': [{'kind': 'Job', 'name': run.name,
                                             'controller': True, 'uid': UID}]},
            'spec': spec, 'status': status}


def _binding_pods(run, offset, width, owner):
    """Use unique IDs across all batches of a sealed replay, or the standalone test IDs."""
    prefix, sandbox_base = 'r12-pod', 100
    if owner is not None:
        run.runtime_owner = owner.runtime_owner
        run.reference = owner.reference
        run.serial = owner.serial
        prefix, sandbox_base = owner.name, 1000
    indexes = range(offset, offset+width)
    pods = run.check_pods([pod_reply(run, i, prefix=prefix) for i in indexes])
    return pods, [f'{i+10:064x}' for i in indexes], [f'{i+sandbox_base:064x}' for i in indexes]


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


def _expected_observer(arm, *, grouped, cached, startup_400, memory_start):
    """Select the native binding program for the batch under test."""
    from modules.benchmarks.wasm_memory import runtime
    if memory_start and arm == 'shim-wasmer':
        return runtime.DENSE_SHIM_WASMER_MEMORY_BIND_NATIVE
    if grouped:
        return runtime._STARTUP_GROUPS[arm]
    if cached:
        return runtime._CACHED_BIND[arm]
    if startup_400:
        return {'runc-python': runtime.DENSE_STARTUP_400_TIMED_NATIVE,
                'crun-python': runtime.DENSE_CRUN_PYTHON_BIND_NATIVE,
                'crun-wamr': runtime.DENSE_STARTUP_400_WAMR_NATIVE,
                'crun-wasmtime': runtime.DENSE_STARTUP_400_WASMTIME_NATIVE}[arm]
    return {
        'crun-python': runtime.DENSE_CRUN_PYTHON_NATIVE,
        'crun-wasmedge': runtime.DENSE_WASMEDGE_NATIVE,
        'crun-wasmer': runtime.DENSE_WASMER_NATIVE,
        'crun-wasmtime': runtime.DENSE_WASMTIME_NATIVE,
        'shim-wasmtime': runtime.DENSE_SHIM_WASMTIME_NATIVE,
        'shim-wasmer': runtime.DENSE_SHIM_WASMER_BIND_NATIVE,
        'shim-wasmedge': runtime.DENSE_SHIM_WASMEDGE_NATIVE,
        'crun-wamr': runtime.DENSE_NATIVE,
        'runc-python': runtime.DENSE_NATIVE,
    }[arm]


def _runtime_class_reply(run, mutation):
    """Match the selected runtime's class or inject the requested class change."""
    from modules.benchmarks.wasm_memory import runtime
    if run.arm == 'runc-python':
        return None
    api = runtime.wamr.runtime_class(run.runtime_owner, arm=run.arm)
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
        key = 'io.continuum.crun' if run.arm.startswith('crun-') else 'io.continuum.artifact'
        api['metadata']['annotations'][key] = 'f'*64
    if mutation == 'runtime-env-patch':
        api['metadata']['annotations']['io.continuum.environment-patch'] = 'f'*64
    return api


def _application_log(path, hold, recheck, mutation):
    """Match the worker's CRI frames and log identity on both sides of sampling."""
    raw = (b'2026-11-23T12:00:00.000000001Z stdout F Hello, World!\n'
           + f'2026-11-23T12:00:00.000000002Z stdout F Sleeping for {hold} seconds\n'
           .encode())
    inode = int(path.split('/')[-3].split('-')[-1])
    if mutation == 'log-stderr':
        raw = raw.replace(b'stdout F', b'stderr F')
    if recheck and mutation == 'log-restamped':
        raw = raw.replace(b'002Z', b'003Z')
    if recheck and mutation == 'log-replaced':
        inode += 100
    return json.dumps({'boot_id': UID, 'path': path, 'bytes': len(raw),
        'device': 11 if recheck and mutation == 'log-moved' else 10,
        'inode': 20 if mutation == 'log-reused' else inode,
        'sha256': hashlib.sha256(raw).hexdigest(),
        'data': base64.b64encode(raw).decode()}).encode()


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


class WasmRuntimeCase(unittest.TestCase):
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
    def _task_list(cids, sids, mutation, capacity, offset):
        tasks = 'TASK PID STATUS\n'+''.join(cid+' '+str(1000+offset+i)+' RUNNING\n'
            for i, cid in enumerate(cids) if i or mutation != 'missing-task')
        if mutation == 'extra-task':
            tasks += cids[0]+' 1000 RUNNING\n'
        elif mutation == 'bad-task':
            tasks = tasks.replace('1000 RUNNING', '1000', 1)
        elif mutation == 'wrong-pid':
            tasks = tasks.replace('1000 RUNNING', '3200 RUNNING', 1)
        elif mutation == 'stopped-task':
            tasks = tasks.replace('1000 RUNNING', '1000 STOPPED', 1)
        tasks += ''.join(sid+' '+str(2000+offset+i)+
            (' STOPPED\n' if mutation == 'pause-task' else ' RUNNING\n')
            for i, sid in enumerate(sids))
        if capacity:
            tasks += ''.join(f'{90000+i:064x} {10000+i} RUNNING\n'
                             for i in range(2 * (capacity-len(cids))))
        return tasks.encode()

    def _route_batch(self, run, command, original, mutation, *, payload=None):
        from modules.benchmarks.wasm_memory import runtime
        crun = runtime.wamr.check_runtime.crun_spec('crun-python')
        recorded = original is None
        if recorded:
            original = run._read(run.artifacts[f'command-{run.serial:04d}.stdout'])
        digest = hashlib.sha256(original).hexdigest()
        if recorded:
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
                  cohort=100, memory=False, replay_owner=None, offset=0):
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
                dense and (cohort == 100 or memory) and arm.endswith('-wasmedge')) or (
                startup_400 and (spec is not None or arm in ('crun-wasmer', 'crun-wasmedge')))
            strict_shim = spec is not None and (cached or memory or not dense)
            handler = spec['handler'] if spec else '' if arm == 'runc-python' else arm
            hold = 6000 if run.memory else 60
            pods, cids, sids = _binding_pods(run, offset, width, replay_owner)
            apps, pauses = 1000+offset, 2000+offset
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
                    for pid in (apps+i, pauses+i):
                        observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                            {'crun-wamr': runtime.WAMR_EXECUTABLE,
                             'crun-wasmedge': runtime.WASMEDGE_EXECUTABLE,
                             'crun-wasmtime': runtime.WASMTIME_EXECUTABLE,
                             'crun-wasmer': runtime.WASMER_EXECUTABLE}.get(
                                arm, runtime.raw_trace.NATIVE) if pid < 2000
                            else runtime.raw_trace.NATIVE), {'action': 'process', 'pid': pid})
                    metadata = pods[i]['metadata']
                    memory_start = memory and cohort == 100 and not (
                        replay_owner.started if replay_owner else run.serial)
                    reader = (runtime._WASMER_START_LOG
                              if (startup_400 or memory_start) and arm == 'shim-wasmer'
                              else runtime.raw_trace.NATIVE)
                    observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                        reader), {'action': 'log', 'path':
                        '/var/log/pods/default_'+metadata['name']+'_'+metadata['uid']+
                        '/empty/0.log'})
                observe(('sudo', '-n', 'ctr', '--address', runtime.CONTAINERD,
                         '-n', 'k8s.io', 'tasks', 'list'))
                observe(('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', runtime.NATIVE),
                    {'action': 'runtime', 'sandboxes': sorted(sids), 'binary': '',
                     'arm': arm, 'task_pids': list(range(apps, apps+width)),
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
                            cids[i]: {'pid': apps+i, 'start_ticks': 10+i}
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
                if replay_owner is not None:
                    return raw
                run.serial += 1
                limit = runtime.DENSE_400_LIST_LIMIT if grouped else runtime.NATIVE_STREAM_LIMIT
                runtime._Run.save(run, f'command-{run.serial:04d}.stdout', raw, stream_limit=limit)
                return raw

            def command(_guest, argv, *, payload=None, **_kwargs):
                # Native-shaped replies cover the fixed command matrix, not an execution mock API.
                # pylint: disable=too-many-return-statements
                if dense and argv[-1] == _expected_observer(
                        arm, grouped=grouped, cached=cached, startup_400=startup_400,
                        memory_start=memory and cohort == 100 and not run.serial):
                    self.assertEqual(json.loads(payload)['arm'], arm)
                    return dense_reply(_guest)
                if arm == 'crun-python':
                    if (startup_400 or dense and memory) and argv[:4] == (
                            '/usr/bin/python3', '-I', '-B', '-c'):
                        self.assertEqual(argv[-1], runtime.CRUN_PYTHON_ROUTE)
                        self.assertEqual(_guest, run.worker)
                        self.assertEqual(_kwargs['timeout'], 20)
                        return self._route_batch(run, command, None, mutation, payload=payload)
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
                        address = '456' if replay_owner and replay_owner.started else '123'
                        return ('libyajl.so.2 => '+crun['prefix']+'/lib/libyajl.so.2 (0x'
                                +address+')\n').encode()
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
                        'info': {'sandboxID': sids[index], 'pid': apps+index}}).encode()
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
                                 'pid': (apps+index if mutation == 'task-overlap'
                                         else pauses+index)}}).encode()
                if argv[-2:] == ('tasks', 'list'):
                    return self._task_list(cids, sids,
                        mutation, cohort if dense and (run.memory or startup_400) else 0, offset)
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
                    index = request['pid']-(pauses if pause else apps)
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
                    return _application_log(request['path'], hold, bool(run.serial), mutation)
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
                    self.assertEqual(request['task_pids'], list(range(apps, apps+width)))
                native = {'boot_id': UID, 'containerd': {'pid': 100, 'start_ticks': 10,
                    'executable': '/usr/bin/containerd', 'sha256': 'b'*64}, 'runc': {
                    'path': '/usr/bin/runc', 'sha256': 'a'*64, 'configured_binary': '',
                    'version': 'runc version 1.1.12'},
                    'shims': {sid: {'pid': (pauses+i if mutation != 'unrelated-shim' else 3000+i)
                        if spec else 200+offset+i,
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
                                pid=apps+index, start_ticks=10+index, host_pid_namespace=False,
                                argv_truncated=False, bound_task_pid=True))
                        if replay_owner and replay_owner.started:
                            candidates.reverse()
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
            return self._check_binding(run, pods, command, mutation=mutation,
                                       measurements=measurements, route_calls=route_calls,
                                       native=dense_reply(run.worker) if replay_owner else None)

    def _check_binding(self, run, pods, command, *, mutation, measurements, route_calls, native):
        from modules.benchmarks.wasm_memory import runtime
        arm, width = run.arm, len(pods)
        api = _runtime_class_reply(run, mutation)
        if native is not None:
            if arm == 'crun-python':
                return native, api, self._route_batch(run, command, native, mutation)
            return (native,) if arm == 'runc-python' else (native, api)
        with patch.object(runtime._Run, 'command', side_effect=command) as worker_call, \
                patch.object(runtime._Run, 'kube',
                             return_value=json.dumps(api).encode()) as api_call:
            if run.count != 10:
                run.dense_bind(pods)
                self.assertEqual(len(run.dense_starts), width)
                self.assertEqual(len(run.dense_batches), 1)
                if (run.dense_startup_400 or run.memory) and arm in ADDON_ARMS:
                    self.assertEqual(worker_call.call_count, 2 if arm == 'crun-python' else 1)
                    self.assertEqual(api_call.call_count, 1)
                    self.assertEqual(len(run.dense_processes), width*(2 if arm in SHIM_ARMS else 3))
                if arm == 'crun-python':
                    crun = runtime.wamr.check_runtime.crun_spec(arm)
                    self._assert_python_route(run, crun, route_calls)
                if run.memory:
                    rebound = run.dense_memory_rebind(pods)
                    self.assertEqual(len(rebound), 1)
                    if arm in MAPPED_ARMS:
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

    @staticmethod
    def _cleanup_bindings(run, bound, *, corrupt=False):
        from modules.benchmarks.wasm_memory import runtime
        run.pod_uids = {'pod-'+str(i): 'uid-'+str(i) for i in range(run.count)}
        width = run.startup_bind_limit
        for offset in range(0, bound, width):
            proof = {'pods': {}, 'application_processes': {}, 'sandbox_processes': {},
                     'runtime': {'shims': {}}}
            for index in range(offset, min(offset+width, bound)):
                cid, sid = f'{index+1:064x}', f'{index+run.count+1:064x}'
                uid = 'uid-'+str(index)
                run.cri[uid] = {'container_id': cid, 'sandbox_id': sid}
                proof['pods'][uid] = run.cri[uid]
                proof['application_processes'][cid] = {'host_pid': 1000+index,
                                                       'start_ticks': index+1}
                proof['sandbox_processes'][sid] = {'host_pid': 2000+index,
                                                  'start_ticks': index+1}
                shim_pid = (2000 if run.arm.startswith('shim-') else 3000)+index
                proof['runtime']['shims'][sid] = {'pid': shim_pid, 'start_ticks': index+1}
            raw = runtime.canonical_json(proof)
            name = 'proof-'+str(offset)+'.json'
            run.save(name, raw)
            uids = [f'uid-{i}' for i in range(offset, min(offset+width, bound))]
            run.dense_batches.append({'pod_uids': uids, 'proof': {'file': run.artifacts[name],
                'sha256': 'f'*64 if corrupt else hashlib.sha256(raw).hexdigest()}})
        return width
