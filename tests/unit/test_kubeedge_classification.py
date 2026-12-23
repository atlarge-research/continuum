"""Exercise real admission and shared workload contracts for one KubeEdge subscriber."""

# pylint: disable=protected-access

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from input.configuration.resolved_lock import prepare_lock
from modules.benchmarks.image_classification import distributed_runtime, runtime
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit import test_kubeedge_runtime as edge_fixture
from tests.unit.workload_fixtures import pilot_pin_fixture
from tests.unit import test_scoped_image_classification as native_fixture
from tests.unit.test_classification_resources import cri_record


class KubeEdgeClassificationTests(edge_fixture.KubeEdgeCase):
    """Edge placement must retain exact software and workload ownership before effects."""

    def setUp(self):
        super().setUp()
        self.experiment['run']['targets'].append('benchmark')
        self.experiment['infrastructure']['clusters'].append(self.cluster('endpoint', 1))
        self.software['software']['modules'].append({
            'id': 'endpoints', 'type': 'endpoint_runtime',
            'assign_to': {'match': {'tier': 'endpoint'}}, 'config': {},
        })
        self.experiment['benchmark'] = {
            'id': 'classify', 'type': 'image_classification',
            'assign_to': {'match': {'tier': 'edge', 'role': 'worker'}},
            'config': {
                'frequency': 5, 'duration': 30, 'applications_per_worker': 1,
                'application_worker_cpu': 0.5, 'application_worker_memory': 1.0,
                'application_endpoint_cpu': 0.5, 'application_endpoint_memory': 0.5,
                'image_pins': pilot_pin_fixture()[1],
            },
        }

    def prepared(self):
        """Resolve the actual canonical YAML and compile its owned plan."""
        return prepare_lock(self.resolve())

    def two_edges(self):
        """Resolve the bounded managed two-worker/two-publisher topology."""
        for cluster in self.experiment['infrastructure']['clusters'][1:]:
            cluster['resources']['vms']['count'] = 2
        return self.prepared()

    def test_two_edges_resolve_exact_groups_and_normal_dispatch(self):
        """The real descriptor and trusted runtime select the shared grouped executor."""
        prepared = self.two_edges()
        selected = load_benchmark_runtime(prepared, repo_root=edge_fixture.ROOT)
        _owner, controller, groups, declarations, _options = runtime._planned_groups(
            prepared.experiment, prepared.plan)
        self.assertEqual((controller, groups), (1, ((2, (4,)), (3, (5,)))))
        self.assertEqual(declarations['subscriber'].target_vm_ids, (2, 3))
        self.assertEqual(declarations['publisher'].target_vm_ids, (4, 5))
        software = next(row for row in prepared.plan.phases if row.phase == 'software')
        self.assertEqual(len(software.images), 13)
        self.assertEqual(next(row for row in software.images if row.role == 'mosquitto')
                         .target_vm_ids, (2, 3))
        self.assertTrue(runtime._distributed_intent(prepared.experiment))
        with mock.patch.object(distributed_runtime, 'run_benchmark', return_value='grouped'):
            self.assertEqual(selected.run_benchmark(prepared.experiment, prepared.plan, None, None,
                                                    (), None, Path('unused')), 'grouped')

    def test_ten_edges_admit_only_selected_twenty_or_forty_publisher_groups(self):
        """The two larger study shapes reuse exact contiguous owned group planning."""
        clusters = self.experiment['infrastructure']['clusters']
        clusters[1]['resources']['vms']['count'] = 10
        for endpoints in (20, 40):
            with self.subTest(endpoints=endpoints):
                clusters[2]['resources']['vms']['count'] = endpoints
                prepared = self.prepared()
                runtime.preflight(prepared)
                _owner, controller, groups, images, _options = runtime._planned_groups(
                    prepared.experiment, prepared.plan)
                width = endpoints // 10
                self.assertEqual(controller, 1)
                self.assertEqual(groups, tuple((2 + index, tuple(range(
                    12 + index * width, 12 + (index + 1) * width))) for index in range(10)))
                self.assertEqual(images['subscriber'].target_vm_ids, tuple(range(2, 12)))
                self.assertEqual(images['publisher'].target_vm_ids,
                                 tuple(range(12, 12 + endpoints)))

    def test_two_edges_share_exact_targets_and_cleanup_after_partial_failure(self):
        """Real grouping starts both publishers and cleans both owned worker attempts."""
        prepared = self.two_edges()
        selected = load_benchmark_runtime(prepared, repo_root=edge_fixture.ROOT)
        guests = {vm.vm_id: SimpleNamespace(vm_id=vm.vm_id, name=f'guest{vm.vm_id}_user')
                  for vm in prepared.experiment.infrastructure.resources}
        events, runs = [], []
        def factory(directory, scope, deployment, forwards, token, *, artifact_prefix):
            del directory, deployment, forwards, token
            worker = scope.worker.vm_id
            run = mock.Mock(scope=scope, artifacts={}, images=[], placements=[],
                            artifact_prefix=artifact_prefix)
            for name in ('prepare', 'create_publishers', 'ready', 'start_publishers'):
                getattr(run, name).side_effect = lambda _name=name: events.append((_name, worker))
            run.wait_complete.side_effect = RuntimeError('owned edge failed')
            def collect():
                events.append(('collect', worker))
                if worker == 2:
                    raise RuntimeError('partial edge collection')
                return []
            run.collect.side_effect = collect
            run.cleanup.side_effect = lambda: events.append(('cleanup', worker)) or []
            run.measurement_components.return_value = []
            runs.append(run)
            return run
        directory = self.root/('a'*32)
        directory.mkdir()
        with (mock.patch.object(runtime, '_bound_images', return_value=(guests, {})),
              mock.patch.object(runtime, '_Run', side_effect=factory),
              self.assertRaisesRegex(runtime.BenchmarkFailure, 'owned edge failed') as raised):
            selected.run_benchmark(prepared.experiment, prepared.plan, None, None,
                                   (), None, directory)
        self.assertEqual([(run.scope.worker.vm_id,
                           tuple(guest.vm_id for guest in run.scope.endpoints)) for run in runs],
                         [(2, (4,)), (3, (5,))])
        self.assertEqual([event for event in events if event[0] == 'start_publishers'],
                         [('start_publishers', 2), ('start_publishers', 3)])
        self.assertLess(events.index(('ready', 3)), events.index(('start_publishers', 2)))
        self.assertEqual([event for event in events if event[0] == 'collect'],
                         [('collect', 2), ('collect', 3)])
        self.assertEqual([event for event in events if event[0] == 'cleanup'],
                         [('cleanup', 2), ('cleanup', 3)])
        self.assertEqual(raised.exception.evidence.cleanup, 'succeeded')
        self.assertIn('partial edge collection', '\n'.join(raised.exception.__cause__.__notes__))

    def test_edge_target_uses_shared_single_worker_procedure(self):
        """Resolved edge targets reach the existing non-retrying single-worker Job."""
        prepared = self.prepared()
        runtime.preflight(prepared)
        owner, controller, groups, declarations, options = runtime._planned_groups(
            prepared.experiment, prepared.plan)
        self.assertEqual((owner, controller, groups), ('benchmark.stage:classify', 1, ((2, (3,)),)))
        self.assertEqual(declarations['subscriber'].target_vm_ids, (2,))
        self.assertEqual(declarations['publisher'].target_vm_ids, (3,))
        self.assertFalse(runtime._distributed_intent(prepared.experiment))
        job = runtime._job('classification', {}, 'edge2', 'registry/subscriber@sha256:'+'a'*64,
                           options, 1)
        self.assertEqual(job['spec']['template']['spec']['nodeName'], 'edge2')
        self.assertEqual(job['spec']['backoffLimit'], 0)
        software = next(row for row in prepared.plan.phases if row.phase == 'software')
        self.assertEqual(len(software.images), 13)

    def test_edge_selector_must_cover_workers_across_clusters(self):
        """A benchmark selecting only one of two edge clusters fails at dispatch."""
        clusters = self.experiment['infrastructure']['clusters']
        clusters[2]['resources']['vms']['count'] = 2
        clusters.append(dict(self.cluster('edge', 1), id='edge-2'))
        load_benchmark_runtime(self.prepared(), repo_root=edge_fixture.ROOT)
        self.experiment['benchmark']['assign_to'] = {'match': {'cluster': 'edge'}}
        partial = self.prepared()
        self.assertEqual(partial.experiment.benchmark.assigned_vm_ids, (2,))
        with self.assertRaisesRegex(ValueError, 'all workers'):
            load_benchmark_runtime(partial, repo_root=edge_fixture.ROOT)

    def test_multiple_edges_endpoints_and_mixed_cloud_workers_fail_before_effects(self):
        """Unequal and unreviewed groups cannot enter the bounded edge procedure."""
        clusters = self.experiment['infrastructure']['clusters']
        for edges, endpoints in ((2, 1), (1, 0), (1, 9), (3, 3), (2, 4),
                                 (10, 10), (10, 30), (9, 36), (10, 41)):
            clusters[1]['resources']['vms']['count'] = edges
            clusters[2]['resources']['vms']['count'] = endpoints
            with self.subTest(edges=edges, endpoints=endpoints), self.assertRaises(ValueError):
                runtime.preflight(self.prepared())
        for cluster in clusters[1:]:
            cluster['resources']['vms']['count'] = 1
        clusters.append(dict(self.cluster('cloud', 1), id='extra-cloud'))
        with self.assertRaises(ValueError):
            runtime.preflight(self.prepared())

    def test_two_edge_pods_and_native_containers_cannot_swap_ownership(self):
        """A correct worker label cannot replace the current node, Job UID or Pod UID."""
        for vm_id in (2, 3):
            with self.subTest(worker=vm_id):
                run = native_fixture.resource_run(self)
                worker = SimpleNamespace(vm_id=vm_id, name=f'edge{vm_id}_user',
                                         ip=f'192.0.2.{vm_id}', uuid=native_fixture.UID)
                run.scope.worker = worker
                run.artifact_prefix = f'worker.{vm_id}'
                (run.directory/'benchmark'/run.artifact_prefix).mkdir()
                uid = f'a0000000-0000-0000-0000-{vm_id:012d}'
                other_uid = f'a0000000-0000-0000-0000-{5-vm_id:012d}'
                run.job_uid = uid
                pod = {'metadata': {'name': f'pod-{vm_id}', 'uid': uid, 'labels': run.labels,
                    'ownerReferences': [{'kind': 'Job', 'uid': uid, 'controller': True}]},
                    'spec': {'nodeName': f'edge{vm_id}user', 'containers': [
                        {'name': 'subscriber', 'image': native_fixture.REF}]}}
                self.assertIs(runtime._owned_pod(pod, uid, run.labels,
                              f'edge{vm_id}user', native_fixture.REF), pod)
                with self.assertRaisesRegex(ValueError, 'placement'):
                    runtime._owned_pod(pod, uid, run.labels,
                                       f'edge{5-vm_id}user', native_fixture.REF)
                with self.assertRaisesRegex(ValueError, 'owned Job'):
                    runtime._owned_pod(pod, other_uid, run.labels,
                                       f'edge{vm_id}user', native_fixture.REF)
                run.pod = pod
                cid = f'{vm_id:064x}'
                record = {'status': {'id': cid, 'metadata': {'name': 'subscriber'},
                    'labels': {'io.kubernetes.pod.uid': other_uid},
                    'imageRef': native_fixture.REF,
                    'logPath': f'/var/log/pods/default_pod-{vm_id}_{uid}/subscriber/0.log'}}
                status = {'name': 'subscriber', 'containerID': 'containerd://'+cid,
                          'restartCount': 0}
                with (mock.patch.object(run, 'command', return_value=json.dumps(record).encode())
                      as command, self.assertRaisesRegex(ValueError, 'CRI subscriber identity')):
                    run.check_subscriber(status)
                self.assertIs(command.call_args.args[0], worker)
                self.assertIn('subscriber.inspect.json', run.artifacts)
                self.assertIsNone(run.cri_id)

    def test_foreign_images_assignments_and_endpoint_bindings_are_rejected(self):
        """A matching image count cannot substitute for exact owned obligations."""
        prepared = self.prepared()
        software = next(row for row in prepared.plan.phases if row.phase == 'software')
        variants = (software.images[:-1], tuple(
            replace(image, target_vm_ids=(3,)) if image.role == 'cloudcore' else image
            for image in software.images), tuple(
                replace(image, expected_config_digest='sha256:'+'0'*64)
                if image.role == 'cloudcore' else image for image in software.images))
        for images in variants:
            altered = replace(software, images=images)
            plan = replace(prepared.plan, phases=tuple(
                altered if row.phase == 'software' else row for row in prepared.plan.phases))
            with self.subTest(images=images), self.assertRaises(ValueError):
                runtime.preflight(replace(prepared, plan=plan))
        edge, endpoint = prepared.experiment.software
        for modules in ((replace(edge, assigned_vm_ids=(1,)), endpoint),
                        (edge, replace(endpoint, assigned_vm_ids=(2,)))):
            with self.subTest(modules=modules), self.assertRaises(ValueError):
                runtime.preflight(replace(prepared, experiment=replace(
                    prepared.experiment, software=modules)))

    def test_focal_retained_and_foreign_workload_targets_fail_before_effects(self):
        """The fresh Jammy and exact participant boundaries remain mandatory."""
        prepared = self.prepared()
        experiment = prepared.experiment
        provider = replace(experiment.provider, config={**experiment.provider.config,
                                                       'guest_release': '20.04'})
        for changed in (replace(experiment, provider=provider), replace(
            experiment, run=replace(experiment.run, required_prior_phase='software'))):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                runtime.preflight(replace(prepared, experiment=changed))
        benchmark = next(row for row in prepared.plan.phases if row.phase == 'benchmark')
        changed = replace(benchmark, images=tuple(
            replace(image, target_vm_ids=(1,)) if image.role == 'subscriber' else image
            for image in benchmark.images))
        plan = replace(prepared.plan, phases=tuple(
            changed if row.phase == 'benchmark' else row for row in prepared.plan.phases))
        with self.assertRaisesRegex(ValueError, 'exact Kubernetes worker'):
            runtime.preflight(replace(prepared, plan=plan))

    def test_edge_pod_and_cri_binding_preserve_native_placement_and_resources(self):
        """Native edge placement and container resources use the shared identity checks."""
        run = native_fixture.resource_run(self)
        worker = SimpleNamespace(vm_id=2, name='edge2_matthijs', ip='192.0.2.2',
                                 uuid=native_fixture.UID)
        run.scope.worker = worker
        pod = {
            'metadata': {'name': 'pod-a', 'uid': native_fixture.UID, 'labels': run.labels,
                         'ownerReferences': [{'kind': 'Job', 'uid': run.job_uid,
                                              'controller': True}]},
            'spec': {'nodeName': 'edge2matthijs',
                     'containers': [{'name': 'subscriber', 'image': native_fixture.REF}]},
        }
        with mock.patch.object(run, 'pods', return_value=[pod]):
            self.assertEqual(run.current_pod(), pod)
            pod['spec']['nodeName'] = 'cloudcontrollermatthijs'
            with self.assertRaisesRegex(ValueError, 'placement'):
                run.current_pod()
            pod['spec']['nodeName'] = 'edge2matthijs'
        allocation = runtime.resource_policy.allocations(run.scope.options)['subscriber']
        record = cri_record(allocation)
        record['status'] = {
            'id': 'c'*64, 'metadata': {'name': 'subscriber'},
            'labels': {'io.kubernetes.pod.uid': native_fixture.UID},
            'imageRef': native_fixture.REF,
            'logPath': f'/var/log/pods/default_pod-a_{native_fixture.UID}/subscriber/0.log',
        }
        image = {'status': {'id': native_fixture.CONFIG,
                            'repoDigests': [native_fixture.REF]}}
        status = {'name': 'subscriber', 'containerID': 'containerd://'+'c'*64, 'restartCount': 0}
        with mock.patch.object(run, 'command', side_effect=[
            json.dumps(record).encode(), json.dumps(image).encode(),
        ]) as command:
            run.check_subscriber(status)
        self.assertTrue(all(call.args[0] is worker for call in command.call_args_list))
        self.assertEqual(run.placements[0]['runtime_node'], 'edge2matthijs')
        receipt = json.loads((run.directory/'benchmark/subscriber.resources.json').read_bytes())
        self.assertTrue(receipt['runtime_configuration_verified'])

    def test_edge_logs_use_the_existing_measurement_and_bundle_extractor(self):
        """Edge placement retains finite counts, measurements and portable result extraction."""
        _directory, evidence, run, failure = native_fixture.measurement_run(
            self, worker_name='edge2_matthijs')
        self.assertIsNone(failure)
        self.assertEqual(evidence.status, 'succeeded')
        self.assertEqual(evidence.counts['subscriber.processed'], 2)
        self.assertEqual(evidence.counts['publisher.3.received'], 2)
        self.assertEqual(run.placements[0]['runtime_node'], 'edge2matthijs')
