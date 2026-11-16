"""Exercise real admission and shared workload contracts for one KubeEdge subscriber."""

# pylint: disable=protected-access

from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest import mock

from input.configuration.resolved_lock import prepare_lock
from modules.benchmarks.image_classification import runtime
from tests.unit import test_kubeedge_runtime as edge_fixture
from tests.unit.test_owned_plan import pilot_pin_fixture
from tests.unit import test_scoped_image_classification as native_fixture
from tests.unit.test_classification_resources import cri_record


class KubeEdgeClassificationTests(unittest.TestCase):
    """Edge placement must retain exact software and workload ownership before effects."""

    def setUp(self):
        self.fixture = edge_fixture.KubeEdgeRuntimeTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.experiment['run']['targets'].append('benchmark')
        self.fixture.experiment['infrastructure']['clusters'].append(
            self.fixture.cluster('endpoint', 1))
        self.fixture.software['software']['modules'].append({
            'id': 'endpoints', 'type': 'endpoint_runtime',
            'assign_to': {'match': {'tier': 'endpoint'}}, 'config': {},
        })
        self.fixture.experiment['benchmark'] = {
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
        return prepare_lock(self.fixture.resolve())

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

    def test_multiple_edges_endpoints_and_mixed_cloud_workers_fail_before_effects(self):
        """Extra workers or participants cannot enter the bounded edge procedure."""
        clusters = self.fixture.experiment['infrastructure']['clusters']
        for index in (1, 2):
            clusters[index]['resources']['vms']['count'] = 2
            with self.subTest(extra=clusters[index]['tier']), self.assertRaises(ValueError):
                runtime.preflight(self.prepared())
            clusters[index]['resources']['vms']['count'] = 1
        clusters.append(dict(self.fixture.cluster('cloud', 1), id='extra-cloud'))
        with self.assertRaises(ValueError):
            runtime.preflight(self.prepared())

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
        with self.assertRaisesRegex(ValueError, 'participants'):
            runtime.preflight(replace(prepared, plan=plan))

    def test_edge_pod_and_cri_binding_preserve_native_placement_and_resources(self):
        """Native edge placement and container resources use the shared identity checks."""
        fixture = native_fixture.ResourceLifecycleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        worker = SimpleNamespace(vm_id=2, name='edge2_matthijs', ip='192.0.2.2',
                                 uuid=native_fixture.UID)
        fixture.scope.worker = worker
        run = fixture.run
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
        receipt = json.loads((fixture.root/'benchmark/subscriber.resources.json').read_bytes())
        self.assertTrue(receipt['runtime_configuration_verified'])

    def test_edge_logs_use_the_existing_measurement_and_bundle_extractor(self):
        """Edge placement retains finite counts, measurements and portable result extraction."""
        fixture = native_fixture.MeasurementArtifactTests()
        self.addCleanup(fixture.doCleanups)
        _directory, evidence, run, failure = fixture.run_fixture(worker_name='edge2_matthijs')
        self.assertIsNone(failure)
        self.assertEqual(evidence.status, 'succeeded')
        self.assertEqual(evidence.counts['subscriber.processed'], 2)
        self.assertEqual(evidence.counts['publisher.3.received'], 2)
        self.assertEqual(run.placements[0]['runtime_node'], 'edge2matthijs')
