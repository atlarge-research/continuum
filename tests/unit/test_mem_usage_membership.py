"""Exercise the API and CRI boundaries around the whole-worker MemFree probe."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
import unittest
from unittest.mock import Mock
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.mem_usage import membership
from tests.unit.test_kata_capacity import admitted_job
from tests.unit.test_mem_usage_bindings import START
from tests.unit.test_mem_usage_workload import Cache


class Group:
    """Supply all requested sleep Pods and their attempt-zero records."""

    def __init__(self, run):
        request = run.job(warmup=False)
        self.job = admitted_job(request, str(UUID(int=4)))
        count = request['spec']['parallelism']
        self.job['status'] = {'active': count, 'ready': count}
        self.pods, self.sandboxes, self.apps = [], [], []
        for i in range(count):
            self._add(run, i)

    def _add(self, run, index):
        name = self.job['metadata']['name']
        owner = {'kind': 'Job', 'apiVersion': 'batch/v1', 'controller': True,
                 'uid': self.job['metadata']['uid'], 'name': name}
        pod = deepcopy(self.job['spec']['template'])
        meta = {'uid': str(UUID(int=100+index)), 'namespace': 'default',
                'name': name+f'-{index:05d}'}
        pod['metadata'].update(meta, ownerReferences=[owner], resourceVersion=str(500+index))
        pod['spec']['nodeName'] = run.worker_name
        cid, sid, ip = f'{index:064x}', 'c'+f'{index:063x}', f'10.244.1.{index+3}'
        app = {'name': 'empty', 'image': run.config_digest, 'imageID': run.reference,
               'restartCount': 0, 'started': True, 'ready': True,
               'containerID': 'containerd://'+cid,
               'state': {'running': {'startedAt': START}}}
        pod['status'] = {'phase': 'Running', 'qosClass': 'BestEffort', 'hostIP': run.worker.ip,
                         'podIP': ip, 'podIPs': [{'ip': ip}], 'containerStatuses': [app],
                         'conditions': [{'type': 'Ready', 'status': 'True'}]}
        self.pods.append(pod)
        labels = {'io.kubernetes.pod.'+key: value for key, value in meta.items()}
        handler = '' if run.runtime == 'runc' else run.runtime
        self.sandboxes.append({'id': sid, 'state': 'SANDBOX_READY', 'runtimeHandler': handler,
            'metadata': {**meta, 'attempt': 0}, 'labels': {**labels, **pod['metadata']['labels']}})
        self.apps.append({'id': cid, 'state': 'CONTAINER_RUNNING', 'podSandboxId': sid,
            'metadata': {'name': 'empty', 'attempt': 0}, 'imageRef': run.config_digest,
            'image': {'image': run.config_digest},
            'labels': {**labels, 'io.kubernetes.container.name': 'empty'}})

    def setup(self, run):
        run.attempted = True
        run.job_uid = self.job['metadata']['uid']
        run.node_identities = {2: {'pod_cidr': '10.244.1.0/24'}}
        run.kube = Mock(side_effect=lambda *_a: canonical_json(self.job))
        run.pods = Mock(return_value=(self.pods, '601'))
        run.assigned = Mock(return_value=(self.pods[::-1], '702'))
        run.command = Mock(side_effect=self.inventory)

    def inventory(self, _guest, args, **_kwargs):
        if args[3] == 'pods':
            return canonical_json({'items': self.sandboxes})
        return canonical_json({'containers': self.apps})


def measured():
    cache = Cache()
    cache.warm()
    group = Group(cache.run)
    group.setup(cache.run)
    return cache.run, group


class MembershipTests(unittest.TestCase):
    """Only exactly the same 100 Ready objects may bracket the loaded probe."""

    def test_controller_lag_and_changed_background(self):
        run, group = measured()
        delayed = deepcopy(group.job)
        delayed['status']['ready'] = 99
        run.kube.side_effect = list(map(canonical_json, (delayed, group.job, group.job)))
        pods = membership.wait_ready(run)
        self.assertEqual(len(pods), 100)
        self.assertEqual(run.pods.call_count, 2)
        other = {'metadata': {'uid': str(UUID(int=900)), 'namespace': 'kube-system',
                 'name': 'other', 'resourceVersion': '630'}, 'spec': {'nodeName': run.worker_name},
                 'status': {'phase': 'Running', 'containerStatuses': [
                     {'name': 'proxy', 'restartCount': 1}]}}
        run.assigned.return_value[0].append(other)
        pairs, background = membership.loaded(run, pods)
        self.assertEqual(len(pairs), 100)
        self.assertEqual(background[other['metadata']['uid']]['restarts'], {'proxy': 1})

    def test_late_complete_response_and_incomplete_set(self):
        run, group = measured()
        # Control the observer clock at dispatch and at the final reply.
        # pylint: disable=protected-access
        run._now.side_effect = [0, 0, 300]
        with self.assertRaises(TimeoutError):
            membership.wait_ready(run)
        self.assertIsNone(run.phase_deadline)
        run._now.side_effect = None
        group.pods.pop()
        with self.assertRaisesRegex(ValueError, 'set changed'):
            membership.wait_ready(run)
        run, group = measured()
        group.pods.pop()
        with self.assertRaises(TimeoutError):
            membership.wait_ready(run)
        self.assertEqual(run.pods.call_count, 60)

    def test_failed_first_list_preserves_all_observed_tasks(self):
        for fault in ('route', 'spec', 'foreign'):
            run, group = measured()
            bad = group.pods[0]
            if fault == 'route':
                bad['status']['phase'] = 'Failed'
            elif fault == 'spec':
                bad['spec']['hostPID'] = True
            else:
                bad['metadata']['ownerReferences'][0]['uid'] = str(UUID(int=999))
            with self.subTest(fault=fault):
                with self.assertRaises(ValueError):
                    membership.wait_ready(run)
                known = group.pods[1:] if fault == 'foreign' else group.pods
                self.assertEqual(set(run.pod_names), {v['metadata']['uid'] for v in known})
                self.assertEqual(run.cids, {pod['status']['containerStatuses'][0]['containerID']
                                 .removeprefix('containerd://') for pod in known})

    def test_even_a_ready_object_cannot_change(self):
        for path, value in (
                (('metadata', 'resourceVersion'), 'different'),
                (('metadata', 'ownerReferences', 0, 'uid'), str(UUID(int=5))),
                (('metadata', 'labels', 'controller-uid'), str(UUID(int=5))),
                (('spec', 'nodeName'), 'other'),
                (('spec', 'overhead'), {'cpu': '1'}),
                (('spec', 'hostNetwork'), True),
                (('status', 'qosClass'), 'Burstable'),
                (('status', 'conditions', 0, 'status'), 'False'),
                (('status', 'containerStatuses', 0, 'restartCount'), True),
                (('status', 'containerStatuses', 0, 'imageID'), 'other'),
                (('status', 'containerStatuses', 0, 'containerID'), 'containerd://'+'e'*64),
                (('status', 'containerStatuses', 0, 'state', 'running', 'startedAt'),
                 '2026-01-01T10:01:00Z')):
            run, group = measured()
            expected = deepcopy(membership.wait_ready(run))
            row = group.pods[99]
            for key in path[:-1]:
                row = row[key]
            row[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                membership.loaded(run, expected)

    def test_active_background_addresses_cannot_overlap_memory_pods(self):
        run, group = measured()
        expected = membership.wait_ready(run)
        other = {'metadata': {'uid': str(UUID(int=900)), 'namespace': 'kube-system',
                 'name': 'metrics', 'resourceVersion': '630'},
                 'spec': {'nodeName': run.worker_name},
                 'status': {'phase': 'Running', 'podIP': '10.244.1.3',
                            'podIPs': [{'ip': '10.244.1.3'}]}}
        for assigned in ([other, *group.pods], [*group.pods, other]):
            run.assigned.return_value = assigned, '999'
            with self.assertRaisesRegex(ValueError, 'overlap'):
                membership.loaded(run, expected)
        del other['status']['podIPs']
        with self.assertRaisesRegex(ValueError, 'overlap'):
            membership.loaded(run, expected)
        other['spec']['hostNetwork'] = True
        membership.loaded(run, expected)
        other['spec']['hostNetwork'] = False
        other['status']['phase'] = 'Succeeded'
        membership.loaded(run, expected)

    def test_foreign_pool_or_reused_tasks_in_background(self):
        for key in ('containerStatuses', 'initContainerStatuses', 'ephemeralContainerStatuses',
                    'address', 'retired'):
            with self.subTest(key=key):
                run, group = measured()
                expected = membership.wait_ready(run)
                other = {'metadata': {'uid': str(UUID(int=900)), 'namespace': 'kube-system',
                         'name': 'proxy', 'resourceVersion': '630'},
                         'spec': {'nodeName': run.worker_name}, 'status': {'phase': 'Running'}}
                if key == 'address':
                    other['status'].update(podIP='10.244.2.81', podIPs=[{'ip': '10.244.2.81'}])
                else:
                    cid = {'containerStatuses': group.apps[-1]['id'],
                           'retired': 'a'*64}.get(key, group.sandboxes[-1]['id'])
                    field = 'initContainerStatuses' if key == 'retired' else key
                    other['status'][field] = [{'name': 'proxy', 'restartCount': 0,
                                               'containerID': 'containerd://'+cid}]
                run.assigned.return_value[0].append(other)
                with self.assertRaises(ValueError):
                    membership.loaded(run, expected)

    def test_confirmed_container_cannot_reappear_after_retirement(self):
        run, group = measured()
        membership.loaded(run, membership.wait_ready(run))
        run.attempted = False
        group.sandboxes.clear()
        group.apps = group.apps[:1]
        with self.assertRaisesRegex(ValueError, 'outside its phase'):
            run.inventory()

    def test_worker_must_independently_confirm_every_version(self):
        run, group = measured()
        expected = membership.wait_ready(run)
        changed = deepcopy(group.pods)
        changed[-1]['metadata']['resourceVersion'] = 'other'
        for assigned in (group.pods[:-1], changed):
            run.assigned.return_value = assigned, '999'
            with self.assertRaisesRegex(ValueError, 'Worker and owned'):
                membership.loaded(run, expected)

    def test_job_failure_or_changed_policy_cannot_be_sampled(self):
        for fields in ({'active': 101}, {'ready': 100.0}, {'failed': False},
                       {'conditions': [{'type': 'FailureTarget', 'status': 'True'}]}):
            run, group = measured()
            group.job['status'].update(fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                membership.wait_ready(run)
        for key, value in (('backoffLimit', False), ('completionMode', 'Indexed')):
            run, group = measured()
            group.job['spec'][key] = value
            with self.assertRaises(ValueError):
                membership.wait_ready(run)

    def test_native_inventories_must_match_each_other_and_the_owned_pods(self):
        for source, path, value in (
                ('sandboxes', ('runtimeHandler',), 'runc'),
                ('sandboxes', ('state',), 'SANDBOX_NOTREADY'),
                ('sandboxes', ('labels', 'continuum.io/phase'), 'warmup'),
                ('apps', ('state',), 'CONTAINER_EXITED'),
                ('apps', ('metadata', 'attempt'), False),
                ('apps', ('labels', 'io.kubernetes.pod.name'), 'wrong'),
                ('apps', ('id',), 'f'*64),
                ('apps', ('podSandboxId',), 'c'+f'{98:063x}')):
            run, group = measured()
            expected = membership.wait_ready(run)
            target = getattr(group, source)[-1]
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                membership.loaded(run, expected)
