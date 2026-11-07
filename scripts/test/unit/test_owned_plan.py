"""Offline verification of owned action planning."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleKind,
    discover_modules,
)
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_experiment import CapabilityBinding, ModuleIdentity
from resource_manager.owned_plan import ModuleInvocation, PlaybookAction, build_plan, plan_snapshot


_ROOT = Path(__file__).resolve().parents[3]
_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"


class OwnedPlanTests(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "experiment.yaml"
            source = yaml.safe_load(_CASE.read_bytes())
            source["benchmark"] = source["benchmark"]["pipeline"][0]
            source["benchmark"]["assign_to"]["match"]["role"] = "worker"
            source["run"]["targets"] = ["infrastructure", "software", "benchmark"]
            path.write_text(yaml.safe_dump(source), encoding="utf-8")
            self.experiment = resolve_experiment(path)
        self.k8s, self.endpoint = self.experiment.software

    def test_first_slice_has_owned_and_scoped_actions(self):
        plan = build_plan(self.experiment)
        self.assertEqual(plan.targets, ("infrastructure", "software", "benchmark"))
        infrastructure, software, benchmark = plan.phases
        self.assertEqual(infrastructure.actions[0].owner.id, "qemu")
        self.assertEqual(infrastructure.actions[0].action.vm_ids, (1, 2, 3, 4))
        self.assertEqual(
            [(item.owner.id, item.action.playbook, item.action.vm_ids)
             for item in software.actions],
            [
                ("k8s-main", "playbooks/resource_manager/k8s_cluster.yml", (1, 2)),
                ("endpoint-runtime", "playbooks/resource_manager/endpoint_install.yml", (3, 4)),
            ],
        )
        self.assertEqual(benchmark.actions[0].owner.id, "classify-images")
        self.assertEqual(benchmark.actions[0].action.vm_ids, (2, 3, 4))

    def test_software_intent_survives_infrastructure_only_preparation(self):
        run = replace(self.experiment.run, targets=("infrastructure",), prepare_for_resume=True)
        prepare = replace(self.experiment, run=run, benchmark=None, capability_bindings=())
        full = build_plan(self.experiment)
        prepared = build_plan(prepare)
        self.assertEqual(prepared.targets, ("infrastructure",))
        self.assertEqual(prepared.phases[1], full.phases[1])
        self.assertEqual(prepared.phases[2].actions, ())

    def test_requested_empty_software_phase_is_explicit(self):
        run = replace(self.experiment.run, targets=("infrastructure", "software"))
        config = replace(self.experiment, run=run, software=(), benchmark=None,
                         capability_bindings=())
        plan = build_plan(config)
        self.assertEqual(plan.targets, ("infrastructure", "software"))
        self.assertEqual(plan.phases[1].phase, "software")
        self.assertEqual(plan.phases[1].actions, ())

    def test_ready_order_is_orchestrator_first_then_stable_instance_id(self):
        alpha = replace(self.endpoint, id="alpha")
        config = replace(self.experiment, software=(self.endpoint, alpha, self.k8s))
        actions = build_plan(config).phases[1].actions
        self.assertEqual([entry.owner.id for entry in actions],
                         ["k8s-main", "alpha", "endpoint-runtime"])
        reordered = replace(config, software=tuple(reversed(config.software)))
        self.assertEqual(plan_snapshot(build_plan(config)), plan_snapshot(build_plan(reordered)))

    def test_reordered_software_recomputes_same_provider_binding_and_plan(self):
        descriptors = dict(discover_modules())
        key = ModuleKind.SOFTWARE, "kubernetes"
        requirement = CapabilityRequirement("capability.endpoint_runtime", "experiment")
        descriptors[key] = replace(descriptors[key], requires=(requirement,))
        profile_path = _ROOT / "configs/profiles/software/k8s-endpoint-runtime.yaml"
        profile = yaml.safe_load(profile_path.read_bytes())
        modules = profile["software"]["modules"]
        modules.append(dict(modules[1], id="alpha"))
        source = yaml.safe_load(_CASE.read_bytes())
        source["benchmark"] = source["benchmark"]["pipeline"][0]
        source["run"]["targets"] = ["infrastructure", "software", "benchmark"]
        with tempfile.TemporaryDirectory() as tmp:
            software = Path(tmp) / "software.yaml"
            experiment = Path(tmp) / "experiment.yaml"
            source["use"]["software"] = str(software)
            experiment.write_text(yaml.safe_dump(source), encoding="utf-8")
            software.write_text(yaml.safe_dump(profile), encoding="utf-8")
            first = resolve_experiment(experiment, descriptors=descriptors)
            modules.reverse()
            software.write_text(yaml.safe_dump(profile), encoding="utf-8")
            second = resolve_experiment(experiment, descriptors=descriptors)
        self.assertEqual(first.capability_bindings, second.capability_bindings)
        self.assertEqual(first.capability_bindings[0].providers[0].id, "alpha")
        self.assertEqual(plan_snapshot(build_plan(first)), plan_snapshot(build_plan(second)))

    def test_dependency_orders_provider_before_orchestrator(self):
        kind = ModuleKind.SOFTWARE
        requirement = CapabilityRequirement("capability.endpoint_runtime", "experiment")
        k8s = replace(self.k8s, descriptor=replace(self.k8s.descriptor, requires=(requirement,)))
        binding = CapabilityBinding(ModuleIdentity(kind, k8s.id), requirement.capability,
                                    (ModuleIdentity(kind, self.endpoint.id),))
        config = replace(self.experiment, software=(k8s, self.endpoint),
                         capability_bindings=self.experiment.capability_bindings + (binding,))
        self.assertEqual(
            [entry.owner.id for entry in build_plan(config).phases[1].actions],
            ["endpoint-runtime", "k8s-main"],
        )

    def test_software_action_cannot_target_vm_outside_assignment(self):
        for invalid in ((3,), (99,), (True,), (1, 1)):
            with self.subTest(targets=invalid):
                descriptor = replace(
                    self.k8s.descriptor,
                    plan_actions=lambda selection, resources, ids=invalid: (
                        PlaybookAction("playbooks/resource_manager/k8s_cluster.yml", ids),
                    ),
                )
                config = replace(self.experiment, software=(
                    replace(self.k8s, descriptor=descriptor), self.endpoint,
                ))
                with self.assertRaisesRegex(ValueError, "VM (target|targets)"):
                    build_plan(config)

    def test_rejects_action_target_absent_from_resolved_topology(self):
        phantom = replace(self.k8s, assigned_vm_ids=(99,))
        config = replace(self.experiment, software=(phantom, self.endpoint))
        with self.assertRaisesRegex(ValueError, "VM targets outside"):
            build_plan(config)

    def test_rejects_playbook_that_escapes_repository_scope(self):
        descriptor = replace(
            self.k8s.descriptor,
            plan_actions=lambda selection, resources: (
                PlaybookAction("playbooks/../outside.yml", selection.assigned_vm_ids),
            ),
        )
        config = replace(self.experiment, software=(
            replace(self.k8s, descriptor=descriptor), self.endpoint,
        ))
        with self.assertRaisesRegex(ValueError, "invalid repository-relative playbook"):
            build_plan(config)

    def test_capability_grant_excludes_provider_vms_outside_participant_match(self):
        endpoint = replace(self.endpoint, assigned_vm_ids=(1, 3, 4))
        benchmark = self.experiment.benchmark
        descriptor = replace(
            benchmark.descriptor,
            plan_actions=lambda selection, resources: (
                ModuleInvocation((1, 2, 3, 4), "capability.endpoint_runtime"),
            ),
        )
        config = replace(self.experiment, software=(self.k8s, endpoint),
                         benchmark=replace(benchmark, descriptor=descriptor))
        with self.assertRaisesRegex(ValueError, "VM targets outside"):
            build_plan(config)

    def test_action_payload_is_frozen_and_snapshot_keeps_full_values(self):
        values = {"nested": [{"x": 1}]}
        descriptor = replace(
            self.k8s.descriptor,
            plan_actions=lambda selection, resources: (
                PlaybookAction("playbooks/resource_manager/k8s_cluster.yml", (2, 1), values),
            ),
        )
        config = replace(self.experiment, software=(
            replace(self.k8s, descriptor=descriptor), self.endpoint,
        ))
        plan = build_plan(config)
        values["nested"][0]["x"] = 10
        action = plan.phases[1].actions[0].action
        with self.assertRaises(TypeError):
            action.extra_vars["nested"][0]["x"] = 11
        snapshot = plan_snapshot(plan)
        self.assertEqual(snapshot, json.loads(json.dumps(snapshot, allow_nan=False)))
        entry = snapshot["phases"][1]["actions"][0]
        self.assertEqual(entry["vm_ids"], [1, 2])
        self.assertEqual(entry["extra_vars"], {"nested": [{"x": 1}]})

    def test_missing_hook_is_rejected_but_explicit_noop_is_valid(self):
        descriptor = replace(self.k8s.descriptor, plan_actions=None)
        config = replace(self.experiment, software=(
            replace(self.k8s, descriptor=descriptor), self.endpoint,
        ))
        with self.assertRaisesRegex(ValueError, "k8s-main.*planning hook"):
            build_plan(config)
        descriptor = replace(descriptor, plan_actions=lambda selection, resources: ())
        config = replace(config, software=(replace(self.k8s, descriptor=descriptor), self.endpoint))
        self.assertEqual(len(build_plan(config).phases[1].actions), 1)

    def test_selected_benchmark_requires_one_invocation(self):
        benchmark = self.experiment.benchmark
        for invocation_count in (0, 2):
            with self.subTest(invocation_count=invocation_count):
                descriptor = replace(
                    benchmark.descriptor,
                    plan_actions=lambda selection, resources, count=invocation_count: (
                        ModuleInvocation(selection.assigned_vm_ids),
                    ) * count,
                )
                config = replace(self.experiment, benchmark=replace(benchmark, descriptor=descriptor))
                with self.assertRaisesRegex(ValueError, "exactly one benchmark invocation"):
                    build_plan(config)

    def test_duplicate_requirement_capability_cannot_create_ambiguous_grant(self):
        descriptor = self.experiment.benchmark.descriptor
        with self.assertRaisesRegex(ValueError, "duplicate requirement"):
            replace(descriptor, requires=descriptor.requires + (
                CapabilityRequirement("capability.endpoint_runtime", "experiment"),
            ))
