"""Simulate two- and four-worker cache and membership checks without a live cluster."""

# pylint: disable=missing-function-docstring,protected-access
from base64 import b64encode
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import kube_headroom
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import trace as kata
from modules.benchmarks.kube_startup import workload
from modules.benchmarks.mem_usage import membership
from tests.unit.test_kube_startup_timing import StartupGroup
from tests.unit.test_kube_startup_workload import DIGEST, burstable
from tests.unit.test_mem_usage_bindings import Worker
from tests.unit.test_mem_usage_workload import Cache, JOB, LOG
from tests.unit.test_stress_runtime import TOKEN


class Cluster:
    """Supply one cache Pod and a separate native command stream per worker."""

    def __init__(self, count):
        self.guests = [SimpleNamespace(vm_id=i, name=f'cloud{i}', ip=f'192.0.2.{i}')
                       for i in range(2, 2+count)]
        run = self.run = workload.StartupRun(
            SimpleNamespace(name=TOKEN), None, None, self.guests[0], 'pinned', DIGEST, {}, '', '',
            runtime='runc', size=kube_headroom.SMALL, additional_workers=tuple(self.guests[1:]))
        self.base = Cache(run)
        self.active, self.ended = [], []
        self.native, self.logs, self.records = {}, {}, {}
        self.inventory = {g.name: {'items': [], 'containers': []} for g in self.guests}
        for guest in self.guests:
            self._worker(guest)
        self.uids = [p['metadata']['uid'] for p in self.ended]
        self.done = {'succeeded': count, 'conditions': [{'type': 'Complete', 'status': 'True'}]}
        run.command = self.command
        run.save = lambda role, raw: self.records.update({role: decode_json(raw)})

    def _worker(self, guest):
        run, index = self.run, guest.vm_id
        run.node_identities[index] = {'memory_bytes': 16373056*1024,
                                      'pod_cidr': f'10.244.{index-1}.0/24'}
        boot = run.workers[guest.name].boot = str(UUID(int=index+60))
        cid = f'a{index+900:063x}'
        for original, dest in ((self.base.pod, self.active), (self.base.ended, self.ended)):
            pod = deepcopy(original)
            pod['metadata'].update(uid=str(UUID(int=index+10)), name=run.name+f'-{index:05d}')
            pod['spec']['nodeName'] = guest.name
            pod['status'].update(hostIP=guest.ip, qosClass='Burstable')
            app, = pod['status']['containerStatuses']
            app['containerID'] = 'containerd://'+cid
            if 'terminated' in app['state']:
                app['state']['terminated']['containerID'] = app['containerID']
            dest.append(pod)
        target = SimpleNamespace(boot=boot, worker=guest, reference=run.reference,
                                 config_digest=run.config_digest)
        native = self.native[guest.name] = Worker(target, [self.active[-1]], run.pause)
        row = native.rows[cid]
        burstable(*row[:2], warmup=True, small=True)
        self.logs[guest.name] = {'boot_id': boot, 'path': row[0]['status']['logPath'],
                                 'sha256': sha(LOG), 'bytes': len(LOG),
                                 'data': b64encode(LOG).decode()}

    def command(self, guest, args, *, payload=None, timeout=30, **_kwargs):
        if args[-1] == trace.NATIVE:
            log = self.logs[guest.name]
            assert decode_json(payload) == {'action': 'log', 'path': log['path']}
            return canonical_json(log)
        if args[-1] == kata.RUNC_BINDINGS:
            return self.native[guest.name].command(guest, args, payload=payload, timeout=timeout)
        assert args[3] in ('pods', 'ps')
        return canonical_json(self.inventory[guest.name])

    def warm(self, *polls, cleanup=()):
        job = self.base.job
        stages = [({'active': len(self.guests)}, self.active), *polls, (self.done, self.ended)]
        self.base.deleted['status'] = self.done
        replies = [job, *({**job, 'status': status} for status, _ in stages),
                   {**job, 'status': self.done}, self.base.deleted]
        empty = [b'']*(len(cleanup)+1)
        self.run.kube = Mock(side_effect=[b'', *map(canonical_json, replies), *empty])
        lists = [[], *(pods for _, pods in stages), *cleanup, []]
        self.run.pods = Mock(side_effect=[(v, str(i)) for i, v in enumerate(lists)])
        self.run.warmup()

    def measure(self, *, uneven=False):
        self.warm()
        run = self.run
        group = StartupGroup(run)
        group.job['status'] = {'active': len(group.pods), 'ready': len(group.pods)}
        run.attempted, run.job_uid = True, group.job['metadata']['uid']
        run.kube = Mock(return_value=canonical_json(group.job))
        run.pods = Mock(return_value=(group.pods, '601'))
        workers = {g.name: [] for g in self.guests}
        for i, pod in enumerate(group.pods):
            guest = self.guests[1 if uneven and i == 24 else i//25]
            ip = f'10.244.{guest.vm_id-1}.{3+i}'
            pod['spec']['nodeName'] = guest.name
            pod['status'].update(hostIP=guest.ip, podIP=ip, podIPs=[{'ip': ip}])
            workers[guest.name].append(pod)
            rows = self.inventory[guest.name]
            rows['items'].append(group.sandboxes[i])
            rows['containers'].append(group.apps[i])
        run.assigned = lambda name: (workers[name], '602')
        return membership.wait_ready(run)


class CacheTests(unittest.TestCase):
    """Cover staggered Job accounting and the handoff to the measured Job."""

    def test_completed_and_uncounted_pods_in_different_orders(self):
        for count in (2, 4):
            cluster = Cluster(count)
            first, second = cluster.uids[:2]
            early = [cluster.ended[0], *cluster.active[1:]]
            cluster.warm(({'uncountedTerminatedPods': {'succeeded': [first]}}, early[::-1]),
                         ({'succeeded': 1, 'uncountedTerminatedPods': {'succeeded': [second]}},
                          cluster.ended[::-1]))
            proof = cluster.records['warmup.json']
            self.assertEqual(proof['job_uid'], JOB)
            self.assertEqual(proof['workers'].keys(), cluster.run.workers.keys())
            for guest, uid in zip(cluster.guests, cluster.uids, strict=True):
                self.assertEqual(proof['workers'][guest.name]['pod_uid'], uid)
                self.assertEqual(len(cluster.native[guest.name].batches), 1)
            retired = cluster.records['warmup-cleanup.json']
            self.assertEqual(retired['pod_uids'], sorted(cluster.uids))
            self.assertEqual(len(retired['sandbox_ids']), count)
            self.assertEqual(len(retired['container_ids']), count)
            self.assertEqual(cluster.run.request['spec']['parallelism'], count*25)

    def test_counted_or_pending_uids_cannot_be_substituted(self):
        for problem in ('counted', 'lost', 'foreign', 'repeat', 'final'):
            cluster = Cluster(2)
            a, b = cluster.uids
            first = {'uncountedTerminatedPods': {'succeeded': [a]}}
            second = {'uncountedTerminatedPods': {'succeeded': [b]}}
            if problem == 'counted':
                first = {'succeeded': 1}
                second = {'succeeded': 1, 'uncountedTerminatedPods': {'succeeded': [a]}}
            elif problem == 'foreign':
                second = {'succeeded': 1, 'uncountedTerminatedPods': {'succeeded': [JOB]}}
            elif problem == 'repeat':
                second = {'uncountedTerminatedPods': {'succeeded': [a, a]}}
            elif problem == 'final':
                second = {**cluster.done, 'uncountedTerminatedPods': {'succeeded': [b]}}
            early = [cluster.ended[0], cluster.active[1]]
            with self.subTest(problem=problem), self.assertRaisesRegex(ValueError, 'accounting'):
                cluster.warm((first, early), (second, cluster.ended))
            self.assertIsNone(cluster.run.cache)

    def test_swapping_two_known_container_ids_at_deletion_blocks_handoff(self):
        cluster = Cluster(2)
        last = deepcopy(cluster.ended)
        for pod, other in zip(last, cluster.ended[::-1], strict=True):
            app, = pod['status']['containerStatuses']
            app['containerID'] = other['status']['containerStatuses'][0]['containerID']
            app['state']['terminated']['containerID'] = app['containerID']
        with self.assertRaises(ValueError):
            cluster.warm(cleanup=[last])
        self.assertIsNone(cluster.run.cache)

    def test_double_assignment_relocation_or_wrong_log_boot(self):
        for problem in ('same', 'swapped', 'boot'):
            cluster = Cluster(4)
            if problem == 'boot':
                cluster.logs['cloud5']['boot_id'] = cluster.logs['cloud2']['boot_id']
            else:
                pods = cluster.active if problem == 'same' else cluster.ended
                pods[-1]['spec']['nodeName'] = 'cloud2'
                pods[-1]['status']['hostIP'] = cluster.guests[0].ip
            reason = 'log' if problem == 'boot' else 'placement'
            with self.subTest(problem=problem), self.assertRaisesRegex(ValueError, reason):
                cluster.warm()
            self.assertIsNone(cluster.run.cache)


class MembershipTests(unittest.TestCase):
    """Keep assignment and all current and retired native identities on the correct host."""

    def test_pending_assignment_is_sticky(self):
        for node in ('', 'cloud3'):
            cluster = Cluster(2)
            run = cluster.run
            run.job_uid = JOB
            pending = deepcopy(cluster.active[0])
            pending['status'] = {'phase': 'Pending', 'qosClass': 'Burstable'}
            run._remember_pod(pending)
            pending['spec']['nodeName'] = node
            with self.subTest(node=node), self.assertRaisesRegex(ValueError, 'placement'):
                run._remember_pod(pending)

    def test_all_fifty_ready_do_not_prove_a_balanced_assignment(self):
        cluster = Cluster(2)
        pods = cluster.measure(uneven=True)
        self.assertEqual(len(pods), 50)
        with self.assertRaisesRegex(ValueError, 'Uneven'):
            membership.loaded(cluster.run, pods)

    def test_measurement_requires_complete_native_pairs_on_their_own_guest(self):
        for count in (2, 4):
            cluster = Cluster(count)
            pods = cluster.measure()
            pairs, background = membership.loaded(cluster.run, pods)
            self.assertEqual(pairs.keys(), pods.keys())
            self.assertEqual(len(pairs), 25*count)
            self.assertEqual(background, {})
            for key in ('items', 'containers'):
                first, last = cluster.inventory['cloud2'], cluster.inventory[f'cloud{count+1}']
                first[key][0], last[key][0] = last[key][0], first[key][0]
            with self.assertRaisesRegex(ValueError, 'worker'):
                membership.loaded(cluster.run, pods)

    def test_foreign_container_linked_to_a_sandbox_on_another_worker_in_either_order(self):
        for first, last in (('cloud2', 'cloud3'), ('cloud3', 'cloud2')):
            cluster = Cluster(2)
            pods = cluster.measure()
            sid = cluster.inventory[last]['items'][0]['id']
            cluster.inventory[first]['containers'].append({
                'id': 'e'*64, 'podSandboxId': sid, 'labels': {
                    'io.kubernetes.pod.namespace': 'default', 'io.kubernetes.pod.name': 'foreign',
                    'io.kubernetes.pod.uid': str(UUID(int=999))}})
            with self.subTest(first=first), self.assertRaises(ValueError):
                membership.loaded(cluster.run, pods)

    def test_application_id_cannot_be_a_background_sandbox(self):
        cluster = Cluster(2)
        pods = cluster.measure()
        inventory = cluster.inventory['cloud2']
        # A background Pod may have several containers attached to its own sandbox.
        for cid in ('d'*64, 'e'*64):
            inventory['containers'].append({
                'id': cid, 'podSandboxId': 'f'*64, 'labels': {
                    'io.kubernetes.pod.namespace': 'default', 'io.kubernetes.pod.name': 'foreign',
                    'io.kubernetes.pod.uid': str(UUID(int=999))}})
        other = inventory['containers'][-1]
        other['podSandboxId'] = inventory['containers'][0]['id']
        with self.assertRaises(ValueError):
            membership.loaded(cluster.run, pods)
        other['podSandboxId'] = 'f'*64
        pairs, _ = membership.loaded(cluster.run, pods)
        self.assertEqual(len(pairs), 50)

    def test_failed_inventory_keeps_every_readable_sandbox(self):
        for operation, count in (('pods', 75), ('ps', 100)):
            cluster = Cluster(4)
            pods = cluster.measure()

            def read(guest, args, *, fail=operation, source=cluster, **kwargs):
                if guest.name == 'cloud3' and args[3] == fail:
                    raise OSError('unavailable')
                return source.command(guest, args, **kwargs)

            cluster.run.command = read
            with self.subTest(operation=operation), self.assertRaisesRegex(OSError, 'unavailable'):
                membership.loaded(cluster.run, pods)
            expected = {row['id'] for name, entries in cluster.inventory.items()
                        if name != 'cloud3' or operation == 'ps' for row in entries['items']}
            self.assertEqual(len(expected), count)
            self.assertEqual(cluster.run.sids, expected)

    def test_swapped_measured_cids_at_deletion_are_not_the_same_pairs(self):
        cluster = Cluster(2)
        pods = cluster.measure()
        membership.loaded(cluster.run, pods)
        first, *_, last = deepcopy(list(pods.values()))
        app, = first['status']['containerStatuses']
        app['containerID'] = last['status']['containerStatuses'][0]['containerID']
        with self.assertRaises(ValueError):
            cluster.run._remember_pod(first)

    def test_container_only_retirement_cannot_cross_workers(self):
        cluster = Cluster(2)
        pods = cluster.measure()
        membership.loaded(cluster.run, pods)
        exited = {**cluster.inventory['cloud3']['containers'][-1], 'state': 'CONTAINER_EXITED'}
        for rows in cluster.inventory.values():
            rows.update(items=[], containers=[])
        cluster.inventory['cloud3']['containers'] = [exited]
        self.assertEqual(cluster.run.inventory(), ([], [exited]))
        cluster.inventory['cloud3']['containers'] = []
        cluster.inventory['cloud2']['containers'] = [exited]
        with self.assertRaisesRegex(ValueError, 'worker'):
            cluster.run.inventory()

    def test_duplicate_background_uid_or_retired_owner_is_not_background(self):
        for problem in ('duplicate', 'retired', 'label'):
            cluster = Cluster(2)
            pods = cluster.measure()
            for guest in cluster.guests:
                uid = 999 if problem == 'duplicate' else 999+guest.vm_id
                meta = {'uid': str(UUID(int=uid)), 'resourceVersion': '700',
                        'name': 'flannel', 'namespace': 'kube-system'}
                if problem == 'retired':
                    meta['ownerReferences'] = [{'uid': JOB}]
                elif problem == 'label':
                    meta['labels'] = {'batch.kubernetes.io/controller-uid': JOB}
                cluster.run.assigned(guest.name)[0].append({
                    'metadata': meta, 'spec': {'nodeName': guest.name, 'hostNetwork': True},
                    'status': {'phase': 'Running'}})
            with self.subTest(problem=problem), self.assertRaises(ValueError):
                membership.loaded(cluster.run, pods)

    def test_retired_job_label_alone_still_marks_a_sandbox(self):
        cluster = Cluster(2)
        pods = cluster.measure()
        meta = {'uid': str(UUID(int=999)), 'name': 'leftover', 'namespace': 'default'}
        labels = {'io.kubernetes.pod.'+key: value for key, value in meta.items()}
        labels['controller-uid'] = JOB
        cluster.inventory['cloud2']['items'].append({
            'id': 'e'*64, 'labels': labels, 'metadata': meta})
        with self.assertRaises(ValueError):
            membership.loaded(cluster.run, pods)

    def test_retired_sandbox_reference_from_a_different_guest_blocks_create(self):
        cluster = Cluster(2)
        cluster.warm()
        proof = cluster.records['warmup.json']['workers']['cloud2']
        cluster.inventory['cloud3']['containers'].append({
            'id': 'e'*64, 'podSandboxId': proof['sandbox_id'], 'labels': {
                'io.kubernetes.pod.namespace': 'default', 'io.kubernetes.pod.name': 'foreign',
                'io.kubernetes.pod.uid': str(UUID(int=600))}})
        with self.assertRaisesRegex(ValueError, 'Warmup runtime reappeared'):
            cluster.run.create()
