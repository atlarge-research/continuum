"""Offline R03 planning, native identity and failure-ordering checks."""

# pylint: disable=protected-access,missing-function-docstring,missing-class-docstring

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration import yaml_io
from modules.benchmarks.empty import descriptor, runtime, trace
from modules.benchmarks.execution import BenchmarkFailure
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit import test_kubecontrol_inputs

TOKEN = 'a'*32
UID = 'a0000000-0000-0000-0000-000000000001'
POD = 'a0000000-0000-0000-0000-000000000002'
CID = 'b'*64
SID = 'c'*64
PIN = descriptor.IMAGE_PIN
REF = '127.0.0.1:15300/columbo-r03-empty@'+PIN['source_ref'].partition('@')[2]
ROOT = Path(__file__).resolve().parents[2]
CASE = ROOT/'configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml'


def prepared(root):
    options = test_kubecontrol_inputs.KubecontrolInputTests().options()
    options.update(kube_deployment='call', cache_worker=True)
    docs = {
        'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
                        'provider': {'name': 'qemu', 'config': {
                            'base_path': str(root/'runtime'), 'cpu_pin': True}}},
        'software': {'kind': 'ContinuumSoftware', 'schema_version': 1,
                     'software': {'modules': [{'id': 'columbo', 'type': 'kubecontrol',
                         'assign_to': {'match': {'tier': 'cloud'}}, 'config': options}]}},
        'experiment': {'kind': 'ContinuumExperiment', 'schema_version': 1,
                       'use': {'environment': './environment.yaml', 'software': './software.yaml'},
                       'run': {'targets': ['infrastructure', 'software', 'benchmark']},
                       'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                           'resources': {'vms': {'count': 2, 'spec': {
                               'cores': 8, 'memory_gb': 32, 'cpu_quota': 1.0}}}}]},
                       'benchmark': {'id': 'trace', 'type': 'empty',
                                     'assign_to': {'match': {'tier': 'cloud'}},
                                     'config': {**descriptor.OPTIONS,
                                                'image_pins': {'worker': PIN}}}},
    }
    for name, doc in docs.items():
        (root/(name+'.yaml')).write_text(yaml.safe_dump(doc))
    return prepare_lock(resolve_experiment(root/'experiment.yaml'))


def operator_profiles(root):
    """Synthetic private inputs exercise the shipped case without binary assets or hosts."""
    home = root/'operator-home'
    paths = {}
    environment = yaml.safe_load((ROOT/'configs/profiles/environment/local-qemu-cpupin.yaml')
                                 .read_text())
    environment['provider']['config'].update(base_path=str(root/'runtime'), guest_release='22.04',
                                              delete_on_exit=True)
    software = yaml.safe_load((ROOT/'configs/profiles/software/kubecontrol.yaml').read_text())
    options = test_kubecontrol_inputs.KubecontrolInputTests().options()
    software['software']['modules'][0]['config'].update(options)
    for name, document in (('environment', environment), ('software', software)):
        path = home/'.continuum/configs/profiles'/name/'columbo-r03-local.yaml'
        path.parent.mkdir(parents=True)
        path.write_text(yaml.safe_dump(document), encoding='utf-8')
        paths[name] = path
    return home, paths


def run_fixture(root):
    directory = root/TOKEN
    (directory/'benchmark').mkdir(parents=True)
    controller = SimpleNamespace(vm_id=1, name='controller_user', ip='192.0.2.1')
    worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
    image = SimpleNamespace(immutable_ref=REF,
                            identity=SimpleNamespace(config_digest=PIN['config_digest']))
    return runtime._Run(directory, SimpleNamespace(), SimpleNamespace(), controller, worker,
                        {'worker': (SimpleNamespace(), image)}, {}, SimpleNamespace())


def pod_fixture():
    return {'metadata': {'name': 'empty-pod', 'uid': POD, 'labels': {'owned': 'yes'},
                         'ownerReferences': [{'kind': 'Job', 'uid': UID, 'controller': True}]},
            'spec': {'nodeName': 'worker', 'containers': [{'name': 'empty', 'image': REF}]},
            'status': {'containerStatuses': [{'name': 'empty', 'restartCount': 0,
                                              'containerID': 'containerd://'+CID}]}}


class EmptyRuntimeTests(unittest.TestCase):
    def test_shipped_case_resolves_actual_private_profiles_lock_and_trusted_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            home, profiles = operator_profiles(Path(temporary))
            with patch.object(yaml_io.Path, 'home', return_value=home):
                scope = prepare_lock(resolve_experiment(CASE))
            admitted = load_benchmark_runtime(scope, repo_root=ROOT)
            self.assertEqual(admitted.procedure_id, 'empty')
            self.assertEqual({source.path for source in scope.experiment.sources},
                             {CASE, *profiles.values()})
            self.assertEqual(scope.experiment.run.targets,
                             ('infrastructure', 'software', 'benchmark'))
            self.assertEqual([(vm.spec.cores, vm.spec.memory_gb)
                              for vm in scope.experiment.infrastructure.resources], [(8, 32)]*2)
            self.assertEqual(dict(scope.experiment.benchmark.config['image_pins']['worker']), PIN)
            self.assertEqual(scope.experiment.provider.config['guest_release'], '22.04')
            self.assertTrue(scope.experiment.provider.config['delete_on_exit'])
            images = scope.plan.phases[-2].images
            self.assertEqual(len(images), 9)
            self.assertEqual({d.role for d in images if d.source_ref.startswith('oci-archive:')},
                             {'kube-apiserver', 'kube-controller-manager',
                              'kube-scheduler', 'kube-proxy'})
            lock = json.loads(scope.serialized)
            self.assertIn(str(profiles['software']), json.dumps(lock))
        catalog = json.loads((ROOT/'projects/columbo/cases.json').read_bytes())
        pin = catalog['configuration_pins']['structured_configuration']
        self.assertEqual(pin, {'bytes': CASE.stat().st_size,
                               'sha256': hashlib.sha256(CASE.read_bytes()).hexdigest()})
        self.assertEqual(catalog['configuration_pins']['legacy_configuration'], {
            'bytes': 445,
            'sha256': '1a734f22934af2f9682acfb67846b7f3c9546dc12b795fb8dad81c79727fbf1c'})
        self.assertEqual(catalog['configuration_pins']['historical_structured_configuration'][
            'sha256'], '45a26297e9efe621aa63c9d949a24993b7ba5a727fdae7a8b873c9573a6939e6')
        self.assertFalse(catalog['runtime_ready'])

    def test_shipped_case_refuses_missing_private_profiles_or_mandatory_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, profiles = operator_profiles(root)
            with patch.object(yaml_io.Path, 'home', return_value=root/'missing-home'), \
                    self.assertRaises(FileNotFoundError):
                resolve_experiment(CASE)
            source = profiles['software'].read_text()
            for key in ('node_artifact', 'image_pins'):
                document = yaml.safe_load(source)
                del document['software']['modules'][0]['config'][key]
                profiles['software'].write_text(yaml.safe_dump(document))
                with patch.object(yaml_io.Path, 'home', return_value=home), \
                        self.assertRaisesRegex(ValueError, key):
                    prepare_lock(resolve_experiment(CASE))

    def test_real_closed_yaml_plan_is_pure_and_exact(self):
        with tempfile.TemporaryDirectory() as temporary:
            scope = prepared(Path(temporary))
            with patch.object(Path, 'open', side_effect=AssertionError('unexpected read')):
                runtime.preflight(scope)
                admitted = load_benchmark_runtime(
                    scope, repo_root=Path(__file__).resolve().parents[2])
            self.assertEqual(admitted.procedure_id, 'empty')
            self.assertEqual(scope.plan.phases[-1].images[0].role, 'worker')
            for change in ({'cpu_pin': False}, {'netperf': True}):
                provider = replace(scope.experiment.provider,
                                   config={**scope.experiment.provider.config, **change})
                experiment = replace(scope.experiment, provider=provider)
                with self.assertRaises(ValueError):
                    runtime.planned_scope(experiment, scope.plan)
            software, = scope.experiment.software
            for key, value in (('cache_worker', False), ('kube_deployment', 'pod')):
                experiment = replace(scope.experiment, software=(replace(
                    software, config={**software.config, key: value}),))
                with self.assertRaises(ValueError):
                    runtime.planned_scope(experiment, scope.plan)

    def test_descriptor_refuses_scope_changes_mutable_or_missing_pins(self):
        for change in ({'sleep_time': 1}, {'applications_per_worker': 2}, {'clock_offset': 0},
                       {'image_pins': None}, {'image_pins': {'worker': {
                           **PIN, 'source_ref': 'example.invalid/empty:latest'}}},
                       {'image_pins': {'worker': {**PIN, 'source_ref':
                           'example.invalid/empty@sha256:'+'f'*64}}},
                       {'image_pins': {'worker': {**PIN, 'config_digest': 'sha256:'+'f'*64}}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                descriptor._resolve_options({**descriptor.OPTIONS, 'image_pins': {'worker': PIN},
                                             **change}, Path('test.yaml'), 'config')

    def test_exact_image_content_uses_existing_transport_policy(self):
        source = 'oci-archive:/private/empty.tar@'+PIN['source_ref'].partition('@')[2]
        resolved = descriptor._resolve_options({**descriptor.OPTIONS, 'image_pins': {
            'worker': {**PIN, 'source_ref': source}}}, Path('test.yaml'), 'config')
        self.assertEqual(resolved['image_pins']['worker']['source_ref'], source)

    def test_instrumented_images_bind_the_actual_software_phase(self):
        with tempfile.TemporaryDirectory() as temporary:
            scope = prepared(Path(temporary))
        phase = scope.plan.phases[-2]
        selection, = scope.experiment.software
        authority = '127.0.0.1:15300'
        staged = [SimpleNamespace(local_name=d.local_name, bindings=((d.owner, d.role),),
            immutable_ref=(authority+'/'+d.local_name.partition(':')[0]
                           +'@'+d.source_manifest_digest),
            identity=SimpleNamespace(manifest_digest=d.source_manifest_digest,
                                     config_digest=d.expected_config_digest,
                                     platform='linux/amd64'))
            for d in phase.images if d.role.removeprefix('kube-') in runtime._ROLES]
        forwards = SimpleNamespace(registry=SimpleNamespace(guest_authority=authority))
        actual = runtime.software_images(phase, selection, staged, forwards)
        self.assertEqual(set(actual), set(runtime._ROLES))
        staged[0].identity.config_digest = 'sha256:'+'f'*64
        with self.assertRaises(ValueError):
            runtime.software_images(phase, selection, staged, forwards)

    def test_actual_journal_collection_requires_retained_native_cursor(self):
        for cursor in ('cursor', 'vacuumed'):
            with self.subTest(cursor=cursor), tempfile.TemporaryDirectory() as temporary:
                run = run_fixture(Path(temporary))
                run.cursor = 'cursor'
                run.components['kubelet'] = {'pid': 123}
                run.processes['kubelet'] = {'boot_id': 'boot'}
                run.artifact = SimpleNamespace(member_hashes={'kubelet': 'a'*64})
                run.nodes[2] = {'metadata': {'uid': UID},
                                'status': {'nodeInfo': {'bootID': 'boot'}}}
                raw = (json.dumps({'__CURSOR': cursor})+'\n'+json.dumps({
                    '_BOOT_ID': 'boot', '_PID': '123', 'MESSAGE': 'exact observed message'})+'\n')
                def command(*_args, run=run, raw=raw, **kwargs):
                    return run.save(kwargs['receipt'], raw.encode())
                with patch.object(run, 'command', side_effect=command), \
                        patch.object(run, 'process'):
                    if cursor == 'cursor':
                        run.collect_kubelet()
                        self.assertEqual((run.root/'kubelet.log').read_bytes(),
                                         b'exact observed message\n')
                        self.assertEqual(run.streams['kubelet']['projection']['native_sha256'],
                                         trace.analysis.sha(raw.encode()))
                    else:
                        with self.assertRaisesRegex(ValueError, 'boundary'):
                            run.collect_kubelet()
                self.assertEqual((run.root/'kubelet.journal.jsonl').read_text(), raw)

    def test_job_is_scheduled_and_readback_allows_only_api_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            record = run.expected_job
            spec = record['spec']['template']['spec']
            self.assertNotIn('nodeName', spec)
            self.assertEqual(spec['containers'][0]['resources'], {
                'requests': {'cpu': '50m', 'memory': '500Mi'}})
            self.assertEqual(spec['containers'][0]['imagePullPolicy'], 'Never')
            self.assertEqual(spec['affinity']['nodeAffinity'][
                'requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms'][0][
                    'matchFields'][0]['values'], ['worker'])
            record['metadata']['uid'] = UID
            spec['containers'][0]['terminationMessagePath'] = '/dev/termination-log'
            run.check_job(record)
            for field, value in (('nodeName', 'worker'), ('initContainers', [{}])):
                changed = deepcopy(record)
                changed['spec']['template']['spec'][field] = value
                with self.assertRaises(ValueError):
                    run.check_job(changed)

    def test_pod_and_cri_binding_reject_stale_restart_sandbox_or_attempt(self):
        pod = pod_fixture()
        self.assertEqual(runtime.owned_pod(pod, UID, {'owned': 'yes'}, 'worker', REF), CID)
        record = {'status': {'id': CID, 'metadata': {'name': 'empty', 'attempt': 0},
                            'labels': {'io.kubernetes.pod.uid': POD}, 'imageRef': REF,
                            'logPath': f'/var/log/pods/default_empty-pod_{POD}/empty/0.log'},
                  'info': {'sandboxID': SID}}
        sandbox = {'status': {'id': SID, 'metadata': {'uid': POD, 'name': 'empty-pod',
                                                     'namespace': 'default', 'attempt': 0}}}
        current = runtime.cri_identity(record, sandbox, pod, CID, REF, PIN['config_digest'])
        self.assertEqual(current['sandbox_id'], SID)
        for kind in ('owner', 'restart', 'attempt', 'sandbox'):
            p, r, s = deepcopy(pod), deepcopy(record), deepcopy(sandbox)
            if kind == 'owner':
                p['metadata']['ownerReferences'][0]['uid'] = POD
            elif kind == 'restart':
                p['status']['containerStatuses'][0]['restartCount'] = 1
            elif kind == 'attempt':
                r['status']['metadata']['attempt'] = 1
            else:
                s['status']['metadata']['uid'] = UID
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                runtime.owned_pod(p, UID, {'owned': 'yes'}, 'worker', REF)
                runtime.cri_identity(r, s, p, CID, REF, PIN['config_digest'])

    def test_actual_execute_waits_for_pending_running_and_succeeded_transport_states(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.nodes[1] = {'status': {'nodeInfo': {'bootID': 'boot'}}}
            pending = pod_fixture()
            pending['metadata']['labels'] = run.labels
            pending['status'] = {'phase': 'Pending', 'containerStatuses': [{
                'name': 'empty', 'restartCount': 0, 'containerID': '',
                'state': {'waiting': {'reason': 'ContainerCreating'}}}]}
            running = deepcopy(pending)
            running['status'].update(phase='Running', containerStatuses=[{
                'name': 'empty', 'restartCount': 0, 'containerID': 'containerd://'+CID,
                'state': {'running': {'startedAt': '2026-11-16T00:00:00Z'}}}])
            completed = deepcopy(running)
            completed['status'].update(phase='Succeeded')
            completed['status']['containerStatuses'][0]['state'] = {'terminated': {'exitCode': 0}}
            observations = iter([[], [pending], [running], [completed]])
            queries, bound = [], []
            applied = run.expected_job
            applied['metadata']['uid'] = UID
            finished = {**applied, 'status': {'succeeded': 1}}
            job_reads = iter([b'', json.dumps(finished).encode()])
            def transport(_guest, args, **_kwargs):
                queries.append(args)
                if args[:2] == ('python3', '-c'):
                    return json.dumps({'wall_ns': 1000000000, 'boot_id': 'boot'}).encode()+b'\n'+(
                        json.dumps(applied).encode())
                if args[3:5] == ('get', 'job'):
                    return next(job_reads)
                if args[3:5] == ('get', 'pods'):
                    return json.dumps({'items': next(observations)}).encode()
                raise AssertionError('unexpected native command '+repr(args))
            def bind(cid):
                bound.append(cid)
                run.app = {'cid': cid}
            with patch.object(run, 'command', side_effect=transport), \
                    patch.object(run, 'bind_application', side_effect=bind), \
                    patch.object(runtime.time, 'sleep'):
                run.execute()
            self.assertEqual(bound, [CID])
            self.assertEqual(run.pod['metadata']['uid'], POD)
            self.assertEqual(len(queries), 7)
            self.assertTrue((run.root/'job.completed.json').is_file())
            for change in ('ImagePullBackOff', 'CreateContainerConfigError'):
                invalid = deepcopy(pending)
                invalid['status']['containerStatuses'][0]['state']['waiting']['reason'] = change
                with self.assertRaises(ValueError):
                    runtime.owned_pod(invalid, UID, run.labels, 'worker', REF, allow_pending=True)

    def test_native_kubectl_stderr_policy_is_scoped_and_retains_complete_pairs(self):
        stderr = (
            b'I1116 12:00:00.123456       123 kubectl.go:32] '
            b'%!s(int64=1794826800123456789) [CONTINUUM] 0400\n'
            b'I1116 12:00:00.123457       123 kubectl.go:38] '
            b'%!s(int64=1794826800123456790) [CONTINUUM] 0402\n')
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.deployment = SimpleNamespace(known_hosts=Path(temporary)/'known_hosts',
                                             ssh_key=Path(temporary)/'id')
            for args in (('/usr/bin/kubectl', 'get', 'pods'), ('python3', '-c', runtime._APPLY)):
                with patch.object(runtime.execution, 'capture', return_value=(0, b'{}', stderr)):
                    self.assertEqual(run.command(run.controller, args), b'{}')
                name = f'command.{run.command_index:04d}'
                self.assertEqual((run.root/(name+'.stderr')).read_bytes(), stderr)
            for status, args, error in (
                    (1, ('/usr/bin/kubectl', 'get', 'pods'), stderr),
                    (0, ('true',), stderr),
                    (0, ('/usr/bin/kubectl', 'get', 'pods'), stderr+b'unknown warning\n')):
                with patch.object(runtime.execution, 'capture',
                                  return_value=(status, b'{}', error)), \
                        self.assertRaises(ValueError):
                    run.command(run.controller, args)
                name = f'command.{run.command_index:04d}'
                self.assertEqual((run.root/(name+'.stderr')).read_bytes(), error)
            with patch.object(runtime.kubecontrol, 'accept_kubectl_trace_stderr',
                              side_effect=AssertionError('nonzero must remain primary')), \
                    patch.object(runtime.execution, 'capture', return_value=(1, b'{}', stderr)), \
                    self.assertRaisesRegex(ValueError, 'exited 1'):
                run.command(run.controller, ('/usr/bin/kubectl', 'get', 'pods'))

    def test_each_collection_is_attempted_before_cleanup_even_on_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.cursor, run.app = 'cursor', {'cid': CID}
            events = []
            with patch.object(run, 'ready_nodes', side_effect=ValueError('node changed')), \
                    patch.object(run, 'control_plane',
                                 side_effect=lambda *args: events.append(args)), \
                    patch.object(run, 'collect_kubelet', side_effect=ValueError('journal lost')), \
                    patch.object(run, 'collect_application',
                                 side_effect=lambda: events.append('app')):
                errors = run.collect()
            self.assertEqual(len(errors), 2)
            self.assertEqual(len(events), 5)
            self.assertTrue((run.root/'collection.json').is_file())

    def test_cleanup_uses_uid_precondition_and_refuses_foreign_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = run_fixture(Path(temporary))
            run.attempted, run.job_uid = True, UID
            record = run.expected_job
            record['metadata']['uid'] = UID
            calls = []
            with patch.object(run, 'get_job', side_effect=[record, None]), \
                    patch.object(run, 'pods', return_value=[]), \
                    patch.object(run, 'kube', side_effect=lambda *a, **k: calls.append((a, k))):
                run.cleanup()
            self.assertEqual(json.loads(calls[0][1]['payload'])['preconditions'], {'uid': UID})
            replacement = deepcopy(record)
            replacement['metadata']['uid'] = POD
            with self.assertRaises(ValueError):
                run.check_job(replacement)

    def test_clock_held_lifecycle_preserves_primary_and_collects_before_cleanup(self):
        for failure in (None, 'probe failure'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                scope = prepared(root)
                directory = root/TOKEN
                directory.mkdir()
                events = []
                fake = SimpleNamespace(artifacts={}, observed_images=[], placements=[],
                                       controller=SimpleNamespace(vm_id=1),
                                       worker=SimpleNamespace(vm_id=2))
                fake.prepare = lambda events=events: events.append('prepare')
                # Bind this synchronous test iteration's mutable observation list.
                # pylint: disable-next=dangerous-default-value
                def execute(events=events, failure=failure):
                    events.append('execute')
                    if failure:
                        raise RuntimeError(failure)
                fake.execute = execute
                fake.collect = lambda events=events: events.append('collect') or []
                fake.annotate = lambda events=events: events.append('annotate') or {
                    'analysis_complete': False, 'events': [1]*9,
                    'timings': [{'column': column, 'offset_seconds': None}
                                for _code, column, _component in trace.analysis.FIELDS],
                    'holds': ['no clock evidence']}
                fake.cleanup = lambda events=events: events.append('cleanup')
                fake.save = lambda *_args: None
                staged = SimpleNamespace()
                images = {'worker': (scope.plan.phases[-1].images[0], staged)}
                guests = {1: SimpleNamespace(), 2: SimpleNamespace()}
                with patch.object(runtime.shared, '_bound_images', return_value=(guests, images)), \
                        patch.object(runtime, 'software_images', return_value={}), \
                        patch.object(runtime, 'verify_node_artifact', return_value=SimpleNamespace(
                            source={'patch_sha256': trace.PATCH_SHA256})), \
                        patch.object(runtime, '_Run', return_value=fake), \
                        self.assertRaises(BenchmarkFailure) as caught:
                    runtime.run_benchmark(scope.experiment, scope.plan, SimpleNamespace(), None,
                                          (), SimpleNamespace(), directory)
                self.assertEqual(events, ['prepare', 'execute', 'collect', 'annotate', 'cleanup'])
                self.assertEqual(caught.exception.evidence.cleanup, 'succeeded')
                self.assertEqual(caught.exception.evidence.metrics, {})
                if failure:
                    self.assertEqual(caught.exception.evidence.detail, failure)
                else:
                    self.assertEqual(caught.exception.evidence.status, 'missing_required_data')
                    self.assertIn('clock', caught.exception.evidence.detail)
