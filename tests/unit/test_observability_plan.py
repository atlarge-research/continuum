"""Offline tests for the retained controller-scoped observability add-on."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import yaml

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_experiment import CapabilityBinding, ModuleIdentity
from resource_manager.owned_plan import build_plan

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
