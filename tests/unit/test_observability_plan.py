"""Offline tests for the retained controller-scoped observability add-on."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_experiment import CapabilityBinding, ModuleIdentity
from resource_manager.owned_plan import build_plan
from infrastructure.ansible import AnsibleRunner
from modules.runtime_dispatch import load_software_runtimes
from modules.software.observability import runtime_assets
from modules.software.kubernetes.runtime_assets import FLANNEL_MANIFEST_SHA256
from tests.unit.test_owned_plan import pilot_pin_fixture

_ROOT = Path(__file__).resolve().parents[2]
_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml"
_PROFILE = _ROOT / "configs/profiles/software/k8s-observability-endpoint-runtime.yaml"


class ObservabilityPlanTests(unittest.TestCase):
    """Verify opt-in capability binding and the exact authorized VM."""

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "experiment.yaml"
        self.profile_path = self.path.with_name("software.yaml")
        self.source = yaml.safe_load(_CASE.read_bytes())
        self.profile = yaml.safe_load(_PROFILE.read_bytes())
        self.source["use"]["software"] = str(self.profile_path)

    def resolve_fixture(self):
        self.path.write_text(yaml.safe_dump(self.source), encoding="utf-8")
        self.profile_path.write_text(yaml.safe_dump(self.profile), encoding="utf-8")
        return resolve_experiment(self.path)

    def test_retained_case_owns_observability_only_on_the_controller(self):
        experiment = resolve_experiment(_CASE)
        self.assertEqual(experiment.run.targets, ("infrastructure", "software"))
        self.assertIsNone(experiment.benchmark)
        self.assertTrue(experiment.infrastructure.network.emulation)
        self.assertEqual(experiment.infrastructure.network.wireless_preset, "4g")
        self.assertEqual(
            [(vm.vm_id, vm.tier) for vm in experiment.infrastructure.resources],
            [(1, "cloud"), (2, "cloud"), (3, "endpoint"), (4, "endpoint")],
        )
        kind = ModuleKind.SOFTWARE
        owner = ModuleIdentity(kind, "observability-main")
        self.assertEqual(
            experiment.capability_bindings,
            (CapabilityBinding(
                owner, "capability.observability_host", (ModuleIdentity(kind, "k8s-main"),)
            ),),
        )

        actions = build_plan(experiment).phases[1].actions
        owners = [entry.owner.id for entry in actions]
        self.assertLess(owners.index("k8s-main"), owners.index("observability-main"))
        observability, = (entry for entry in actions if entry.owner == owner)
        self.assertEqual(observability.owner_type, "observability")
        self.assertEqual(
            observability.action.playbook, "playbooks/resource_manager/k8s_observability.yml"
        )
        self.assertEqual(observability.action.vm_ids, (1,))

    def test_retained_stack_declares_every_operand_and_daemonset_image(self):
        experiment = resolve_experiment(_CASE)
        images = tuple(image for image in build_plan(experiment).phases[1].images
                       if image.owner == "software.module:observability-main")
        self.assertEqual(len(images), 11)
        self.assertEqual({image.role for image in images}, {
            "grafana", "configmap-reload", "kube-rbac-proxy", "prometheus-config-reloader",
            "prometheus-operator", "alertmanager", "blackbox-exporter", "node-exporter",
            "prometheus", "kube-state-metrics", "prometheus-adapter",
        })
        for image in images:
            self.assertEqual(image.target_vm_ids,
                             (1, 2) if image.role in {"node-exporter", "kube-rbac-proxy"}
                             else (2,))
            self.assertEqual(image.platform, "linux/amd64")
            self.assertTrue(image.source_digest.startswith("sha256:"))
            self.assertTrue(image.expected_config_digest.startswith("sha256:"))

    def test_missing_host_capability_fails_during_resolution(self):
        self.profile["software"]["modules"].pop(0)
        with self.assertRaisesRegex(ValueError, "observability-main.*capability.observability_host"):
            self.resolve_fixture()

    def test_worker_only_assignment_cannot_inherit_the_controller(self):
        clusters = self.source["infrastructure"]["clusters"]
        cloud = clusters[0]
        cloud["resources"]["vms"]["count"] = 1
        worker = deepcopy(cloud)
        worker["id"] = "cloud-2"
        clusters.insert(1, worker)
        kubernetes, _endpoint, observability = self.profile["software"]["modules"]
        kubernetes["assign_to"] = {"match": {"tier": "cloud"}}
        observability["assign_to"] = {"match": {"cluster": "cloud-2"}}

        experiment = self.resolve_fixture()
        self.assertEqual(experiment.software[-1].assigned_vm_ids, (2,))
        self.assertEqual(experiment.capability_bindings[0].providers[0].id, "k8s-main")
        with self.assertRaisesRegex(ValueError, "observability-main.*exactly one assigned controller"):
            build_plan(experiment)

    def test_ordinary_kubernetes_profile_does_not_inject_observability(self):
        self.profile["software"]["modules"].pop()
        experiment = self.resolve_fixture()
        actions = build_plan(experiment).phases[1].actions
        self.assertEqual([entry.owner_type for entry in actions], ["kubernetes", "endpoint_runtime"])
        self.assertEqual(experiment.capability_bindings, ())

    def test_duplicate_whole_cluster_instances_fail_pure_installed_runtime_admission(self):
        pins, _benchmark = pilot_pin_fixture()
        self.profile["software"]["modules"][0]["config"].update(
            image_pins=pins, flannel_manifest_sha256=FLANNEL_MANIFEST_SHA256,
        )
        duplicate = deepcopy(self.profile["software"]["modules"][-1])
        duplicate["id"] = "observability-second"
        self.profile["software"]["modules"].append(duplicate)
        experiment = self.resolve_fixture()
        plan = build_plan(experiment)
        self.assertEqual(len([image for image in plan.phases[1].images
                              if image.owner.startswith("software.module:observability-")]), 22)
        with (
            mock.patch.object(runtime_assets, "fetch_source") as source,
            mock.patch.object(AnsibleRunner, "run_command") as command,
            mock.patch.object(AnsibleRunner, "run_scoped_playbook") as playbook,
            self.assertRaisesRegex(
                ValueError,
                "observability-main.*observability-second.*software:k8s-main",
            ),
        ):
            load_software_runtimes(experiment, plan, repo_root=_ROOT)
        source.assert_not_called()
        command.assert_not_called()
        playbook.assert_not_called()
