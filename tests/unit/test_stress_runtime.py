"""Offline contracts for CPU stress execution, evidence and cleanup."""
# pylint: disable=missing-function-docstring,import-outside-toplevel,protected-access

from copy import deepcopy
from dataclasses import replace
import io
import hashlib
import json
import sys
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime
from modules.benchmarks.execution import (
    BenchmarkFailure, CaptureFailure, capture,
)
from modules.benchmarks.result_bundle import load_result_bundle
from tests.unit.kubernetes_fixtures import kata_options


ROOT = Path(__file__).resolve().parents[2]
TOKEN = 'a'*32
UID = 'a0000000-0000-0000-0000-000000000001'
PIN = {'source_ref': 'docker.io/ansk/empty@sha256:'
       '77279690bb0e6163ac4065317a655649dbffc2f1961a4b1408e61cadd592fa9f',
       'config_digest': 'sha256:'
       '22248140fcc5a027cb8c041179b401f1ccf635a1c8e6744e47dfc3ebadcf8c87'}


def inspected_image(reference):
    """Match the pinned leaf, image config and inherited shell CMD."""
    config = {'Cmd': ['sh', '-c', 'stress-ng --cpu 1 --timeout $TIMEOUT'],
              'Env': ['PATH=/usr/bin', 'TIMEOUT=30s']}
    return {'status': {'id': PIN['config_digest'], 'repoDigests': [reference]},
            'info': {'imageSpec': {'config': config}}}


def resource_status():
    """Represent the default limits in CRI's serialized Linux resources."""
    return {'oomScoreAdj': '1000', 'cpuQuota': '0', 'memoryLimitInBytes': '0',
            'cpuPeriod': '100000', 'cpuShares': '2', 'cpusetCpus': '', 'cpusetMems': '',
            'memorySwapLimitInBytes': '0'}


def sandbox_info(sid, metadata):
    """Match the default runc handler and BestEffort sandbox annotations."""
    uid = metadata['uid']
    annotations = {'io.kubernetes.cri.sandbox-id': sid, 'io.kubernetes.cri.sandbox-uid': uid,
                   'io.kubernetes.cri.sandbox-cpu-period': '100000',
                   'io.kubernetes.cri.sandbox-cpu-shares': '2',
                   'io.kubernetes.cri.sandbox-cpu-quota': '0',
                   'io.kubernetes.cri.sandbox-memory': '0'}
    return {'runtimeType': 'io.containerd.runc.v2', 'snapshotKey': sid, 'snapshotter': 'overlayfs',
            'runtimeHandler': '', 'image': 'pause-image',
            'runtimeSpec': {'annotations': annotations, 'linux': {
                'cgroupsPath': 'kubepods-besteffort-pod'+uid.replace('-', '_')+
                '.slice:cri-containerd:'+sid, 'resources': {'cpu': {'shares': 2}}}},
            'config': {'metadata': {k: v for k, v in metadata.items() if k != 'attempt'},
                       'linux': {'resources': {'cpu_period': 100000, 'cpu_shares': 2}}}}


def stress_info(cid, timeout, sid, reference, uid):
    """Supply the containerd CRI views of the effective workload."""
    process = {'oomScoreAdj': 1000, 'args': ['sh', '-c', 'stress-ng --cpu 1 --timeout $TIMEOUT'],
               'env': ['TIMEOUT=30s', 'TIMEOUT='+timeout]}
    resources = {'cpu': {'period': 100000, 'shares': 2}, 'memory': {}}
    annotations = {'io.kubernetes.cri.sandbox-id': sid, 'io.kubernetes.cri.sandbox-uid': uid,
                   'io.kubernetes.cri.image-name': reference}
    group = 'kubepods-besteffort-pod'+uid.replace('-', '_')+'.slice:cri-containerd:'+cid
    config = {'metadata': {'name': 'empty'}, 'envs': [{'key': 'TIMEOUT', 'value': timeout}],
              'image': {'image': PIN['config_digest']},
              'linux': {'resources': {'cpu_period': 100000, 'cpu_shares': 2,
                                      'oom_score_adj': 1000}}}
    return {'runtimeType': 'io.containerd.runc.v2', 'snapshotter': 'overlayfs',
            'snapshotKey': cid, 'config': config, 'runtimeSpec': {'annotations': annotations,
                'process': process, 'linux': {'resources': resources, 'cgroupsPath': group}}}


def prepared(root, workers=1, pods=8, *, runtime='runc', vcpus=2):
    """Resolve real composed documents and the maintained runtime and metrics provider."""
    options = kata_options(runtime, metrics=True)
    options.update(kube_deployment='pod', cache_worker=True)
    documents = {
        'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
            'provider': {'name': 'qemu', 'config': {'base_path': str(root/'runtime'),
                'cpu_pin': True, 'delete_on_exit': True, 'guest_release': '22.04'}}},
        'software': {'kind': 'ContinuumSoftware', 'schema_version': 1,
            'software': {'modules': [{'id': 'stock', 'type': 'kube_kata',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': options}]}},
        'experiment': {'kind': 'ContinuumExperiment', 'schema_version': 1,
            'use': {'environment': './environment.yaml', 'software': './software.yaml'},
            'run': {'targets': ['infrastructure', 'software', 'benchmark']},
            'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                'resources': {'vms': {'count': workers+1, 'spec': {
                    'cores': vcpus, 'memory_gb': 16, 'cpu_quota': 1.0}}}}]},
            'benchmark': {'id': 'cpu', 'type': 'stress',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': {
                    'runtime': runtime, 'pods': pods, 'stress_app_timeout': 60,
                    'image_pins': {'worker': PIN}}}},
    }
    for name, document in documents.items():
        (root/(name+'.yaml')).write_text(yaml.safe_dump(document))
    return prepare_lock(resolve_experiment(root/'experiment.yaml'))


def run_fixture(root, workers=1, pods=8):
    """Create only private local output paths, with inert admitted guest identities."""
    from modules.benchmarks.stress import runtime
    directory = root/TOKEN
    directory.mkdir(mode=0o700)
    (directory/'benchmark').mkdir(mode=0o700)
    guests = tuple(SimpleNamespace(vm_id=i, name='worker' if i == 2 else f'worker{i}',
                                   ip=f'192.0.2.{i}') for i in range(2, workers+2))
    return runtime._Run(directory, SimpleNamespace(ssh_key=root/'key', known_hosts=root/'known'),
        SimpleNamespace(vm_id=1, name='controller', ip='192.0.2.1'),
        guests,
        '127.0.0.1:5000/r07-stress@'+PIN['source_ref'].partition('@')[2], PIN['config_digest'],
        pods, vcpus=2)


def pod_reply(run, index, phase='Running'):
    """Model the native API defaults and initial container identity."""
    spec = deepcopy(run.request['spec']['template']['spec'])
    worker = run.workers[index % len(run.workers)]
    spec['nodeName'] = worker.name
    uid = f'a0000000-0000-0000-0000-{index+10+(1000 if run.warming else 0):012d}'
    return {'kind': 'Pod', 'apiVersion': 'v1',
        'metadata': {'name': 'stress-pod-'+str(index), 'namespace': 'default', 'uid': uid,
            'labels': run.labels, 'ownerReferences': [{'apiVersion': 'batch/v1', 'kind': 'Job',
                'controller': True, 'uid': run.uid or UID, 'name': run.name}]},
        'spec': spec, 'status': {'phase': phase, 'qosClass': 'BestEffort', 'hostIP': worker.ip,
        'containerStatuses': [{'name': 'empty', 'restartCount': 0,
            'image': run.config_digest, 'imageID': run.reference,
            'containerID': 'containerd://'+f'{index+10:064x}', 'state': {
                'running': {'startedAt': 'now'}} if phase == 'Running' else {
                'terminated': {'exitCode': 0}}}]}}


def node_list(guests, boots, *, vcpus=2):
    """Match the Ready controller and workers against their known boot IDs."""
    return json.dumps({'items': [{
        'metadata': {'name': guest.name, 'uid': 'b'+boots[guest.vm_id][1:],
                     'labels': {'kubernetes.io/hostname': guest.name}},
        'status': {'nodeInfo': {'bootID': boots[guest.vm_id]},
            'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
            'conditions': [{'type': 'Ready', 'status': 'True'}],
            'capacity': {'cpu': str(vcpus)}, 'allocatable': {'pods': '110'}}}
        for guest in guests.values()]}).encode()


def binding_records(run, pod):
    """Provide one attempt-zero CRI pair, before any engine-specific substitutions."""
    uid = pod['metadata']['uid']
    cid = pod['status']['containerStatuses'][0]['containerID'].split('://')[1]
    sid = 'c'+cid[1:]
    record = {'status': {'id': cid, 'state': 'CONTAINER_RUNNING',
        'metadata': {'name': 'empty', 'attempt': 0},
        'labels': {'io.kubernetes.pod.uid': uid}, 'imageRef': run.reference,
        'logPath': '/var/log/pods/default_'+pod['metadata']['name']+'_'+uid+'/empty/0.log'},
        'info': {'sandboxID': sid, 'pid': 500}}
    record['status']['createdAt'] = '2026-12-18T07:48:43.305067072Z'
    sandbox = {'status': {'id': sid, 'state': 'SANDBOX_READY',
        'metadata': {'uid': uid, 'name': pod['metadata']['name'], 'namespace': 'default',
                     'attempt': 0}}}
    timeout = '10' if run.warming else '60s'
    record['info'].update(stress_info(cid, timeout, sid, run.reference, uid))
    record['status']['image'] = {'image': PIN['config_digest']}
    record['status']['resources'] = {'linux': resource_status()}
    sandbox['info'] = sandbox_info(sid, sandbox['status']['metadata'])
    sandbox['status']['runtimeHandler'] = ''
    return record, sandbox


def metric(name, *, pod=False, timestamp='2026-11-23T12:00:00Z', window='15s'):
    """Metrics API times are raw scrape operands, not the controller clock."""
    result = {'metadata': {'name': name, 'namespace': 'default'},
              'timestamp': timestamp, 'window': window}
    if pod:
        result['metadata']['labels'] = {
            'continuum.io/run': TOKEN, 'continuum.io/procedure': 'stress',
            'controller-uid': UID, 'batch.kubernetes.io/controller-uid': UID,
            'job-name': 'stress-'+TOKEN, 'batch.kubernetes.io/job-name': 'stress-'+TOKEN}
    usage = {'cpu': '123456n', 'memory': '1234Ki'}
    result.update(containers=[{'name': 'empty', 'usage': usage}] if pod else [], usage=usage)
    return result


def worker_cpu(step=1, *, vcpus=2):
    """Model the worker kernel's aggregate and per-vCPU rows in one boot."""
    scales = {'cpu': vcpus, **{f'cpu{i}': 1 for i in range(vcpus)}}
    return {'boot_id': UID, 'boot_id_after': UID, 'ticks_per_second': 100,
            'before_ns': step*100, 'after_ns': step*100+10,
            'rows': [f'{name} {step*scale} 0 1 4 3 2 0 0 0 0'
                     for name, scale in scales.items()]}


class WorkerMetricsTests(unittest.TestCase):
    """NodeMetrics list reads must establish one complete worker set."""

    def test_retry_requires_one_response_covering_every_worker(self):
        from modules.benchmarks import kubernetes_metrics as metrics
        first = metric('left')
        right = metric('right')
        fresh = metric('left', timestamp='2026-11-23T12:00:30Z')
        responses = [json.dumps({'items': rows}).encode() for rows in
                     ([first], [right], [right, metric('controller'), fresh])]
        with (patch.object(metrics.time, 'monotonic', side_effect=[1, 2, 5, 6, 9, 10]),
              patch.object(metrics.time, 'sleep') as sleep):
            query = Mock(side_effect=responses)
            pause = Mock()
            rows = metrics.read_worker_metrics(query, ('left', 'right'), 11, retry_missing=True,
                                               poll_seconds=3, pause=pause)
        self.assertEqual(list(rows), ['left', 'right'])
        self.assertEqual(rows, {'left': fresh, 'right': right})
        self.assertEqual([c.kwargs['timeout'] for c in query.call_args_list], [10, 6, 2])
        self.assertEqual([c.args for c in pause.call_args_list], [(3,), (3,)])
        sleep.assert_not_called()

    def test_bad_worker_requests_never_query_and_bad_replies_never_retry(self):
        from modules.benchmarks import kubernetes_metrics as metrics
        query = Mock()
        for workers in ((), 'left', [''], ['left', 'left'], ['left', None]):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                metrics.read_worker_metrics(query, workers, 100, retry_missing=True)
        query.assert_not_called()
        one, two, controller = map(metric, ('left', 'right', 'controller'))
        for rows, retry in (([one], False), ([one, one, two], True), ({}, True),
                            ([one, two, controller, controller], True),
                            ([one, two, None], True), ([one, {'metadata': {}}], True)):
            query = Mock(side_effect=[json.dumps({'items': rows})])
            with (self.subTest(rows=rows), patch.object(metrics.time, 'monotonic', return_value=1),
                  patch.object(metrics.time, 'sleep') as sleep, self.assertRaises(ValueError)):
                metrics.read_worker_metrics(query, ('left', 'right'), 100, retry_missing=retry)
            query.assert_called_once()
            sleep.assert_not_called()

    def test_complete_response_at_deadline_is_too_late(self):
        from modules.benchmarks import kubernetes_metrics as metrics
        query = Mock(return_value=json.dumps({'items': [metric('left')]}))
        with (patch.object(metrics.time, 'monotonic', side_effect=[1, 2]),
              self.assertRaisesRegex(ValueError, 'acquisition deadline')):
            metrics.read_worker_metrics(query, ('left',), 2, retry_missing=True)
        query.assert_called_once_with('get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes',
                                      timeout=1)

    def test_missing_worker_retries_with_native_receipts_during_and_after_job(self):
        from modules.benchmarks.stress import runtime
        partial = json.dumps({'items': [metric('controller')]}).encode()
        complete = json.dumps({'items': [metric('worker')]}).encode()
        raw = json.dumps(worker_cpu()).encode()
        for phase in ('running', 'terminal'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.nodes[2] = {'boot_id': UID}
                run.uid = UID
                replies = [partial, complete, b'{"items":[]}']
                replies.insert(0 if phase == 'terminal' else len(replies), raw)
                with (patch.object(runtime.execution, 'capture',
                                   side_effect=[(0, body, b'') for body in replies]),
                      patch.object(run, 'pods', return_value=[]) as census,
                      patch.object(runtime.time, 'sleep') as sleep):
                    counters = run._worker_cpu() if phase == 'terminal' else None
                    run.sample(phase, terminal_cpu=counters)
                sleep.assert_called_once_with(1)
                self.assertEqual(census.call_count, 2)
                self.assertEqual(len(run.samples), 1)
                sample = run.samples[0]
                self.assertEqual(sample['phase'], phase)
                self.assertEqual(sample['records']['worker']['raw'], metric('worker'))
                saved = run.directory/'benchmark'
                calls = list(map(json.loads, (saved/'commands.jsonl').read_bytes().splitlines()))
                self.assertEqual([row['argv'][-1].split('/')[-1] for row in calls
                                  if row['vm_id'] == 1], ['nodes', 'nodes', 'pods'])
                self.assertEqual([(saved/(r['receipt']+'.stdout')).read_bytes() for r in calls],
                                 replies)

    def test_running_metrics_deadline_caps_retries_without_saving_partial_sample(self):
        from modules.benchmarks.stress import runtime
        for budget, limit in ((60, 20), (0.5, 0.5)):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.deadline = 10+budget
                with (patch.object(runtime.time, 'monotonic', return_value=10) as clock,
                      patch.object(runtime.time, 'sleep') as sleep,
                      patch.object(runtime.execution, 'capture',
                                   return_value=(0, b'{"items":[]}', b'')) as query):
                    def expire(_seconds, monotonic=clock, deadline=10+limit):
                        monotonic.return_value = deadline

                    sleep.side_effect = expire
                    with self.assertRaisesRegex(ValueError, 'acquisition deadline'):
                        run.sample('running')
                sleep.assert_called_once_with(min(1, limit))
                query.assert_called_once()
                self.assertEqual(query.call_args.args[-1], limit)
                self.assertEqual((run.directory/'benchmark/command-0001.stdout').read_bytes(),
                                 b'{"items":[]}')
                self.assertFalse(run.samples)

    def test_invalid_worker_metrics_never_retry_and_preserve_native_responses(self):
        from modules.benchmarks.stress import runtime
        node = metric('worker')
        for phase, rows, code in (
            ('running', [node, node], 0), ('baseline', [node, node], 0),
            ('running', {}, 0), ('running', [], 1), ('baseline', {}, 0), ('baseline', [], 1),
        ):
            with self.subTest(phase=phase, rows=rows, code=code), \
                    tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                output = json.dumps({'items': rows}).encode()
                error = b'actual native failure' if code else b''
                with patch.object(runtime.execution, 'capture',
                                  return_value=(code, output, error)) as native_capture, \
                        patch.object(runtime.time, 'sleep') as sleep, \
                        self.assertRaises(ValueError):
                    run.sample(phase)
                native_capture.assert_called_once()
                sleep.assert_not_called()
                saved = run.directory/'benchmark'
                self.assertEqual((saved/'command-0001.stdout').read_bytes(), output)
                self.assertEqual((saved/'command-0001.stderr').read_bytes(), error)
                self.assertEqual(run.samples, [])


class WorkerCpuTests(unittest.TestCase):
    """Exercise guest accounting and the owner-side sampling interval."""

    def test_worker_cpu_rejects_reboots_bad_rows_and_stale_accounting(self):
        from modules.benchmarks.stress.cpu import worker_counters
        previous = worker_counters(json.dumps(worker_cpu()), UID, None)
        current = worker_cpu(2)
        with self.assertRaisesRegex(ValueError, 'boot changed'):
            restarted = {**current, 'boot_id': TOKEN, 'boot_id_after': TOKEN}
            worker_counters(json.dumps(restarted), TOKEN, previous)
        rows = current['rows']
        for fields in (
            {'boot_id': TOKEN}, {'boot_id_after': TOKEN}, {'ticks_per_second': True},
            {'ticks_per_second': 0}, {'ticks_per_second': 250}, {'before_ns': 110},
            {'after_ns': 190}, {'rows': rows[:-1]}, {'rows': rows+[rows[1]]},
            {'rows': [*rows[:2], rows[2].replace('cpu1', 'cpu2')]},
            {'rows': ['cpu 1 2 3', *rows[1:]]}, {'rows': dict.fromkeys(rows)},
            {'rows': [0, *rows[1:]]},
            {'rows': [rows[0].replace(' 4 ', ' -4 '), *rows[1:]]},
            {'rows': [rows[0].replace(' 4 ', ' 0 ', 1), *rows[1:]]},
            {'rows': [*rows[:2], worker_cpu()['rows'][2]]},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                worker_counters(json.dumps({**current, **fields}), UID, previous)
        # Native iowait can decrease independently of advancing non-overlapping counters.
        rows[0] = rows[0].replace(' 3 ', ' 0 ')
        self.assertEqual(worker_counters(json.dumps(current), UID, previous)['ticks']['cpu'][4], 0)

    def test_worker_cpu_rows_must_match_declared_vcpu_count(self):
        from modules.benchmarks.stress.cpu import worker_counters
        for expected, actual in ((2, 4), (4, 2), (4, 3), (4, 5)):
            with self.subTest(expected=expected, actual=actual), self.assertRaises(ValueError):
                worker_counters(json.dumps(worker_cpu(vcpus=actual)), UID, None, vcpus=expected)

    def test_worker_cpu_keeps_native_receipt_even_when_terminal_counters_stall(self):
        from modules.benchmarks.stress import runtime
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            run.nodes[run.workers[0].vm_id] = {'boot_id': UID}
            raw = json.dumps(worker_cpu()).encode()
            stale = json.dumps({**worker_cpu(2), 'rows': worker_cpu()['rows']}).encode()
            api = [json.dumps({'items': [metric('worker')]}).encode(), b'{"items":[]}']
            with (patch.object(run, 'kube', side_effect=api*2),
                  patch.object(runtime.execution, 'capture',
                               side_effect=[(0, raw, b''), (0, stale, b'')])):
                run.sample('baseline')
                with self.assertRaisesRegex(ValueError, 'stalled'):
                    run._worker_cpu()
            directory = run.directory/'benchmark'
            first, last = map(json.loads, (directory/'commands.jsonl').read_bytes().splitlines())
            self.assertEqual(first['argv'], ['/usr/bin/python3', '-I', '-B', '-c',
                                             runtime.WORKER_CPU])
            self.assertEqual(first['vm_id'], run.workers[0].vm_id)
            self.assertEqual(len(run.samples), 1)
            self.assertEqual(first['receipt'], run.samples[0]['worker_cpu']['worker']['receipt'])
            for command, output in ((first, raw), (last, stale)):
                self.assertEqual((directory/(command['receipt']+'.stdout')).read_bytes(), output)
            self.assertFalse((directory/'cpu-2.json').exists())

    def test_worker_cpu_window_requires_ordered_owner_reads_around_job_polls(self):
        from modules.benchmarks.stress.cpu import completion_timing

        def cycle(phase, metrics, counter):
            return {'phase': phase, 'owner_before_ns': metrics, 'owner_after_ns': metrics+1,
                    'worker_cpu': {'worker': {'owner_before_ns': counter,
                                              'owner_after_ns': counter+2}}}

        rows = [cycle('baseline', 0, 1), cycle('running', 9, 10),
                cycle('running', 19, 20), cycle('terminal', 27, 25)]
        times = {'submission_before_ns': 3, 'last_incomplete_before_ns': 12,
                 'terminal_before_ns': 22, 'terminal_after_ns': 25}
        timing = completion_timing(rows, ('worker',), **times)
        self.assertEqual(timing, {**times, 'observed_elapsed_ns': 22,
            'worker_bounds': {'worker': {'baseline_lead_ns_max': 2, 'terminal_lag_ns_max': 2}},
            'clock': 'Continuum owner CLOCK_MONOTONIC_RAW', 'cpu_clock_equivalence': False,
            'scope': 'submission until observed current Job+Pod completion'})
        for series in (rows[:-1], rows[1:], rows[::3], rows[:1]+rows[1:3][::-1]+rows[3:],
                       [rows[0], rows[0], *rows[2:]]):
            with self.subTest(series=series), self.assertRaises(ValueError):
                completion_timing(series, ('worker',), **times)
        for key, invalid in (
            ('submission_before_ns', (2, 9, 10, 3.0)),
            ('last_incomplete_before_ns', (11, 19, float('nan'))),
            ('terminal_before_ns', (21, 25, 22.0)),
            ('terminal_after_ns', (22, 26, 2**64)),
        ):
            for value in invalid:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    completion_timing(rows, ('worker',), **{**times, key: value})
        for i, worker, key, value in (
            (0, False, 'owner_before_ns', False), (1, False, 'owner_after_ns', 9),
            (1, True, 'owner_before_ns', 9), (2, True, 'owner_after_ns', 20),
            (2, True, 'owner_before_ns', 20.0), (3, False, 'owner_before_ns', 26),
        ):
            with self.subTest(i=i, worker=worker, key=key, value=value), \
                    self.assertRaises(ValueError):
                changed = deepcopy(rows)
                target = changed[i]['worker_cpu']['worker'] if worker else changed[i]
                target[key] = value
                completion_timing(changed, ('worker',), **times)


class StressAdmissionTests(unittest.TestCase):
    """Resolve the selected VM shapes and worker requests before running either Job."""

    def test_actual_resolver_and_normal_dispatch_check_single_worker_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = prepared(root)
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id, 'stress')
            declaration, = locked.plan.phases[-1].images
            self.assertEqual(declaration.platform, 'linux/amd64')
            self.assertEqual(declaration.target_vm_ids, (2,))
            from modules.benchmarks.stress.descriptor import resolve_options
            for mutation in ({'pods': 4}, {'stress_app_timeout': True},
                             {'runtime': 'kata'}, {'runtime': []}, {'limits': {'cpu': 1}}):
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    resolve_options({**locked.experiment.benchmark.config, **mutation}, 'x', 'y')

    def test_only_the_two_worker_eight_pod_qemu_shape_can_use_four_cores(self):
        from modules.benchmarks.stress.runtime import planned_scope
        for arm, workers, pods in [('kata-qemu', 1, 8), ('kata-qemu', 2, 16),
                                   ('kata-qemu', 4, 8), ('runc', 2, 8), ('kata-fc', 2, 8)]:
            with (self.subTest(arm=arm, workers=workers, pods=pods),
                  tempfile.TemporaryDirectory() as t):
                locked = prepared(Path(t), workers, pods, runtime=arm, vcpus=4)
                with self.assertRaises(ValueError):
                    planned_scope(locked.experiment, locked.plan)
        with tempfile.TemporaryDirectory() as tmp:
            locked = prepared(Path(tmp), 2, 8, runtime='kata-qemu', vcpus=4)
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id, 'stress')
            infra = locked.experiment.infrastructure
            first, *rest = infra.resources
            changed = replace(first, spec=replace(first.spec, cores=2))
            mixed = replace(infra, resources=(changed, *rest))
            with self.assertRaises(ValueError):
                planned_scope(replace(locked.experiment, infrastructure=mixed), locked.plan)

    def test_firecracker_software_admits_only_the_supported_stress_protocol(self):
        from modules.runtime_dispatch import load_software_runtimes
        with tempfile.TemporaryDirectory() as tmp:
            locked = prepared(Path(tmp), runtime='kata-fc')
            selected = locked.experiment.benchmark
            self.assertEqual(len(load_software_runtimes(
                locked.experiment, locked.plan, repo_root=ROOT)), 1)
            foreign = replace(selected.descriptor, name='foreign')
            for other in (replace(selected, descriptor=foreign),
                          replace(selected, config={**selected.config, 'pods': 16}),
                          replace(selected, config={**selected.config, 'runtime': 'kata-qemu'})):
                with self.subTest(other=other.descriptor.name), self.assertRaises(ValueError):
                    load_software_runtimes(replace(locked.experiment, benchmark=other),
                                           locked.plan, repo_root=ROOT)

    def test_request_preserves_baked_command_timeout_and_absent_resources(self):
        from modules.benchmarks.stress import runtime
        request = runtime.job('owned', {'run': TOKEN}, ('worker',), 'pinned', count=8)
        self.assertEqual(request['spec']['parallelism'], 8)
        self.assertEqual(request['spec']['completions'], 8)
        spec = request['spec']['template']['spec']
        self.assertNotIn('nodeName', spec)
        self.assertNotIn('runtimeClassName', spec)
        container, = spec['containers']
        self.assertEqual(container['env'], [{'name': 'TIMEOUT', 'value': '60s'}])
        for key in ('command', 'args', 'resources'):
            self.assertNotIn(key, container)
        warmup = runtime.job('warmup', {}, ('worker',), 'pinned', count=1, warmup=True)
        self.assertEqual(warmup['spec']['parallelism'], 1)
        self.assertEqual(warmup['spec']['completions'], 1)
        warm_container, = warmup['spec']['template']['spec']['containers']
        self.assertEqual(warm_container, {**container, 'env': [{'name': 'TIMEOUT', 'value': '10'}]})

    def test_shipped_case_is_the_same_normal_resolved_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepared(root)
            document = yaml.safe_load((ROOT/'projects/kata-isolation/r07-cpu-runc-w1-p8.yaml')
                                      .read_bytes())
            document['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            (root/'experiment.yaml').write_text(yaml.safe_dump(document))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id, 'stress')


class StressRuntimeTests(unittest.TestCase):
    """Native effects stay inert while normal resolution and lifecycle code run."""

    def test_real_jobs_sample_every_worker_through_completion_and_cleanup(self):
        for workers, total in ((1, 8), (2, 8), (4, 32)):
            with self.subTest(workers=workers, total=total):
                self._exercise_jobs(workers, total)

    def test_kata_selection_reaches_both_jobs_and_portable_result(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm):
                self._exercise_jobs(1, 8, arm=arm)

    def _exercise_jobs(self, workers, total, *, arm='runc'):
        from modules.benchmarks.stress import runtime
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp), workers, total)
            (run.directory/'benchmark').rmdir()
            locked = prepared(Path(tmp), workers, total, runtime=arm)
            guests = {g.vm_id: g for g in (run.controller, *run.workers)}
            boots = {key: UID[:-1]+str(key) for key in guests}
            pulls, checked = [], []
            state = {'created': False, 'deleted': False, 'polls': 0, 'node_queries': 0}
            calls = []
            def kube(*args, payload=None, timeout=30):  # pylint: disable=too-many-return-statements
                calls.append((args, payload))
                if args[0] == 'create':
                    state.update(created=True, deleted=False, polls=0)
                    record = json.loads(payload)
                    record['metadata']['uid'] = ('b'+UID[1:]) if run.warming else UID
                    return json.dumps(record).encode()
                if args[0] == 'delete':
                    # The last read immediately before deletion checks current ownership.
                    self.assertEqual(state['polls'], 3 if run.warming else 4)
                    self.assertEqual(json.loads(payload)['preconditions'], {'uid': run.uid})
                    state['deleted'] = True
                    return b'{}'
                if args[:2] == ('get', 'nodes'):
                    return node_list(guests, boots)
                if args[:2] == ('get', 'runtimeclass'):
                    return json.dumps({'metadata': {'uid': UID, 'name': arm},
                                       'handler': arm}).encode()
                if args[:2] == ('get', 'job'):
                    if not state['created'] or state['deleted']:
                        return b''
                    state['polls'] += 1
                    record = deepcopy(run.request)
                    record['metadata']['uid'] = run.uid
                    record['status'] = ({'succeeded': run.count} if state['polls'] >= 2
                                        else {'active': run.count})
                    if state['polls'] >= (2 if run.warming else 3):
                        record['status']['conditions'] = [{'type': 'Complete', 'status': 'True'}]
                    return json.dumps(record).encode()
                if args[:2] == ('get', 'pods'):
                    rows = [] if not state['created'] or state['deleted'] else [
                        pod_reply(run, i, 'Succeeded' if state['polls'] >= 2 else 'Running')
                        for i in range(run.count)]
                    return json.dumps({'items': rows}).encode()
                if args[-1] == '/apis/metrics.k8s.io/v1beta1/nodes':
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 20)
                    if state['polls'] == 3 and not state['deleted']:
                        self.assertEqual(logs.call_count, workers+total)
                    state['node_queries'] += 1
                    return json.dumps({'items': [] if state['node_queries'] == 1
                                       else [metric(g.name) for g in guests.values()]}).encode()
                if args[-1].endswith('/pods'):
                    return json.dumps({'items': [metric('stress-pod-'+str(i), pod=True)
                                                for i in range(total)]}).encode()
                raise AssertionError(args)
            def bind(pod):
                uid = pod['metadata']['uid']
                cid = pod['status']['containerStatuses'][0]['containerID'].split('://')[1]
                index = int(cid, 16)-10
                run.cri[uid] = {'container_id': cid, 'sandbox_id': f'{100+index:064x}'}
                pid = 500+index//workers
                if arm != 'runc':
                    guest = run.hosts[run.assigned[uid]]
                    run.processes[uid] = {'boot_id': boots[guest.vm_id],
                                          'vmm': {'pid': pid, 'start_ticks': 50},
                                          'shim': {'pid': pid+100, 'start_ticks': 40}}
                else:
                    run.processes[uid] = {'host_pid': pid, 'start_ticks': 50}

            def kata_batch(worker, pods):
                self.assertEqual(len(pods), 1 if run.warming else total//workers)
                for pod in pods:
                    self.assertEqual(pod['spec']['nodeName'], worker.name)
                    bind(pod)

            def identity(node, _phase):
                local = {uid for uid, name in run.assigned.items() if name == node}
                self.assertEqual(len(local), 1 if run.warming else total//workers)
                self.assertTrue(all(uid in run.cri for uid in local))
                run.routes[node] = {'shims': {}}

            def command(guest, arguments, **kwargs):
                self.assertIn(guest, run.workers)
                if arguments[3] == 'pull':
                    if not pulls:
                        run.save('commands.jsonl', b'{"synthetic_transport":true}\n')
                    pulls.append(guest.vm_id)
                    return b''
                if arguments[3] == 'inspecti':
                    return json.dumps(inspected_image(run.reference)).encode()
                if arguments[:4] == ('/usr/bin/python3', '-I', '-B', '-c'):
                    self.assertFalse(run.warming)
                    if state['polls'] == 3 and not state['deleted']:
                        self.assertEqual(logs.call_count, workers)
                        self.assertEqual(state['node_queries'], 4)
                    return json.dumps(dict(worker_cpu(len(run.samples)+1),
                        boot_id=boots[guest.vm_id], boot_id_after=boots[guest.vm_id])).encode()
                if arguments[:4] == ('sudo', '-n', 'crictl', 'pods'):
                    return b'{"items":[]}'
                if arguments[2:5] == ('crictl', 'ps', '-a'):
                    return b'{"containers":[]}'
                gone = json.loads(kwargs['payload'])
                count = 1 if run.warming else total//workers
                expected = list(range(500, 500+count))
                if arm != 'runc':
                    expected.extend(range(600, 600+count))
                self.assertEqual(sorted(row['pid'] for row in gone['processes']), expected)
                checked.append((guest.vm_id, count))
                return json.dumps({'boot_id': boots[guest.vm_id],
                                   'absent': True, 'alive': []}).encode()
            def wait(seconds):
                if seconds == 10:
                    self.assertTrue(run.warming and state['deleted'])
                    self.assertFalse(run.samples or run.cpu_seen)
                    self.assertIn('warmup-cleanup.json', run.artifacts)
                    self.assertIn('warmup-runtime-proof.json', run.artifacts)
                elif state['deleted'] and not run.warming:
                    self.assertFalse(run.cri or run.assigned or run.exit_phases or run.completed)

            image = SimpleNamespace(immutable_ref=run.reference, identity=SimpleNamespace(
                manifest_digest=PIN['source_ref'].partition('@')[2],
                config_digest=PIN['config_digest']))
            declaration, = locked.plan.phases[-1].images
            deadline = run.deadline
            with (patch.object(runtime.shared, '_bound_images', return_value=(
                    guests, {'worker': (declaration, image)})),
                  patch.object(runtime, '_Run', return_value=run),
                  patch.object(run, 'kube', side_effect=kube),
                  patch.object(run, 'bind', side_effect=bind),
                  patch.object(run, '_bind_kata', side_effect=kata_batch) as batch,
                  patch.object(runtime.kata_cpu.KataRuntime, 'from_software', return_value=(
                      SimpleNamespace(class_uid=None, runtime=arm))) as software,
                  patch.object(run, '_runtime_identity', side_effect=identity),
                  patch.object(run, '_collect_log') as logs,
                  patch.object(run, 'command', side_effect=command),
                  patch.object(runtime.time, 'sleep', side_effect=wait) as sleep):
                evidence = runtime.run_benchmark(locked.experiment, locked.plan, None, None,
                                                 (), None, run.directory)
            if arm != 'runc':
                software.assert_called_once_with(locked.experiment, locked.plan, (), None)
                self.assertEqual(batch.call_count, workers*2)
            else:
                software.assert_not_called()
                batch.assert_not_called()
            sleep.assert_any_call(10)
            self.assertEqual(run.deadline, deadline)
            self.assertTrue(state['deleted'])
            self.assertEqual(run.completed, total)
            self.assertEqual(run.uid, UID)
            self.assertEqual(logs.call_count, workers+total)
            ids = list(range(2, 2+workers))
            self.assertEqual(pulls, ids)
            self.assertEqual(checked, [(i, n) for n in (1, total//workers) for i in ids])
            self.assertEqual([r['vm_id'] for r in evidence.images], ids)
            self.assertEqual([r['vm_id'] for r in evidence.placements], ids)
            self.assertEqual(evidence.resolved_inputs['pods'], total)
            self.assertEqual(evidence.resolved_inputs['runtime'], arm)
            self._check_measurements(run, boots)
            self._check_requests(run, calls, arm)
            self.assertEqual(state['node_queries'], 5)
            self.assertIn('cleanup.json', run.artifacts)
            self._check_result(run, locked, evidence)

    def _check_requests(self, run, calls, arm):
        creates = [json.loads(payload) for args, payload in calls if args[0] == 'create']
        self.assertEqual(len(creates), 2)
        for request, prefix in zip(creates, ('warmup-', ''), strict=True):
            spec = request['spec']['template']['spec']
            self.assertEqual(spec.get('runtimeClassName'), arm if arm != 'runc' else None)
            path = run.directory/'benchmark'/(prefix+'runtime-proof.json')
            self.assertEqual(json.loads(path.read_bytes())[arm].keys(), run.hosts.keys())
        self.assertNotEqual(creates[0]['metadata']['name'], creates[1]['metadata']['name'])
        self.assertNotEqual(creates[0]['metadata']['labels'], creates[1]['metadata']['labels'])

    def _check_measurements(self, run, boots):
        proof = json.loads((run.directory/'benchmark/warmup-runtime-proof.json').read_bytes())
        self.assertNotEqual(proof['job_uid'], UID)
        self.assertEqual(set(proof['assignments'].values()), run.hosts.keys())
        self.assertIsNone(json.loads((run.directory/
            'benchmark/warmup-completed.json').read_bytes())['timing'])
        self.assertEqual([row['phase'] for row in run.samples],
                         ['baseline', 'running', 'running', 'terminal'])
        self.assertEqual(len(run.cpu_seen), run.total)
        self.assertTrue(set(proof['pods']).isdisjoint(run.cri))
        self.assertTrue(run.samples[-1]['records']['worker']['duplicate'])
        completed = json.loads((run.directory/'benchmark/completed.json').read_bytes())
        self.assertGreater(completed['timing']['observed_elapsed_ns'], 0)
        self.assertFalse(completed['timing']['cpu_clock_equivalence'])
        timing = completed['timing']
        for row in run.samples:
            self.assertEqual(row['worker_cpu'].keys(), run.hosts.keys())
            for name, guest in run.hosts.items():
                self.assertEqual(row['worker_cpu'][name]['boot_id'], boots[guest.vm_id])
                self.assertIn(name, row['records'])
        self.assertEqual(timing['worker_bounds'].keys(), run.hosts.keys())
        self.assertEqual(completed['job']['status']['conditions'],
                         [{'type': 'Complete', 'status': 'True'}])
        for node in run.hosts:
            counters = [row['worker_cpu'][node] for row in run.samples]
            first, last = counters[0], counters[-1]
            for sample in run.samples[:-1]:
                self.assertLessEqual(sample['owner_after_ns'],
                                     sample['worker_cpu'][node]['owner_before_ns'])
            self.assertLessEqual(last['owner_after_ns'], run.samples[-1]['owner_before_ns'])
            self.assertLessEqual(first['owner_after_ns'], timing['submission_before_ns'])
            self.assertGreaterEqual(last['owner_before_ns'], timing['terminal_after_ns'])
            self.assertLessEqual(counters[1]['owner_after_ns'], timing['last_incomplete_before_ns'])
            self.assertLess(timing['last_incomplete_before_ns'], counters[2]['owner_before_ns'])
            self.assertLessEqual(counters[2]['owner_after_ns'], timing['terminal_before_ns'])
            self.assertEqual(last['ticks']['cpu'][0]-first['ticks']['cpu'][0], 6)
            self.assertEqual(timing['worker_bounds'][node]['terminal_lag_ns_max'],
                             last['owner_after_ns']-timing['terminal_after_ns'])
            self.assertEqual(timing['worker_bounds'][node]['baseline_lead_ns_max'],
                             timing['submission_before_ns']-first['owner_before_ns'])

    def _check_result(self, run, locked, evidence):
        from modules.benchmarks.stress import runtime
        (run.directory/'experiment_lock.json').write_bytes(locked.serialized)
        completion = SimpleNamespace(primary_failure=None, benchmark=evidence,
            directory=run.directory, phase_completed='benchmark', cleanup='verified',
            teardown_failure=None, delete_requested=True, run_id=TOKEN,
            lock_sha256=hashlib.sha256(locked.serialized).hexdigest())
        runtime.finalize_result(completion)
        bundle = load_result_bundle(run.directory)
        self.assertEqual(bundle['counts']['applications.completed'], run.total)
        self.assertEqual(bundle['counts']['applications.requested'], run.total)
        self.assertTrue(bundle['acceptance']['passed'])
        # Republish only this private fixture to exercise each incomplete artifact map.
        (run.directory/'result.json').unlink()
        for suffix in ('request', 'created', 'completed', 'runtime-proof',
                       'cleanup', 'settled'):
            role = 'warmup-'+suffix+'.json'
            saved = evidence.artifacts.pop(role)
            try:
                with self.subTest(missing=role), self.assertRaisesRegex(
                        RuntimeError, 'failed acceptance'):
                    runtime.finalize_result(completion)
                self.assertFalse(load_result_bundle(run.directory)['acceptance']['passed'])
            finally:
                evidence.artifacts[role] = saved
                (run.directory/'result.json').unlink()
        runtime.finalize_result(completion)
        self.assertTrue(load_result_bundle(run.directory)['acceptance']['passed'])

    def test_warmup_requires_verified_cleanup_before_settling_or_measurement(self):
        from modules.benchmarks.stress import runtime
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            primary = TimeoutError('owned warmup deletion unverified')
            with patch.object(run, 'execute'), \
                    patch.object(run, 'cleanup', side_effect=primary), \
                    patch.object(runtime.time, 'sleep') as sleep, \
                    patch.object(run, 'sample') as sample:
                with self.assertRaises(TimeoutError) as caught:
                    run.warmup()
                self.assertIs(caught.exception, primary)
                self.assertTrue(run.warming)
                sleep.assert_not_called()
                sample.assert_not_called()
                self.assertNotIn('warmup-settled.json', run.artifacts)
            deadline = run.deadline
            def cleanup():
                run.deadline += 120
                raise primary
            with patch.object(run, '_cleanup', side_effect=cleanup), \
                    self.assertRaises(TimeoutError):
                run.cleanup()
            self.assertEqual(run.deadline, deadline)

    def test_cpu_scrapes_preserve_gaps_duplicates_missing_and_reject_mutations(self):
        from modules.benchmarks.stress.cpu import cpu_observation
        previous = {}
        names = {'current': UID, 'pending': 'other'}
        node, pods = metric('worker'), {'items': [metric('current', pod=True)]}
        labels = pods['items'][0]['metadata']['labels']
        first = cpu_observation({'worker': node}, pods, names, previous, labels=labels)
        self.assertEqual(first['missing_pods'], ['pending'])
        duplicate = cpu_observation({'worker': node}, pods, names, previous, labels=labels)
        self.assertTrue(duplicate['records']['current']['duplicate'])
        late = metric('worker', timestamp='2026-11-23T12:00:30Z', window='5s')
        report = cpu_observation({'worker': late}, pods, names, previous, labels=labels)
        self.assertTrue(report['gaps'])
        for mutation in ('duplicate', 'changed', 'backwards', 'quantity', 'window'):
            altered = deepcopy(pods)
            if mutation == 'duplicate':
                altered['items'].append(deepcopy(altered['items'][0]))
            elif mutation == 'changed':
                altered['items'][0]['containers'][0]['usage']['cpu'] = '999n'
            elif mutation == 'backwards':
                altered['items'][0]['timestamp'] = '2026-11-23T11:59:00Z'
            elif mutation == 'quantity':
                altered['items'][0]['containers'][0]['usage']['cpu'] = '-2'
            else:
                altered['items'][0]['window'] = 'not-time'
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                cpu_observation({'worker': late}, altered, names, deepcopy(previous),
                                labels=labels)

    def test_duplicate_node_and_pod_scrapes_ignore_only_response_creation_timestamp(self):
        from modules.benchmarks.stress.cpu import cpu_observation
        # The preserved R07 node pair had this scrape and usage, with response
        # creationTimestamp advancing from 10:54:19Z to 10:54:21Z.
        node = {'metadata': {'name': 'cloud2matthijs',
                            'creationTimestamp': '2026-11-24T10:54:19Z',
                            'labels': {'beta.kubernetes.io/arch': 'amd64',
                                       'beta.kubernetes.io/os': 'linux',
                                       'kubernetes.io/arch': 'amd64',
                                       'kubernetes.io/hostname': 'cloud2matthijs',
                                       'kubernetes.io/os': 'linux'}},
                'timestamp': '2026-11-24T10:54:06Z', 'window': '20.031s',
                'usage': {'cpu': '215991912n', 'memory': '858764Ki'}}
        pod = deepcopy(node)
        pod['metadata'].update(name='current', namespace='default')
        pod['containers'] = [{'name': 'empty', 'usage': pod.pop('usage')}]
        names = {'current': UID}
        labels = pod['metadata']['labels']
        host = 'cloud2matthijs'
        for selected in (host, 'current'):
            with self.subTest(selected=selected):
                previous = {}
                inputs = deepcopy(({host: node}, {'items': [pod]}))
                before = cpu_observation(*inputs, names, previous, labels=labels)
                changed = deepcopy(inputs)
                row = changed[0][host] if selected == host else changed[1]['items'][0]
                row['metadata']['creationTimestamp'] = '2026-11-24T10:54:21Z'
                saved = deepcopy(changed)
                after = cpu_observation(*changed, names, previous, labels=labels)
                self.assertTrue(after['records'][selected]['duplicate'])
                self.assertEqual(changed, saved)
                self.assertEqual(inputs, ({host: node}, {'items': [pod]}))
                self.assertEqual(before['records'][selected]['raw']['metadata'][
                    'creationTimestamp'], '2026-11-24T10:54:19Z')
                self.assertEqual(after['records'][selected]['raw'], row)
                self.assertEqual(previous[selected]['raw'], row)
                for fault in ('cpu', 'memory', 'window', 'labels', 'uid', 'namespace',
                              'path', 'extra-metadata'):
                    altered = deepcopy(changed)
                    target = altered[0][host] if selected == host else altered[1]['items'][0]
                    usage = target['usage'] if selected == host else \
                        target['containers'][0]['usage']
                    if fault in ('cpu', 'memory'):
                        usage[fault] = '999n' if fault == 'cpu' else '999Ki'
                    elif fault == 'window':
                        target['window'] = '20.032s'
                    elif fault == 'labels':
                        target['metadata']['labels']['kubernetes.io/arch'] = 'arm64'
                    elif fault == 'path':
                        target['path'] = '/foreign/sample'
                    else:
                        target['metadata'][fault] = 'changed'
                    with self.subTest(selected=selected, fault=fault), \
                            self.assertRaises(ValueError):
                        cpu_observation(*altered, names, deepcopy(previous),
                                        labels=labels)

    def test_lost_or_invalid_create_reply_never_adopts_cleanup_uid(self):
        for reply in ('lost', 'invalid'):
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                primary = OSError('lost create reply')
                def kube(*args, selected=reply, failure=primary, **_kwargs):
                    if args[0] == 'create':
                        if selected == 'lost':
                            raise failure
                        return b'not JSON'
                    return b'{"items":[]}' if args[:2] == ('get', 'pods') else b''
                with patch.object(run, 'kube', side_effect=kube) as api, \
                        patch.object(run, 'ready'), patch.object(run, 'sample'):
                    with self.assertRaises((OSError, ValueError)) as caught:
                        run.execute()
                    if reply == 'lost':
                        self.assertIs(caught.exception, primary)
                    self.assertTrue(run.attempted)
                    self.assertIsNone(run.uid)
                    count = api.call_count
                    with self.assertRaisesRegex(ValueError, 'unconfirmed'):
                        run.cleanup()
                    self.assertEqual(api.call_count, count)

    def test_replacement_uid_and_injected_resources_never_become_owned(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            created = deepcopy(run.request)
            created['metadata']['uid'] = UID
            run.check_job(created)
            run.uid = UID
            replaced = deepcopy(created)
            replaced['metadata']['uid'] = 'b0000000-0000-0000-0000-000000000001'
            with self.assertRaisesRegex(ValueError, 'foreign Job'):
                run.check_job(replaced)
            for key, value in (('resources', {'limits': {'cpu': '1'}}), ('command', ['other'])):
                changed = deepcopy(created)
                changed['spec']['template']['spec']['containers'][0][key] = value
                with self.subTest(key=key), self.assertRaises(ValueError):
                    run.check_job(changed)

    def test_reused_native_observer_bounds_and_stress_exact_eight_membership(self):
        from modules.benchmarks.stress import runtime
        for count in (0, 7, 10):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.cri = {str(i): {'sandbox_id': f'{i:064x}'} for i in range(count)}
                run.processes = {str(i): {'host_pid': i+500} for i in range(count)}
                run.assigned = dict.fromkeys(run.cri, 'worker')
                with patch.object(run, 'command') as native, self.assertRaises(ValueError):
                    run._runtime_identity('worker', 'before')
                native.assert_not_called()
        reached = RuntimeError('native process enumeration reached')
        for count in (0, 8, 10, 11):
            request = {'action': 'runtime', 'sandboxes': [f'{i:064x}' for i in range(count)],
                       'binary': ''}
            with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                    patch.object(Path, 'read_text', return_value=UID), \
                    patch.object(Path, 'iterdir', side_effect=reached):
                with self.subTest(observer_count=count), self.assertRaises(
                        RuntimeError if count in (8, 10) else AssertionError):
                    # Execute only the fixed observer with inert filesystem boundaries.
                    # pylint: disable-next=exec-used
                    exec(compile(runtime.control.NATIVE, '<existing native>', 'exec'), {})

    def test_actual_eight_member_runc_group_keeps_exact_live_identity_before_after(self):
        for warming in (True, False):
            with self.subTest(warming=warming):
                self._runc_group(warming)

    def test_terminal_runc_allows_only_known_unchanged_survivors_after_completion(self):
        for survivors in (0, 1, 4, 8):
            with self.subTest(survivors=survivors):
                self._runc_group(False, survivors=survivors)

    def test_terminal_runc_requires_successful_completion_and_live_proof(self):
        for completed, prior in ((0, {}), (0, {'shims': {}}), (8, {})):
            with self.subTest(completed=completed, prior=prior), \
                    tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.completed, run.routes = completed, {'worker': prior}
                with patch.object(run, 'command') as command, self.assertRaises(ValueError):
                    run._runtime_identity('worker', 'after')
                command.assert_not_called()

    def test_native_terminal_observer_keeps_one_daemon_and_strict_live_membership(self):
        from modules.benchmarks.stress import runtime
        path_type = type(Path('/'))
        sids = [f'{i+100:064x}' for i in range(8)]
        for action in ('runtime', 'stress-runtime-terminal'):
            for survivors, daemons in ((0, 1), (3, 1), (8, 1), (0, 0), (8, 2)):
                allowed = daemons == 1 and (action == 'stress-runtime-terminal'
                                            or survivors == 8)
                with self.subTest(action=action, survivors=survivors, daemons=daemons), \
                        tempfile.TemporaryDirectory() as tmp:
                    proc = Path(tmp)
                    boot = proc / 'sys/kernel/random/boot_id'
                    boot.parent.mkdir(parents=True)
                    boot.write_text(UID)
                    records = [(100+i, 'containerd', ['containerd']) for i in range(daemons)]
                    records += [(200+i, 'containerd-shim',
                                 ['shim', '-id', sid, '-namespace', 'k8s.io'])
                                for i, sid in enumerate(sids[:survivors])]
                    for pid, comm, argv in records:
                        base = proc / str(pid)
                        base.mkdir()
                        (base / 'comm').write_text(comm)
                        (base / 'stat').write_text(f'{pid} ({comm}) S '+'0 '*18+'10')
                        (base / 'cmdline').write_bytes(b'\0'.join(x.encode() for x in argv))
                        (base / 'environ').write_bytes(b'PATH=/usr/bin:/bin\0')
                        (base / 'exe').symlink_to(sys.executable)
                    def path(value, proc=proc):
                        return (proc / str(value)[len('/proc/'):]) \
                            if str(value).startswith('/proc/') else proc \
                            if str(value) == '/proc' else path_type(value)
                    request = {'action': action, 'sandboxes': sids, 'binary': ''}
                    output = io.StringIO()
                    version = SimpleNamespace(returncode=0, stdout=b'runc version 1\n', stderr=b'')
                    with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                            patch.object(sys, 'stdout', output), \
                            patch('pathlib.Path', side_effect=path), \
                            patch('shutil.which', return_value=sys.executable), \
                            patch('subprocess.run', return_value=version):
                        if allowed:
                            # pylint: disable-next=exec-used
                            exec(compile(runtime.control.NATIVE, '<native observer>', 'exec'), {})
                            self.assertEqual(len(json.loads(output.getvalue())['shims']), survivors)
                        else:
                            with self.assertRaises(AssertionError):
                                # pylint: disable-next=exec-used
                                exec(compile(runtime.control.NATIVE,
                                             '<native observer>', 'exec'), {})

    def _runc_group(self, warming, survivors=None):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            run.warming = warming
            run.nodes = {2: {'boot_id': UID}}
            sids = [f'{i+100:064x}' for i in range(run.count)]
            run.cri = {str(i): {'sandbox_id': sid} for i, sid in enumerate(sids)}
            run.processes = {str(i): {'host_pid': i+500, 'start_ticks': 10}
                             for i in range(run.count)}
            run.assigned = dict.fromkeys(run.cri, 'worker')
            loaded = {'config': {'containerd': {'defaultRuntimeName': 'runc',
                'snapshotter': 'overlayfs', 'runtimes': {'runc': {
                    'runtimeType': 'io.containerd.runc.v2'}}}}}
            native = {'boot_id': UID, 'runc': {'path': '/usr/bin/runc', 'sha256': 'a'*64,
                'version': 'runc version 1.1.12\n'}, 'containerd': {'pid': 100,
                    'start_ticks': 10, 'executable': '/usr/bin/containerd', 'sha256': 'b'*64},
                'shims': {sid: {'pid': i+200, 'start_ticks': 20,
                    'executable': '/usr/bin/containerd-shim-runc-v2', 'sha256': 'c'*64,
                    'argv': ['containerd-shim-runc-v2', '-id', sid, '-namespace', 'k8s.io']}
                    for i, sid in enumerate(sids)}}
            requests = []
            def command(_guest, argv, *, payload=None):
                if argv[-1] == 'info':
                    return json.dumps(loaded).encode()
                requests.append(json.loads(payload))
                return json.dumps(native).encode()
            with patch.object(run, 'command', side_effect=command):
                run._runtime_identity('worker', 'before')
                before = deepcopy(run.routes)
                if survivors is not None:
                    native['shims'] = dict(list(native['shims'].items())[:survivors])
                    if survivors != run.count:
                        with self.assertRaises(ValueError):
                            run._runtime_identity('worker', 'before')
                run.completed = run.count
                run._runtime_identity('worker', 'after')
                self.assertEqual(run.routes, before)
                self.assertEqual(requests[0]['sandboxes'], sorted(sids))
                self.assertEqual(requests[-1]['action'], 'stress-runtime-terminal')
                for fault in ('foreign', 'daemon', 'runc', 'boot', 'replaced'):
                    changed = deepcopy(native)
                    if fault == 'foreign':
                        native['shims']['f'*64] = deepcopy(before['worker']['shims'][sids[0]])
                    elif fault == 'daemon':
                        native['containerd']['pid'] = 999
                    elif fault == 'runc':
                        native['runc']['sha256'] = 'd'*64
                    elif fault == 'boot':
                        native['boot_id'] = 'changed'
                    else:
                        native['shims'][sids[0]] = deepcopy(before['worker']['shims'][sids[0]])
                        native['shims'][sids[0]]['pid'] = 999
                    with self.subTest(fault=fault), self.assertRaises(ValueError):
                        run._runtime_identity('worker', 'after')
                    native.clear()
                    native.update(changed)
                self.assertEqual(run.routes, before)
            # Even a rejected terminal observation must not leave the replacement unchecked.
            gone = {'boot_id': UID, 'absent': False, 'alive': [999]}
            with patch.object(run, 'command', return_value=json.dumps(gone)) as probe:
                self.assertFalse(run._processes_absent('worker'))
            rows = json.loads(probe.call_args.kwargs['payload'])['processes']
            self.assertIn({'pid': 200, 'start_ticks': 20}, rows)
            self.assertIn({'pid': 999, 'start_ticks': 20}, rows)
            self.assertEqual(len(rows), 2*run.count+1)

    def test_real_initial_cri_binding_rejects_image_boot_attempt_and_resource_faults(self):
        measured = '93844e67d4521eede8cc28ebf763c8834ffcd7a01001411240ee613a4a4e617b'
        warmup = 'bcbd98ac05fa47a5835cba2bbd3d5d9a4064c4395fe7d4e2afbf886b710fee5d'
        for fault in (None, 'warmup', 'image', 'boot', 'attempt', 'runtime', 'path', 'digest',
                      'namespace', 'measured_timeout', 'warmup_timeout', 'no_creation',
                      'duplicate_creation', 'quota', 'snapshot'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.nodes = {2: {'boot_id': UID}}
                run.warming = fault in ('warmup', 'warmup_timeout')
                pod = pod_reply(run, 0)
                uid = pod['metadata']['uid']
                run.assigned[uid] = 'worker'
                record, sandbox = binding_records(run, pod)
                cid, sid = record['status']['id'], sandbox['status']['id']
                if fault == 'no_creation':
                    del record['status']['createdAt']
                native = {'boot_id': UID, 'host_pid': 500, 'namespace_pid': 1, 'start_ticks': 55,
                    'executable': '/usr/bin/stress-ng',
                    'executable_sha256':
                        '08059ca8b0a9530e7ffe2e69ae9b46409b5e7490416050b54f970a6393c37cfd',
                    'cmdline_sha256': warmup if run.warming else measured,
                    'cgroup': '0::/kubepods/'+cid}
                if fault == 'quota':
                    record['status']['resources']['linux']['cpuQuota'] = '1000'
                elif fault == 'snapshot':
                    sandbox['info']['snapshotter'] = 'devmapper'
                elif fault == 'image':
                    record['status']['imageRef'] = 'foreign'
                elif fault == 'boot':
                    native['boot_id'] = 'foreign'
                elif fault == 'attempt':
                    record['status']['metadata']['attempt'] = 1
                elif fault == 'namespace':
                    native['namespace_pid'] = 2
                elif fault == 'path':
                    native['executable'] = '/bin/busybox'
                elif fault == 'digest':
                    native['executable_sha256'] = 'a'*64
                elif fault in ('measured_timeout', 'warmup_timeout'):
                    native['cmdline_sha256'] = measured if run.warming else warmup
                def command(_guest, argv, records=(record, sandbox, run, fault, native), **_kwargs):
                    current, pause, binding, selected, process = records
                    if argv[2:4] == ('crictl', 'inspect'):
                        result = current
                    elif argv[2:4] == ('crictl', 'inspectp'):
                        result = pause
                    elif 'containers' in argv:
                        source = current if argv[-1] == current['status']['id'] else pause
                        image = 'pause-image' if source is pause else binding.reference
                        result = {'ID': argv[-1], 'Image': image,
                            'Spec': source['info']['runtimeSpec'], 'Snapshotter': 'overlayfs',
                            'SnapshotKey': argv[-1], 'Runtime': {'Name': 'foreign' if selected ==
                                'runtime' else 'io.containerd.runc.v2'}}
                    else:
                        result = process
                    wire = json.dumps(result).encode()
                    if selected == 'duplicate_creation' and result is current:
                        wire = wire.replace(b'"createdAt":', b'"createdAt":"other","createdAt":')
                    return wire
                with patch.object(run, 'command', side_effect=command):
                    if fault in (None, 'warmup', 'no_creation'):
                        run.bind(pod)
                        self.assertEqual(run.cri[uid]['container_id'], cid)
                        self.assertEqual(run.cri[uid]['sandbox_id'], sid)
                        self.assertEqual(run.cri[uid]['created_at'],
                                         record['status'].get('createdAt'))
                        self.assertEqual(run.processes[uid]['host_pid'], 500)
                    else:
                        with self.assertRaises(ValueError):
                            run.bind(pod)
                if fault in ('namespace', 'path', 'digest', 'measured_timeout', 'warmup_timeout',
                             'quota', 'snapshot'):
                    self._check_failed_binding_cleanup(run, uid)

    def _check_failed_binding_cleanup(self, run, uid):
        from modules.benchmarks.stress import runtime
        run.attempted, run.uid = True, UID
        run.pod_uids = {'stress-pod-0': uid}
        phase = 'warmup-' if run.warming else ''
        empty = [{'items': []}, {'containers': []}]
        live = {'boot_id': UID, 'absent': False, 'alive': [500]}
        gone = {'boot_id': UID, 'absent': True, 'alive': []}
        replies = empty+[live]+empty+[gone]
        with patch.object(run, 'get_job', return_value=None), \
                patch.object(run, 'pods', return_value=[]), \
                patch.object(run, 'command', side_effect=map(json.dumps, replies)) as cmd, \
                patch.object(runtime.time, 'sleep') as sleep:
            run.cleanup()
        sleep.assert_called_once_with(.5)
        for call in cmd.call_args_list[2::3]:
            self.assertEqual(json.loads(call.kwargs['payload']),
                             {'action': 'gone', 'processes': [{'pid': 500, 'start_ticks': 55}]})
        self.assertEqual(cmd.call_count, 6)
        self.assertIn(phase+'cleanup.json', run.artifacts)

    def test_actual_capture_retains_streams_and_nonzero_status_before_validation(self):
        for code in (0, 7):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                child = ('import sys; print("native output"); '
                         +(f'print("native error",file=sys.stderr); sys.exit({code})'
                           if code else ''))
                def transport(_argv, payload, timeout, child=child):
                    return capture([sys.executable, '-I', '-B', '-c', child], payload, timeout)
                with patch('modules.benchmarks.stress.runtime.execution.capture',
                           side_effect=transport):
                    if code:
                        with self.assertRaisesRegex(ValueError, 'native command failed'):
                            run.command(run.workers[0], ('fixed',))
                    else:
                        output = run.command(run.workers[0], ('fixed',))
                        self.assertEqual(output, b'native output\n')
                directory = run.directory/'benchmark'
                self.assertEqual((directory/'command-0001.stdout').read_bytes(), b'native output\n')
                self.assertEqual((directory/'command-0001.stderr').read_bytes(),
                                 b'native error\n' if code else b'')
                self.assertEqual(json.loads((directory/'commands.jsonl').read_text())['returncode'],
                                 code)

    def test_capture_failure_keeps_same_primary_if_receipt_writes_also_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            primary = CaptureFailure(TimeoutError('bounded timeout'), b'partial', b'error')
            with patch('modules.benchmarks.stress.runtime.execution.capture',
                       side_effect=primary), patch.object(run, 'save', side_effect=OSError('disk')):
                with self.assertRaises(CaptureFailure) as caught:
                    run.command(run.workers[0], ('fixed',))
            self.assertIs(caught.exception, primary)
            self.assertIn('disk', ' '.join(getattr(primary, '__notes__')))

    def test_normal_consumer_preserves_lost_create_and_cleanup_uncertainty(self):
        from modules.benchmarks.stress import runtime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = prepared(root)
            run = run_fixture(root)
            (run.directory/'benchmark').rmdir()
            primary = OSError('lost create reply')
            calls = []
            def kube(*args, **_kwargs):
                calls.append(args)
                if args[0] == 'create':
                    raise primary
                return b'{"items":[]}' if args[:2] == ('get', 'pods') else b''
            def command(_guest, argv, **_kwargs):
                if argv[3] == 'pull':
                    return b''
                return json.dumps(inspected_image(run.reference)).encode()
            declaration = locked.plan.phases[-1].images[0]
            image = SimpleNamespace(immutable_ref=run.reference, identity=SimpleNamespace(
                manifest_digest=PIN['source_ref'].partition('@')[2],
                config_digest=PIN['config_digest']))
            with patch.object(runtime.shared, '_bound_images', return_value=(
                    {1: run.controller, 2: run.workers[0]}, {'worker': (declaration, image)})), \
                    patch.object(runtime, '_Run', return_value=run), \
                    patch.object(run, 'kube', side_effect=kube), \
                    patch.object(run, 'command', side_effect=command), \
                    patch.object(run, 'ready'), patch.object(run, 'sample'), \
                    self.assertRaises(BenchmarkFailure) as caught:
                runtime.run_benchmark(locked.experiment, locked.plan, None, None, (), None,
                                      run.directory)
            self.assertIs(caught.exception.__cause__, primary)
            self.assertEqual(str(caught.exception.__cause__), 'lost create reply')
            self.assertEqual(caught.exception.evidence.detail, 'OSError')
            self.assertEqual(caught.exception.evidence.cleanup, 'failed')
            self.assertIn('unconfirmed', caught.exception.evidence.cleanup_detail)
            self.assertEqual(calls[-1][0], 'create')
            self.assertIn('cpu-samples.json', run.artifacts)


class StressCompletionTests(unittest.TestCase):
    """Only consistent Job, Pod and metrics observations can complete a phase."""

    def test_failed_or_contradictory_job_cannot_finish_and_can_still_be_deleted(self):
        from modules.benchmarks.stress import runtime
        complete = {'type': 'Complete', 'status': 'True'}
        failed = {'type': 'Failed', 'status': 'True'}
        for change in (
                {'conditions': [failed]}, {'conditions': [complete, failed]},
                {'conditions': [complete, complete]}, {'active': 1}, {'failed': 1},
                {'succeeded': True}, {'succeeded': 1.0}, {'succeeded': 0}, {'ready': 1},
                {'uncountedTerminatedPods': {'failed': [UID]}}, {}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.warming = True
                job = run.request
                job['metadata']['uid'] = UID
                created = json.dumps(job).encode()
                job['status'] = {'succeeded': 1, 'conditions': [complete], **change}
                rejected = json.dumps(job).encode()
                running = pod_reply(run, 0)
                # A clean Job also fails if its Pod is still Running.
                final = pod_reply(run, 0, 'Succeeded') if change else running

                def bind(pod, target=run):
                    target.cri[pod['metadata']['uid']] = {
                        'container_id': f'{10:064x}', 'sandbox_id': 'a'*64}
                    target.routes = {'shims': {}}

                empty = b'{"items":[]}'
                replies = [b'', empty, created, created, json.dumps({'items': [running]}),
                           rejected, json.dumps({'items': [final]})]
                with (patch.object(run, 'ready'), patch.object(run, 'bind', side_effect=bind),
                      patch.object(run, 'kube', side_effect=replies),
                      patch.object(run, '_runtime_identity'),
                      patch.object(run, '_collect_log') as logs,
                      patch.object(runtime.time, 'sleep')):
                    with self.assertRaisesRegex(ValueError, 'Job'):
                        run.execute()
                self.assertEqual(run.completed, 0)
                logs.assert_not_called()
                with (patch.object(run, 'kube', side_effect=[rejected, b'{}', b'', empty]) as kube,
                      patch.object(run, 'command', side_effect=[empty, b'{"containers":[]}'])):
                    run.cleanup()
                deletion = kube.call_args_list[1]
                self.assertEqual(deletion.args[0], 'delete')
                self.assertEqual(json.loads(deletion.kwargs['payload'])['preconditions'],
                                 {'uid': UID})

    def test_incomplete_job_allows_unaccounted_success_only_while_totals_fit(self):
        from modules.benchmarks.stress.runtime import job_complete
        successes = [f'a0000000-0000-0000-0000-{i+1:012d}' for i in range(7)]
        pending = {'succeeded': 1, 'uncountedTerminatedPods': {'succeeded': successes}}
        job = {'metadata': {}, 'status': pending}
        self.assertFalse(job_complete(job, 8))
        for status in (
                {'active': 1, 'ready': 2}, {'active': 8, 'succeeded': 1},
                {**pending, 'active': 1}, {'uncountedTerminatedPods': {'failed': [UID]}},
                {**pending, 'succeeded': 8,
                 'conditions': [{'type': 'Complete', 'status': 'True'}]}):
            with self.subTest(status=status), self.assertRaises(ValueError):
                job_complete({**job, 'status': status}, 8)
        with self.assertRaises(ValueError):
            job_complete({**job, 'metadata': {'deletionTimestamp': 'now'}}, 8)

    def test_every_pod_read_checks_termination_and_preserves_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            run.uid = UID
            succeeded = pod_reply(run, 0, 'Succeeded')
            uid = succeeded['metadata']['uid']
            ended = deepcopy(succeeded)
            ended['status']['phase'] = 'Running'

            def read(pod, **kwargs):
                with patch.object(run, 'kube', return_value=json.dumps({'items': [pod]})):
                    return run.pods(**kwargs)

            with self.assertRaises(ValueError):
                read(ended)
            run.cri[uid] = {'container_id': f'{10:064x}'}
            for phase in ('Running', 'Succeeded'):
                for change in ({'exitCode': 1}, {'exitCode': False}, {'containerID': 'other'}):
                    bad = deepcopy(succeeded)
                    bad['status']['phase'] = phase
                    state = bad['status']['containerStatuses'][0]['state']
                    state['terminated'].update(change)
                    with self.subTest(phase=phase, change=change), self.assertRaises(ValueError):
                        read(bad)
            for statuses in ([], pod_reply(run, 0)['status']['containerStatuses']):
                bad = deepcopy(succeeded)
                bad['status']['containerStatuses'] = statuses
                with self.assertRaises(ValueError):
                    read(bad)
            self.assertEqual(read(ended), [ended])
            running = pod_reply(run, 0)
            pending = deepcopy(running)
            pending['status'] = {'phase': 'Pending'}
            for reverted in (running, pending):
                with self.subTest(phase=reverted['status']['phase']), self.assertRaises(ValueError):
                    read(reverted)
            self.assertEqual(read(succeeded), [succeeded])
            with self.assertRaises(ValueError):
                read(ended)
            self.assertEqual(read(running, deleting=True), [running])

    def test_previous_pods_cannot_disappear_or_terminate_before_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            run.uid = UID
            pod = pod_reply(run, 0)
            terminating = deepcopy(pod)
            terminating['metadata']['deletionTimestamp'] = '2026-11-23T12:00:00Z'
            with patch.object(run, 'kube', side_effect=[
                    json.dumps({'items': rows}) for rows in ([pod], [], [terminating], [])]):
                self.assertEqual(run.pods(), [pod])
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, 'Pod'):
                        run.pods()
                self.assertEqual(run.pods(deleting=True), [])
            self.assertEqual(run.pod_uids, {pod['metadata']['name']: pod['metadata']['uid']})

    def test_first_cpu_scrape_requires_current_job_and_run_identity(self):
        for field in ('continuum.io/run', 'continuum.io/procedure', 'controller-uid',
                      'batch.kubernetes.io/controller-uid', 'job-name',
                      'batch.kubernetes.io/job-name', 'uid', 'missing'):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.uid = UID
                pod = pod_reply(run, 0)
                row = metric(pod['metadata']['name'], pod=True)
                if field == 'uid':
                    row['metadata']['uid'] = UID
                elif field == 'missing':
                    del row['metadata']['labels']
                else:
                    row['metadata']['labels'][field] = 'foreign'
                native = [json.dumps({'items': [item]}) for item in (metric('worker'), row)]
                now = {'owner_before_ns': 10**20}
                with (patch.object(run, 'pods', return_value=[pod]),
                      patch.object(run, 'kube', side_effect=native),
                      patch.object(run, '_worker_cpu', return_value=now) as worker,
                      self.assertRaisesRegex(ValueError, 'CPU Pod')):
                    run.sample('running')
                worker.assert_not_called()
                self.assertFalse(run.samples)
                self.assertFalse(run.cpu_seen)


class StressCleanupTests(unittest.TestCase):
    """Reconcile the API, CRI and observed processes before claiming cleanup."""

    def test_cleanup_waits_for_late_sandboxes_and_exited_containers_in_both_phases(self):
        from modules.benchmarks.stress import runtime
        for warming in (True, False):
            with self.subTest(warmup=warming), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.warming, run.attempted, run.uid = warming, True, UID
                pod = {'name': run.name+'-12345', 'namespace': 'default'}
                late = [{'id': 'a'*64, 'metadata': pod},
                        {'id': 'b'*64, 'labels': run.labels}]
                other = {'id': 'c'*64, 'metadata': dict(pod, namespace='other')}
                unrelated = {'id': 'd'*64, 'podSandboxId': other['id']}
                exited = {'state': 'CONTAINER_EXITED', 'id': 'e'*64, 'podSandboxId': 'a'*64}
                replies = [{'items': late}, {'items': [other]}, {'containers': [exited]},
                           {'items': [other]}, {'containers': [unrelated]}]
                with patch.object(run, 'get_job', return_value=None), \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'command', side_effect=map(json.dumps, replies)) as cmd, \
                        patch.object(runtime.time, 'sleep') as sleep:
                    run.cleanup()
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual([call.args[1][3:-2] for call in cmd.call_args_list],
                                 [('pods',), ('pods',), ('ps', '-a'), ('pods',), ('ps', '-a')])
                path = 'warmup-cleanup.json' if warming else 'cleanup.json'
                receipt = json.loads((run.directory/run.artifacts[path]).read_bytes())
                self.assertEqual(receipt['sandboxes'], ['a'*64, 'b'*64])

    def test_cleanup_remembers_every_late_container_and_sandbox_across_polls(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            worker, = run.workers

            def absent(*rows):
                replies = [b'{"items":[]}', json.dumps({'containers': rows})]
                with patch.object(run, 'command', side_effect=replies):
                    return run._cri_absent(worker)

            first = {'id': 'a'*64, 'podSandboxId': '1'*64, 'labels': run.labels}
            second = {'id': 'b'*64, 'podSandboxId': '2'*64, 'labels': run.labels}
            sibling = {'id': 'c'*64, 'podSandboxId': first['podSandboxId']}
            other = {'id': 'd'*64, 'podSandboxId': '3'*64}
            self.assertFalse(absent(sibling, first, other, second))
            self.assertEqual(run.sandboxes, {'1'*64, '2'*64})
            self.assertFalse(absent({'id': 'e'*64, 'podSandboxId': '1'*64}))
            self.assertFalse(absent({'id': 'b'*64, 'podSandboxId': '4'*64}))
            self.assertFalse(absent({'id': 'c'*64, 'podSandboxId': '5'*64}))
            self.assertEqual(run.sandboxes, {'1'*64, '2'*64, '4'*64, '5'*64})
            self.assertTrue(absent(other))

    def test_cleanup_rejects_malformed_pod_list_and_detects_late_labeled_containers(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            with patch.object(run, 'kube', return_value=b'{"items":{}}'), \
                    self.assertRaises(ValueError):
                run.pods(deleting=True)
            labels = {'io.kubernetes.pod.namespace': 'default',
                      'io.kubernetes.pod.name': run.name+'-12345'}
            late = {'id': 'e'*64, 'state': 'CONTAINER_EXITED', 'labels': labels,
                    'podSandboxId': 'd'*64}
            with patch.object(run, 'command', side_effect=[
                    b'{"items":[]}', json.dumps({'containers': [late]})]):
                self.assertFalse(run._cri_absent(run.workers[0]))

    def test_cleanup_refuses_invalid_inventories_and_contradictory_process_absence(self):
        valid = {'boot_id': UID, 'absent': True, 'alive': []}
        for change in ({'pods': {'items': {}}}, {'ps': {'containers': ''}},
                       {'gone': dict(valid, alive=[51])}, {'gone': dict(valid, absent=1)},
                       {'gone': dict(valid, boot_id='other')}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.nodes = {2: {'boot_id': UID}}
                run.attempted, run.uid = True, UID
                run.assigned[UID] = 'worker'
                run.processes = {UID: {'host_pid': 51, 'start_ticks': 34}}
                replies = {'pods': {'items': []}, 'ps': {'containers': []}, 'gone': valid, **change}

                def command(_guest, argv, data=replies, **_kwargs):
                    return json.dumps(data[argv[3] if argv[2] == 'crictl' else 'gone'])

                with patch.object(run, 'get_job', return_value=None), \
                        patch.object(run, 'pods', return_value=[]), \
                        patch.object(run, 'command', side_effect=command), \
                        self.assertRaises(ValueError):
                    run.cleanup()
                self.assertNotIn('cleanup.json', run.artifacts)


if __name__ == '__main__':
    unittest.main()
