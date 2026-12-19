"""Admission and effective resource proofs for the cached Kubernetes startup workload."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.benchmarks import kube_best_effort, kube_headroom, kube_sleep
from modules.benchmarks.empty.descriptor import IMAGE_PIN
from modules.benchmarks.kube_startup import workload
from tests.unit.test_kata_capacity import admitted_job
from tests.unit.test_mem_usage_bindings import Worker, measured_pods
from tests.unit.test_stress_runtime import TOKEN, UID


class StartupJobTests(unittest.TestCase):
    """Distinguish empty memory/capacity requests from explicit startup requests."""

    def test_best_effort_still_requires_an_empty_resource_object(self):
        request = kube_sleep.job('mem', {'continuum.io/run': TOKEN}, ('worker',), 'ref',
                                 runtime='runc', pods=100, seconds=6000, deadline=900)
        record = admitted_job(request, UID)
        container, = record['spec']['template']['spec']['containers']
        kube_sleep.check_job(record, request)
        container['resources'] = {}
        kube_sleep.check_job(record, request)
        for value in (None, [], False, {'requests': {'cpu': '50m'}}, {'limits': {}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                container['resources'] = value
                kube_sleep.check_job(record, request)

    def test_parallel_sleep_uses_only_the_selected_workers_and_phase(self):
        for count in (1, 2, 4):
            workers = ('cloud3', 'cloud2', 'cloud5', 'cloud4')[:count]
            for phase, pods in (('warmup', count), ('measured', 25*count)):
                labels = {'continuum.io/run': TOKEN, 'continuum.io/phase': phase}
                request = kube_sleep.job('startup', labels, workers, 'ref', runtime='kata-fc',
                                         pods=pods, seconds=60, deadline=900)
                record = admitted_job(request, UID)
                kube_sleep.check_job(record, request)
                policy = request['spec']
                self.assertEqual((policy['parallelism'], policy['completions']), (pods, pods))
                spec = policy['template']['spec']
                node = spec['affinity']['nodeAffinity']
                rule = node['requiredDuringSchedulingIgnoredDuringExecution']
                self.assertEqual(rule['nodeSelectorTerms'], [{'matchFields': [
                    {'key': 'metadata.name', 'operator': 'In', 'values': [w]}]} for w in workers])
                if count == 1:
                    self.assertNotIn('topologySpreadConstraints', spec)
                else:
                    self.assertEqual(spec['topologySpreadConstraints'], [{
                        'maxSkew': 1, 'topologyKey': 'kubernetes.io/hostname',
                        'whenUnsatisfiable': 'DoNotSchedule',
                        'labelSelector': {'matchLabels': labels}}])

    def test_job_and_pod_reject_placement_changes(self):
        labels = {'continuum.io/run': TOKEN, 'continuum.io/phase': 'measured'}
        for workers in (('cloud2',), ('cloud2', 'cloud3')):
            request = kube_sleep.job('startup', labels, workers, 'ref', runtime='runc',
                                     pods=100, seconds=120, deadline=900)
            expected = request['spec']['template']['spec']
            record = admitted_job(request, UID)
            spec = record['spec']['template']['spec']
            spread = 'topologySpreadConstraints'
            changes = [{'nodeSelector': {'other': 'true'}}, {'affinity': {}}]
            if len(workers) == 1:
                changes.append({spread: [{'maxSkew': 1}]})
            else:
                rule, = expected[spread]
                changes.extend({spread: [{**rule, 'maxSkew': n}]} for n in (True, 1.0, 2))
                changes.append({spread: [{**rule, 'labelSelector': {'matchLabels': {
                    **labels, 'continuum.io/phase': 'warmup'}}}]})
                del spec[spread]
                with self.assertRaises(ValueError):
                    kube_sleep.check_job(record, request)
                with self.assertRaises(ValueError):
                    kube_sleep.check_pod_spec(spec, expected)
                spec[spread] = [rule]
            for change in changes:
                with self.subTest(change=change), patch.dict(spec, change):
                    with self.assertRaises(ValueError):
                        kube_sleep.check_job(record, request)
                    with self.assertRaises(ValueError):
                        kube_sleep.check_pod_spec(spec, expected)

    def test_parallel_sleep_needs_distinct_workers_and_even_pod_counts(self):
        for workers, count in (('cloud2', 6), ((), 1), (('a', 'a'), 2), (('a', ''), 2),
                               (('a', 'b'), 3), (('a',), True), (('a',), 0)):
            with self.subTest(workers=workers, count=count), self.assertRaises(ValueError):
                kube_sleep.job('startup', {'run': TOKEN}, workers, 'ref',
                               runtime='runc', pods=count, seconds=120, deadline=900)

    def test_cache_and_measured_are_distinct_burstable_jobs(self):
        run = SimpleNamespace(directory=SimpleNamespace(name=TOKEN), size=kube_headroom.FULL,
                              reference='pinned', workers=('cloud2',), runtime='runc',
                              snapshotter='overlayfs')
        names = set()
        for warmup, n, cpu, seconds in [(True, 1, '4', '30'), (False, 100, '50m', '180')]:
            request = workload.request(run, warmup=warmup)
            phase = 'warmup' if warmup else 'measured'
            names.add(request['metadata']['name'])
            self.assertEqual(request['metadata']['labels'],
                             {'continuum.io/run': TOKEN, 'continuum.io/phase': phase})
            policy = request['spec']
            self.assertEqual((policy['completions'], policy['parallelism']), (n, n))
            self.assertEqual(policy['backoffLimit'], 0)
            spec = policy['template']['spec']
            self.assertNotIn('runtimeClassName', spec)
            self.assertNotIn('nodeName', spec)
            self.assertEqual(spec['restartPolicy'], 'Never')
            node = spec['affinity']['nodeAffinity']
            affinity = node['requiredDuringSchedulingIgnoredDuringExecution']
            self.assertEqual(affinity['nodeSelectorTerms'][0]['matchFields'][0]['values'],
                             ['cloud2'])
            self.assertEqual(spec['containers'], [{
                'name': 'empty', 'image': 'pinned', 'imagePullPolicy': 'Never',
                'env': [{'name': 'SLEEP_TIME', 'value': seconds}],
                'resources': {'requests': {'cpu': cpu, 'memory': '500Mi'}}}])
            reply = admitted_job(request, UID)
            kube_sleep.check_job(reply, request)
            admitted = reply['spec']['template']['spec']
            app, = admitted['containers']
            for change in ({'resources': {}}, {'resources': {'requests': {
                    'cpu': cpu, 'memory': '500M'}}}, {'resources': {
                        **app['resources'], 'limits': {'cpu': cpu}}},
                    {'imagePullPolicy': 'IfNotPresent'}, {'args': ['sleep', seconds]}):
                with self.subTest(warmup=warmup, change=change), patch.dict(app, change):
                    with self.assertRaises(ValueError):
                        kube_sleep.check_job(reply, request)
                    with self.assertRaises(ValueError):
                        kube_sleep.check_pod_spec(admitted, spec)
        self.assertEqual(len(names), 2)
        for runtime, filesystem in (('kata-qemu', 'other'), ('kata-fc', 'overlayfs'),
                                    ('runc', 'devmapper'), ('unknown', 'overlayfs')):
            run.runtime, run.snapshotter = runtime, filesystem
            with self.assertRaises(ValueError):
                workload.request(run, warmup=False)

    def test_kata_uses_the_archived_cache_duration_with_the_same_requests(self):
        for runtime, filesystem in (('kata-qemu', 'overlayfs'), ('kata-qemu', 'devmapper'),
                                    ('kata-fc', 'devmapper')):
            run = SimpleNamespace(directory=SimpleNamespace(name=TOKEN), size=kube_headroom.FULL,
                                  reference='pinned', workers=('cloud2',), runtime=runtime,
                                  snapshotter=filesystem)
            for warmup, n, cpu, seconds in [(True, 1, '4', '10'), (False, 100, '50m', '180')]:
                policy = workload.request(run, warmup=warmup)['spec']
                self.assertEqual((policy['completions'], policy['parallelism']), (n, n))
                spec = policy['template']['spec']
                self.assertEqual(spec['runtimeClassName'], runtime)
                app, = spec['containers']
                self.assertEqual(app['env'], [{'name': 'SLEEP_TIME', 'value': seconds}])
                self.assertEqual(app['resources'], {'requests': {'cpu': cpu, 'memory': '500Mi'}})
                self.assertEqual(app['imagePullPolicy'], 'Never')


KATA_COMMAND = ['sh', '-c', "echo 'Start the application'; sleep ${SLEEP_TIME}; "
                            "echo 'End the application'; echo '(alpine:3.18.4)'"]
CAPACITY = 65843492*1024
DIGEST = IMAGE_PIN['config_digest']


def burstable(record, sandbox, *, warmup, kata=False, pods=100):
    """Apply the cache or measured settings from each of the three worker sizes."""
    shares = {25: 2048, 50: 3072, 100: 4096}[pods] if warmup else 51
    seconds = (('10' if kata else '30') if warmup else {25: '60', 50: '120', 100: '180'}[pods])
    oom = {25: 969, 50: 985, 100: 993}[pods]
    for native in (record, sandbox):
        info = native['info']
        info['config']['linux']['resources']['cpu_shares'] = shares
        linux = info['runtimeSpec']['linux']
        linux['cgroupsPath'] = linux['cgroupsPath'].replace('besteffort', 'burstable')
    app = record['info']
    if kata:
        app['runtimeSpec']['process']['args'] = KATA_COMMAND.copy()
    app['config']['envs'] = [{'key': 'SLEEP_TIME', 'value': seconds}]
    app['config']['linux']['resources']['oom_score_adj'] = oom
    app['runtimeSpec']['process'].update(oomScoreAdj=oom, env=['SLEEP_TIME='+seconds])
    app['runtimeSpec']['linux']['resources']['cpu']['shares'] = shares
    record['status']['resources']['linux'].update(cpuShares=str(shares), oomScoreAdj=str(oom))
    pause = sandbox['info']['runtimeSpec']
    pause['process']['oomScoreAdj'] = -998
    pause['annotations']['io.kubernetes.cri.sandbox-cpu-shares'] = str(shares)


class StartupBindingTests(unittest.TestCase):
    """Require the intended requests, even if both native views agree on a different policy."""

    def setUp(self):
        run = SimpleNamespace(reference='pinned', config_digest=DIGEST, boot=UID)
        worker = Worker(run, measured_pods()[:1])
        fields = next(iter(worker.rows.values()))
        self.app, self.sandbox = fields[:2]
        self.containers = {v['ID']: v for v in fields[2:4]}

    def check(self, warmup=False, capacity=CAPACITY):
        workload.check_binding(self.app, self.sandbox, self.containers, DIGEST,
                               runtime='runc', snapshotter='overlayfs', warmup=warmup,
                               size=kube_headroom.FULL, memory_bytes=capacity)

    def test_phase_and_qos_are_not_inferred_from_matching_specs(self):
        with self.assertRaises(ValueError):
            self.check()
        for warmup in (False, True):
            burstable(self.app, self.sandbox, warmup=warmup)
            self.check(warmup)
            with self.assertRaises(ValueError):
                self.check(not warmup)
            for capacity in (0, True, 32862520*1024):
                with self.subTest(capacity=capacity), self.assertRaises(ValueError):
                    self.check(warmup, capacity)
            with self.assertRaises(ValueError):
                kube_best_effort.check_binding(self.app, self.sandbox, self.containers,
                                               DIGEST, runtime='runc', snapshotter='overlayfs')

    def test_later_attempt_cannot_pass_even_if_status_matches_cri(self):
        burstable(self.app, self.sandbox, warmup=False)
        for row in (self.app, self.sandbox):
            for value in (1, False, 0.0):
                with (patch.dict(row['info']['config']['metadata'], attempt=value),
                      patch.dict(row['status']['metadata'], attempt=value),
                      self.assertRaises(ValueError)):
                    self.check()

    def test_changed_limits_shares_oom_or_command_are_rejected(self):
        burstable(self.app, self.sandbox, warmup=False)
        self.check()
        info = self.app['info']
        status = self.app['status']['resources']['linux']
        spec = info['runtimeSpec']
        pause = self.sandbox['info']['runtimeSpec']
        for target, change in (
                (status, {'cpuShares': '4096'}), (status, {'oomScoreAdj': '985'}),
                (info['config'], {'envs': [{'key': 'SLEEP_TIME', 'value': '30'}]}),
                (info['config']['linux']['resources'], {'oom_score_adj': 1000}),
                (info['config']['linux']['resources'], {'cpu_shares': 2}),
                (self.sandbox['info']['config']['linux']['resources'], {'cpu_shares': 2}),
                (spec['process'], {'args': ['sleep', '180']}),
                (spec['process'], {'env': ['SLEEP_TIME=180']*2}),
                (spec['process'], {'oomScoreAdj': 985}),
                (spec['linux'], {'cgroupsPath': 'foreign'}),
                (spec['linux']['resources'], {'memory': {'limit': 500*1024**2}}),
                (spec['linux']['resources']['cpu'], {'quota': 5000}),
                (spec['linux']['resources']['cpu'], {'shares': 52}),
                (pause['annotations'], {'io.kubernetes.cri.sandbox-cpu-shares': '2'}),
                (pause['linux']['resources']['cpu'], {'shares': 51}),
                (pause['linux']['resources'], {'memory': []}),
                (pause['process'], {'oomScoreAdj': 993})):
            with self.subTest(change=change), patch.dict(target, change):
                with self.assertRaises(ValueError):
                    self.check()
        with patch.dict(self.containers[self.app['status']['id']], Spec=deepcopy(pause)):
            with self.assertRaises(ValueError):
                self.check()
