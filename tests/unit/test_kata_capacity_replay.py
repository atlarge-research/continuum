"""Exercise the capacity collector and moved result reader without guests."""

# pylint: disable=missing-function-docstring,protected-access
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import analysis, kube_sleep, result_bundle
from modules.benchmarks.kata_capacity import runtime
from modules.benchmarks.kata_capacity.descriptor import IMAGE_PIN
from modules.benchmarks.kata_capacity.replay import replay
from modules.software.kube_kata.artifact import WITNESS_SHA256
from tests.unit.kubernetes_fixtures import kata_options
from tests.unit.test_kata_capacity import admitted_job
from tests.unit.test_stress_inputs import RUN_ID, replace_artifact, write_guest_inputs


def _prepared(source, witness=False):
    """Use the stock two-cluster allocation and resolve a real lock."""
    options = kata_options(metrics=True)
    options.update(kube_deployment='pod', cache_worker=True)
    options['node_artifact'].update(sha256=kube_sleep.NODE_PIN,
                                    manifest_sha256=kube_sleep.MANIFEST_PIN)
    if witness:
        options['clock_witness'] = {'path': '/private/shim', 'sha256': WITNESS_SHA256}
    clusters = [{'id': role, 'tier': 'cloud', 'resources': {'vms': {'count': 1,
                 'spec': {'cores': 8, 'memory_gb': memory, 'cpu_quota': 1.0}}}}
                for role, memory in [('controller', 16), ('worker', 128)]]
    documents = {
        'environment': {'kind': 'ContinuumEnvironment', 'provider': {'name': 'qemu', 'config': {
            'base_path': str(source/'runtime'), 'cpu_pin': True, 'delete_on_exit': True,
            'guest_release': '22.04'}}},
        'software': {'kind': 'ContinuumSoftware', 'software': {'modules': [{
            'id': 'stock', 'type': 'kube_kata', 'assign_to': {'match': {'tier': 'cloud'}},
            'config': options}]}},
        'experiment': {'kind': 'ContinuumExperiment', 'infrastructure': {'clusters': clusters},
            'use': {'environment': './environment.yaml', 'software': './software.yaml'},
            'run': {'targets': ['infrastructure', 'software', 'benchmark']},
            'benchmark': {'id': 'capacity', 'type': 'kata_capacity',
                          'assign_to': {'match': {'tier': 'cloud'}}, 'config': {
                              **runtime.OPTIONS, 'image_pins': {'worker': IMAGE_PIN}}}},
    }
    for key, document in documents.items():
        (source/(key+'.yaml')).write_text(yaml.safe_dump({'schema_version': 1, **document}))
    return prepare_lock(resolve_experiment(source/'experiment.yaml'))


def _node(guest):
    return {'kind': 'Node', 'apiVersion': 'v1',
            'metadata': {'name': runtime.shared._hostname(guest),
                         'uid': str(UUID(int=guest.vm_id))},
            'spec': {'podCIDR': '10.244.1.0/24'},
            'status': {'nodeInfo': {'bootID': str(UUID(int=guest.vm_id+5))},
                       'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
                       'capacity': {'pods': '110', 'cpu': '8'}, 'allocatable': {'pods': '110'},
                       'conditions': [{'type': name, 'status': 'False'} for name in
                                      ('DiskPressure', 'MemoryPressure', 'PIDPressure')]
                                     + [{'type': 'Ready', 'status': 'True'}]}}


def _page(items, kind='PodList'):
    return {'apiVersion': 'v1', 'kind': kind, 'metadata': {'resourceVersion': '15'},
            'items': items}


def _workload(job, worker, warning):
    """One saturated poll with 107 active applications, three system Pods and blocked demand."""
    sandbox, apps, pods = [], [], []
    labels = job['metadata']['labels']
    owner = {'kind': 'Job', 'apiVersion': 'batch/v1', 'controller': True,
             'uid': job['metadata']['uid'], 'name': job['metadata']['name']}
    for index in range(108):
        uid, name = str(UUID(int=100+index)), 'work-'+str(index)
        meta = {'uid': uid, 'name': name, 'namespace': 'default'}
        pod = deepcopy(job['spec']['template'])
        pod['metadata'].update(meta, ownerReferences=[owner])
        pods.append(pod)
        if index == 107:
            pod['status'] = {'phase': 'Pending', 'conditions': [{
                'type': 'PodScheduled', 'status': 'False', 'reason': 'Unschedulable',
                'message': '0/2 nodes: 1 Too many pods'}]}
            break
        sid, cid = f'{100+index:064x}', f'{500+index:064x}'
        pod['spec']['nodeName'] = worker
        pod['status'] = {'phase': 'Running', 'containerStatuses': [{
            'name': 'empty', 'restartCount': 0, 'state': {'running': {}},
            'containerID': 'containerd://'+cid}]}
        identity = {'io.kubernetes.pod.'+k: v for k, v in meta.items()}
        sandbox.append({'id': sid, 'state': 'SANDBOX_READY', 'metadata': {**meta, 'attempt': 0},
                        'runtimeHandler': 'kata-qemu', 'labels': {**identity, **labels}})
        apps.append({'id': cid, 'metadata': {'name': 'empty', 'attempt': 0}, 'podSandboxId': sid,
                     'state': 'CONTAINER_RUNNING', 'imageRef': IMAGE_PIN['config_digest'],
                     'image': {'image': IMAGE_PIN['config_digest']},
                     'labels': {**identity, 'io.kubernetes.container.name': 'empty'}})

    def event(index, pod, reason):
        target = pod['metadata']
        return {'metadata': {'uid': str(UUID(int=index))}, 'reason': reason,
                'involvedObject': {'uid': target['uid'], 'name': target['name'], 'kind': 'Pod',
                                   'namespace': 'default'}, 'message': '1 Too many pods',
                'source': {'component': 'default-scheduler'}}

    events = [event(300, pods[-1], 'FailedScheduling')]
    if warning:
        events.append(event(301, pods[0], 'FailedCreatePodSandBox'))
    return pods, sandbox, apps, _page(events, 'EventList')


def _replies(guests, image, warning):
    """Native replies in wire order, including a late sandbox after API deletion."""
    nodes = [_node(guest) for guest in guests.values()]
    worker = nodes[1]['metadata']['name']
    runtime_class = {'kind': 'RuntimeClass', 'apiVersion': 'node.k8s.io/v1',
                     'metadata': {'name': 'kata-qemu', 'uid': str(UUID(int=8))},
                     'handler': 'kata-qemu'}
    checks = [_page(nodes, 'List'), runtime_class, runtime_class, nodes[1],
              {'kubeletconfig': {'maxPods': 110}}]
    system = [{'metadata': {'uid': str(UUID(int=30+i)), 'labels': {'app': name},
                            'name': name, 'namespace': 'kube-system'},
               'spec': {'nodeName': worker}, 'status': {'phase': 'Running',
                    'conditions': [{'type': 'Ready', 'status': 'True'}]}}
              for i, name in enumerate(('flannel', 'kube-proxy', 'metrics-server'))]
    yield from checks
    yield _page(system)
    yield b''
    yield nodes[1]['status']['nodeInfo']['bootID'].encode()
    yield b'MemTotal: 131903724 kB\n'
    yield {'config': {'containerd': {'snapshotter': 'overlayfs', 'runtimes': {
        'kata-qemu': {'runtimeType': 'io.containerd.kata-qemu.v2'}}}}}
    digest = image.identity.config_digest
    yield f'Image is up to date for {digest}\n'.encode()
    yield {'status': {'id': digest, 'repoDigests': [image.immutable_ref]}}
    yield b''
    yield _page([])
    token = UUID(RUN_ID).hex
    job = runtime.job('kata-capacity-'+token, {'continuum.io/run': token}, worker,
                      image.immutable_ref)
    job = admitted_job(job, str(UUID(int=9)))
    yield job
    pods, sandboxes, apps, events = _workload(job, worker, warning)
    for _ in runtime.WAIT_POINTS:
        yield from [job, _page(pods), _page(system+pods[:-1]), {'items': sandboxes},
                    {'containers': apps}, events]
    yield from checks
    yield job
    deleting = deepcopy(job)
    deleting['metadata'].update(deletionTimestamp='2026-01-01T00:00:00Z',
                                finalizers=['foregroundDeletion'])
    yield deleting
    late = deepcopy(sandboxes[0])
    late.update(id='f'*64, state='SANDBOX_NOTREADY')
    for key in ('uid', 'name'):
        value = pods[-1]['metadata'][key]
        late['metadata'][key] = late['labels']['io.kubernetes.pod.'+key] = value
    yield from [b'', _page([]), {'items': [late]}, {'containers': []},
                b'', _page([]), {'items': []}, {'containers': []}]


def _bundle(parent, *, warning=False):
    """Run the actual procedure with synthetic transport and then move its result."""
    with TemporaryDirectory() as source:
        locked = _prepared(Path(source))
    root = parent/UUID(RUN_ID).hex
    root.mkdir(mode=0o700)
    inputs = write_guest_inputs(root, locked, 1)
    del inputs['experiment.lock']  # Already included by the standard publisher.
    guests = {i: SimpleNamespace(vm_id=i, name=prefix+'_operator', ip=f'192.168.100.{i+1}',
                                 owner_id='local', owner_login='operator')
              for i, prefix in [(1, 'cloud_controller'), (2, 'cloud2')]}
    pin, = locked.plan.phases[-1].images
    image = SimpleNamespace(immutable_ref='127.0.0.1:5000/'+pin.local_name+'@'
                            +pin.source_manifest_digest,
                            identity=SimpleNamespace(config_digest=pin.expected_config_digest,
                                                     manifest_digest=pin.source_manifest_digest))
    deployment = SimpleNamespace(known_hosts=root/'guest_known_hosts', ssh_key=root/'unused')
    replies = _replies(guests, image, warning)
    clock = SimpleNamespace(now=0.0)

    def capture(*_args, **_kwargs):
        raw = next(replies)
        return 0, raw if isinstance(raw, bytes) else canonical_json(raw), b''

    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, 'now', clock.now+seconds)
    primary, evidence = None, None
    with (patch.object(kube_sleep, 'time', clock), patch.object(runtime.kata, 'time', clock),
          patch.object(runtime.shared, '_bound_images', return_value=(
              guests, {'worker': (pin, image)})),
          patch.object(runtime.execution, 'capture', capture)):
        try:
            evidence = runtime.run_benchmark(locked.experiment, locked.plan, deployment,
                                             None, None, None, root)
        except runtime.execution.BenchmarkFailure as failure:
            if not warning or failure.evidence.status != 'missing_required_data':
                raise
            primary = failure
    if next(replies, None) is not None:
        raise AssertionError('Unconsumed synthetic wire replies')
    runtime.finalize_result(SimpleNamespace(
        run_id=RUN_ID, directory=root, primary_failure=primary, benchmark=evidence,
        lock_sha256=analysis.sha(locked.serialized), phase_completed='benchmark',
        cleanup='verified', teardown_failure=None, retained_artifacts=tuple(inputs.items())))
    return root.rename(parent/'moved')


class CapacityReplayTests(unittest.TestCase):
    """Only complete native evidence supports a stock-slot observation."""

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.root = _bundle(Path(tmp))
        self.result = result_bundle.load_result_bundle(self.root)
        self.commands = [decode_json(row) for row in self.raw('commands.jsonl').splitlines()]

    def raw(self, role):
        return (self.root/self.result['artifacts'][role]['path']).read_bytes()

    def stream(self, *args, index=0, suffix='stdout'):
        rows = [r for r in self.commands if r['argv'][3:3+len(args)] == list(args)]
        return rows[index]['receipt']+'.'+suffix

    def reject(self, role, raw):
        """Make a self-consistent substitution, then restore the original evidence."""
        original = self.raw(role)
        manifest = self.root/'result.json'
        try:
            changed = deepcopy(self.result)
            replace_artifact(self.root, changed, role, raw)
            manifest.write_bytes(canonical_json(changed)+b'\n')
            self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
            self.assertEqual(replay(self.root)['status'], 'held', role)
        finally:
            (self.root/self.result['artifacts'][role]['path']).write_bytes(original)
            manifest.write_bytes(canonical_json(self.result)+b'\n')

    def test_moved_result_replays_without_guests_or_waits(self):
        with (patch.object(runtime.execution, 'capture', side_effect=AssertionError),
              patch.object(kube_sleep.time, 'sleep', side_effect=AssertionError),
              patch.object(runtime.CapacityRun, 'save', side_effect=AssertionError)):
            report = replay(self.root)
        self.assertEqual(report['status'], 'stock_slots_verified', report)
        self.assertEqual(report['run_id'], RUN_ID)
        self.assertEqual(report['native_commands'], len(self.commands))
        self.assertEqual(report['pod_slots'], 110)
        self.assertEqual(report['observations'][-1]['background_slots'], 3)
        self.assertEqual(report['observations'][-1]['running'], 107)
        self.assertEqual(report['observations'][-1]['pending_unassigned'], 1)
        self.assertFalse(report['scientific_qualified'])

    def test_recomputed_witness_lock_is_incompatible_with_capacity(self):
        with TemporaryDirectory() as source:
            locked = _prepared(Path(source), witness=True)
        with self.assertRaises(ValueError):
            runtime.planned_scope(locked.experiment, locked.plan)

    def test_clean_but_held_attempt_cannot_be_promoted(self):
        with TemporaryDirectory() as folder:
            root = _bundle(Path(folder), warning=True)
            record = result_bundle.load_result_bundle(root)
            self.assertEqual(record['workload_cleanup']['status'], 'succeeded')
            report = replay(root)
            self.assertEqual(report['status'], 'held')
            self.assertIn('unconfirmed', report['reason'])
            record['outcome'] = {'status': 'succeeded', 'detail': None}
            record['acceptance']['passed'] = True
            (root/'result.json').write_bytes(canonical_json(record)+b'\n')
            self.assertTrue(result_bundle.load_result_bundle(root)['acceptance']['passed'])
            self.assertEqual(replay(root)['status'], 'held')

    def test_ledger_and_each_stream_are_bound_to_the_expected_command(self):
        for key, value in (('returncode', False), ('vm_id', 2), ('argv', ['true'])):
            rows = deepcopy(self.commands)
            rows[0][key] = value
            with self.subTest(field=key):
                self.reject('commands.jsonl', b''.join(canonical_json(row)+b'\n' for row in rows))
        extra = self.raw('commands.jsonl')+canonical_json(self.commands[0])+b'\n'
        self.reject('commands.jsonl', extra)
        self.reject(self.stream('create', suffix='stdin'), b'{}')
        self.reject(self.stream('get', 'nodes', suffix='stderr'), b'warning')
        node = self.stream('get', 'node')
        self.reject(node, b'{"metadata":{},'+self.raw(node)[1:])
        self.reject(self.stream('pull'), b'Image is up to date for another image\n')

    def test_uid_preconditions_and_residual_cri_state(self):
        self.reject(self.stream('delete', suffix='stdin'), b'{}')
        deletion = self.stream('delete')
        job = decode_json(self.raw(deletion))
        job['metadata']['uid'] = str(UUID(int=999))
        self.reject(deletion, canonical_json(job))
        self.reject(self.stream('get', 'job', index=-3), b'')
        self.reject(self.stream('pods', index=-1), self.raw(self.stream('pods', index=-2)))
        self.reject(self.stream('ps', index=-1), self.raw(self.stream('ps')))
        cleanup = decode_json(self.raw('cleanup.json'))
        cleanup['sandbox_ids'].remove('f'*64)
        self.reject('cleanup.json', canonical_json(cleanup))

    def test_slot_counts_image_and_pod_identity_require_native_support(self):
        for args, field, value in [
                (('get', 'node'), ('status', 'capacity', 'pods'), '111'),
                (('get', 'node'), ('metadata', 'name'), 'other'),
                (('get', 'nodes'), ('items', 0, 'status', 'capacity', 'cpu'), '4'),
                (('inspecti',), ('status', 'id'), 'sha256:'+'1'*64),
                (('pods',), ('items', 0, 'runtimeHandler'), 'runc'),
                (('pods',), ('items', 0, 'metadata', 'uid'), str(UUID(int=101))),
                (('ps',), ('containers', 0, 'podSandboxId'), '2'*64),
                (('ps',), ('containers', 0, 'image', 'image'), 'other'),
                (('ps',), ('containers', 0, 'labels', 'io.kubernetes.pod.uid'),
                 str(UUID(int=101)))]:
            role = self.stream(*args)
            changed = decode_json(self.raw(role))
            target = changed
            for key in field[:-1]:
                target = target[key]
            target[field[-1]] = value
            with self.subTest(field=field):
                self.reject(role, canonical_json(changed))

    def test_conflicting_native_claims_cannot_reuse_a_valid_observation(self):
        def pod_list(path, index):
            matches = [r for r in self.commands if r['argv'][-1].startswith(path+'?')]
            return matches[index]['receipt']+'.stdout'

        selected = pod_list('/api/v1/namespaces/default/pods', 1)
        assigned = pod_list('/api/v1/pods', 1)
        first = self.stream('get', 'job', index=1)
        before_delete = self.stream('get', 'job', index=-3)
        worker = self.stream('get', 'node')
        for role, path, value in [
                (before_delete, ('status',), {'failed': 1}),
                (before_delete, ('status',), {'succeeded': 1}),
                (before_delete, ('status',), {
                    'uncountedTerminatedPods': {'failed': [str(UUID(int=100))]}}),
                (before_delete, ('status',), {
                    'uncountedTerminatedPods': {'succeeded': [str(UUID(int=100))]}}),
                (selected, ('items', 0, 'status', 'containerStatuses', 0, 'lastState'),
                 {'terminated': {'exitCode': 1}}),
                (first, ('spec', 'suspend'), True),
                (first, ('metadata', 'deletionTimestamp'), '2026-01-01T00:00:00Z'),
                (first, ('spec', 'selector'), {'matchLabels': {'controller-uid': 'other'}}),
                (self.stream('delete'), ('metadata', 'deletionTimestamp'), True),
                (worker, ('status', 'addresses', 0, 'address'), '192.0.2.111'),
                (worker, ('status', 'conditions', -1, 'status'), 'False'),
                (self.stream('get', 'nodes'), ('items', 1, 'status', 'allocatable', 'pods'), '20'),
                (selected, ('items', 0, 'spec', 'schedulerName'), 'other'),
                (selected, ('items', 0, 'metadata', 'labels', 'controller-uid'), 'other'),
                (selected, ('items', 0, 'status', 'hostIP'), '192.0.2.111'),
                (selected, ('items', 0, 'status', 'containerStatuses', 0, 'imageID'), 'other'),
                (assigned, ('items', 3, 'status', 'containerStatuses', 0, 'containerID'),
                 'containerd://'+'e'*64)]:
            with self.subTest(field=path):
                data = decode_json(self.raw(role))
                target = data
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                self.reject(role, canonical_json(data))

    def test_incomplete_or_unrecognized_final_sandbox_blocks_absence(self):
        job = decode_json(self.raw(self.stream('create')))['metadata']
        for residual in ({'metadata': {'namespace': 'default', 'name': job['name']+'-abcde'}},
                         {'labels': {'batch.kubernetes.io/controller-uid': job['uid']}}, {}):
            with self.subTest(row=residual):
                raw = canonical_json({'items': [{'id': 'e'*64, **residual}]})
                self.reject(self.stream('pods', index=-1), raw)

    def test_reported_observations_and_clock_must_fit_the_protocol(self):
        for index, field, value in [(0, 'running', 106), (0, 'pod_cap_events', []),
                                    (0, 'elapsed_seconds', 24.9), (0, 'elapsed_seconds', 60.0),
                                    (-1, 'elapsed_seconds', 300.0)]:
            observations = decode_json(self.raw('observations.json'))
            observations[index][field] = value
            with self.subTest(index=index, field=field, value=value):
                self.reject('observations.json', canonical_json(observations))
        for key, field, value in [('metrics', 'kubernetes.observed_peak_running', 110),
                                  ('counts', 'pods.requested', 999),
                                  ('resolved_inputs', 'observation_seconds', 240.0)]:
            changed = deepcopy(self.result)
            changed[key][field] = value
            (self.root/'result.json').write_bytes(canonical_json(changed)+b'\n')
            with self.subTest(key=key):
                self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
                self.assertEqual(replay(self.root)['status'], 'held')

    def test_absent_cleanup_or_unconsumed_stream_prevents_success(self):
        changed = deepcopy(self.result)
        del changed['artifacts']['cleanup.json']
        changed['workload_cleanup'] = {'status': 'failed', 'detail': 'incomplete'}
        changed['acceptance'] = {'passed': False, 'missing_evidence': ['artifact:cleanup.json']}
        (self.root/'result.json').write_bytes(canonical_json(changed)+b'\n')
        self.assertFalse(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        with patch.object(runtime.CapacityRun, 'create', side_effect=AssertionError):
            self.assertEqual(replay(self.root)['status'], 'held')
        changed = deepcopy(self.result)
        replace_artifact(self.root, changed, 'command-0001.stdin', b'extra')
        (self.root/'result.json').write_bytes(canonical_json(changed)+b'\n')
        self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        self.assertIn('Unconsumed', replay(self.root)['reason'])

    def test_artifact_limits_applied_before_hashing(self):
        record = deepcopy(self.result)
        record['artifacts']['commands.jsonl']['size'] = 129*1024**2
        (self.root/'result.json').write_bytes(canonical_json(record))
        with patch.object(result_bundle, '_validate_receipt', side_effect=AssertionError):
            self.assertEqual(replay(self.root)['status'], 'held')
