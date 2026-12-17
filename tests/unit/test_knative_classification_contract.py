"""Check finite Knative classification plans and immutable HTTP workload identities."""

from pathlib import Path
from dataclasses import replace
import tempfile
from types import SimpleNamespace
import unittest

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.descriptor_discovery import ModuleKind
from tests.unit.workload_fixtures import pilot_pin_fixture
from tests.unit.test_knative_assets import fixture as knative_fixture

from modules.benchmarks.knative_image_classification import contract
from modules.benchmarks.knative_image_classification.descriptor import DESCRIPTOR


def options():
    """Use synthetic image pins and the first bounded workload's explicit resources."""
    return {"count": 150, "frequency_hz": 5, "timeout_seconds": 300, "threads": 1,
            "min_scale": 1, "max_scale": 1,
            "application_worker_cpu": 1.0, "application_worker_memory": 1.0,
            "application_endpoint_cpu": .5, "application_endpoint_memory": .5,
            "image_pins": {role: {"source_ref": "docker.io/example/" + role + "@sha256:"
                                  + str(index) * 64, "config_digest": "sha256:" + "a" * 64}
                           for index, role in enumerate(("function", "publisher"), 1)}}


def prepared_case(*, endpoints=1, workers=1, procedure=contract.PROCEDURE, config=None):
    """Resolve actual YAML modules/capabilities without host or image operations."""
    cloud = {"assign_to": {"match": {"tier": "cloud"}}}
    software = {"schema_version": 1, "kind": "ContinuumSoftware", "software": {"modules": [
        {"id": "cluster", "type": "kubernetes", **cloud, "config": {
            "kube_version": "v1.35.0", "cache_worker": False,
            "image_pins": pilot_pin_fixture()[0]}},
        {"id": "serving", "type": "knative", **cloud,
         "config": {"image_pins": knative_fixture()[2]}},
        {"id": "endpoints", "type": "endpoint_runtime",
         "assign_to": {"match": {"tier": "endpoint"}}, "config": {}},
    ]}}
    environment = {"schema_version": 1, "kind": "ContinuumEnvironment", "provider": {
        "name": "qemu", "config": {"base_path": "/tmp/continuum-knative-unit",
                                   "guest_release": "22.04"}}}
    experiment = {"schema_version": 1, "kind": "ContinuumExperiment",
        "use": {"environment": "./environment.yaml", "software": "./software.yaml"},
        "run": {"targets": ["infrastructure", "software", "benchmark"],
                "registry_refresh": "missing"},
        "infrastructure": {"clusters": [{"id": tier, "tier": tier, "resources": {"vms": {
            "count": count, "spec": {"cores": cores, "memory_gb": memory, "cpu_quota": 1.0}}}}
            for tier, count, cores, memory in (
                ("cloud", workers + 1, 4, 8), ("endpoint", endpoints, 1, 1))],
            "network": {"emulation": False, "wireless_preset": "4g", "overrides": {}}},
        "benchmark": {"id": "classify", "type": procedure, **cloud,
                      "config": options() if config is None else config}}
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for name, document in (("experiment", experiment), ("environment", environment),
                               ("software", software)):
            (root / (name + ".yaml")).write_text(yaml.safe_dump(document))
        return prepare_lock(resolve_experiment(root / "experiment.yaml"))


class KnativeClassificationContractTests(unittest.TestCase):
    """No object rendering can silently expand guest, route or load authority."""

    def setUp(self):
        self.config = DESCRIPTOR.resolve_options(options(), Path("case.yaml"), "benchmark.config")
        self.selection = SimpleNamespace(id="classify", assigned_vm_ids=(1, 2), config=self.config)
        self.resources = tuple(SimpleNamespace(vm_id=vm_id, tier=tier, tags=tags)
                               for vm_id, tier, tags in (
                                   (1, "cloud", {"role": "controller"}),
                                   (2, "cloud", {"role": "worker"}), (3, "endpoint", {})))

    def test_plan_preserves_controller_resolution_worker_execution_and_endpoint_scope(self):
        """Function registry resolution includes the controller without placing inference there."""
        action, = DESCRIPTOR.plan_actions(self.selection, self.resources)
        self.assertEqual(action.vm_ids, (1, 2, 3))
        self.assertEqual(action.participant_capability, "capability.endpoint_runtime")
        images = DESCRIPTOR.plan_images(self.selection, "benchmark.stage:classify",
                                        self.resources, (SimpleNamespace(action=action),))
        self.assertEqual([(image.role, image.target_vm_ids) for image in images],
                         [("function", (1, 2)), ("publisher", (3,))])

    def test_options_reject_unbounded_load_changed_protocol_and_incomplete_pins(self):
        """Config errors must fail without acquiring images or creating guests."""
        for updates in ({"count": True}, {"count": 10001}, {"frequency_hz": float("nan")},
                        {"frequency_hz": 0}, {"timeout_seconds": 3601}, {"threads": 0},
                        {"count": 150, "frequency_hz": .1, "timeout_seconds": 30},
                        {"min_scale": 0}, {"min_scale": 2, "max_scale": 1},
                        {"image_pins": {}}, {"arbitrary_argv": ["sh"]}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                DESCRIPTOR.resolve_options({**options(), **updates}, Path("case.yaml"),
                                           "benchmark.config")

    def test_incomplete_cloud_assignment_or_missing_endpoint_is_rejected(self):
        """A selected provider and actual endpoint participants are both necessary."""
        for resources in (self.resources[:2], self.resources[1:],
                          self.resources + (self.resources[0],)):
            with self.subTest(resources=resources), self.assertRaises(ValueError):
                DESCRIPTOR.plan_actions(self.selection, resources)

    def test_service_has_fixed_concurrency_resources_and_worker_only_affinity(self):
        """The Service preserves image entrypoint assets while explicitly selecting threads."""
        reference = "127.0.0.1:5000/function@sha256:" + "1" * 64
        result = contract.service_manifest("continuum-" + "a" * 32, "a" * 32,
                                            ("worker-a",), reference, self.config)
        pod = result["spec"]["template"]["spec"]
        self.assertEqual(pod["containerConcurrency"], 1)
        container, = pod["containers"]
        self.assertEqual(container["image"], reference)
        self.assertEqual(container["args"], ["--threads", "1"])
        self.assertNotIn("command", container)
        self.assertEqual(container["resources"]["limits"],
                         container["resources"]["requests"])
        self.assertEqual(pod["affinity"]["nodeAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0][
                "matchExpressions"][0]["values"], ["worker-a"])
        annotations = result["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(annotations["autoscaling.knative.dev/min-scale"], "1")
        self.assertEqual(annotations["autoscaling.knative.dev/max-scale"], "1")
        self.assertEqual(annotations["autoscaling.knative.dev/class"],
                         "kpa.autoscaling.knative.dev")
        self.assertEqual(annotations["autoscaling.knative.dev/metric"], "concurrency")
        self.assertEqual(annotations[
            "queue.sidecar.serving.knative.dev/cpu-resource-request"], "100m")

    def test_route_hostname_cannot_choose_the_socket_destination(self):
        """Only a plain ready Service hostname is admitted as the ingress Host header."""
        self.assertEqual(contract.route_host("http://classify.scope.example.com"),
                         "classify.scope.example.com")
        for value in ("https://classify.example", "http://user@classify.example",
                      "http://classify.example:1234", "http://classify.example/other",
                      "http://classify.example?x=1", "http://classify.example/#x",
                      "http://classify.example\r\nInjected:x",
                      "http://classify.scope.svc.cluster.local"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                contract.route_host(value)

    def test_real_resolved_plan_binds_both_provider_levels_and_all_image_obligations(self):
        """Normal YAML resolution must yield the same scoped actions before effects."""
        prepared = prepared_case()
        scope = contract.planned_scope(prepared.experiment, prepared.plan)
        self.assertEqual(scope.controller_id, 1)
        self.assertEqual(scope.worker_ids, (2,))
        self.assertEqual(scope.endpoint_ids, (3,))
        self.assertEqual(scope.queue.owner, "software.module:serving")
        self.assertEqual(scope.pause.owner, "software.module:cluster")

    def test_wrong_bound_provider_or_incomplete_plan_cannot_acquire_runtime_authority(self):
        """Capability labels alone cannot substitute a provider, action or pinned image."""
        prepared = prepared_case()
        owner = ModuleIdentity(ModuleKind.BENCHMARK, "classify")
        bindings = tuple(replace(binding, providers=(ModuleIdentity(ModuleKind.SOFTWARE,
                         "endpoints"),)) if binding.consumer == owner
                         and binding.capability == contract.CAPABILITY else binding
                         for binding in prepared.experiment.capability_bindings)
        with self.assertRaises(ValueError):
            contract.planned_scope(replace(prepared.experiment, capability_bindings=bindings),
                                   prepared.plan)
        phase = prepared.plan.phases[-1]
        wrong = replace(phase, images=phase.images[:1])
        with self.assertRaises(ValueError):
            contract.planned_scope(prepared.experiment, replace(
                prepared.plan, phases=prepared.plan.phases[:-1] + (wrong,)))
