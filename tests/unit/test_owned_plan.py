"""Offline verification of owned action planning."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import yaml

from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleKind,
    discover_modules,
)
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.image_requirements import ImageDeclaration
from input.configuration.resolved_experiment import CapabilityBinding, ModuleIdentity
from input.configuration.resolved_lock import load_lock, write_lock
from modules.software.kubernetes.runtime_assets import FLANNEL_MANIFEST_SHA256
from resource_manager.owned_plan import ModuleInvocation, PlaybookAction, build_plan, plan_snapshot
from tests.unit.test_oci_image_identity import WASI_CONFIG, WASI_MANIFEST


_ROOT = Path(__file__).resolve().parents[2]
_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"


def pilot_pin_fixture():
    """Return synthetic immutable pins without retaining temporary public pilot inputs."""
    def pin(repository, label):
        digest = "sha256:" + hashlib.sha256(label.encode()).hexdigest()
        return {"source_ref": f"{repository}@{digest}", "config_digest": digest}

    kube_names = (
        "kube-proxy", "kube-controller-manager", "kube-scheduler", "kube-apiserver",
        "etcd", "coredns", "pause",
    )
    kube = {
        name: pin("registry.k8s.io/" + ("coredns/coredns" if name == "coredns" else name), name)
        for name in kube_names
    }
    benchmark = {
        name: pin("docker.io/example/image-classification", name)
        for name in ("publisher", "subscriber")
    }
    return kube, benchmark


class OwnedPlanTests(unittest.TestCase):
    def test_endpoint_pair_uses_public_assignment_without_role_tag(self):
        """The subscriber target comes from the exact assigned endpoint, not cloud roles."""
        experiment = self._pinned_experiment()
        endpoints = tuple(vm for vm in experiment.infrastructure.resources if vm.tier == "endpoint")
        worker, publisher = endpoints
        selection = replace(experiment.benchmark, assigned_vm_ids=(worker.vm_id,))
        self.assertTrue(all("role" not in vm.tags for vm in endpoints))
        actions = tuple(SimpleNamespace(action=action)
                        for action in selection.descriptor.plan_actions(selection, endpoints))
        images = selection.descriptor.plan_images(selection, "benchmark.stage:classify-images",
                                                   endpoints, actions)
        self.assertEqual([(image.role, image.target_vm_ids) for image in images],
                         [("publisher", (publisher.vm_id,)), ("subscriber", (worker.vm_id,))])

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
        self.assertTrue(all("images" not in phase for phase in plan_snapshot(plan)["phases"]))

    def test_wasi_image_callback_preserves_mixed_platform_identity_and_assignment_scope(self):
        """A synthetic descriptor uses the existing API without an installed Wasm module."""
        experiment = self._pinned_experiment()
        leaf = "sha256:" + hashlib.sha256(WASI_MANIFEST).hexdigest()
        config = "sha256:" + hashlib.sha256(WASI_CONFIG).hexdigest()
        source = "docker.io/example/wasm@" + leaf

        def images(_selection, owner, resources, _actions):
            self.assertEqual(tuple(vm.vm_id for vm in resources), (2, 3, 4))
            return (ImageDeclaration(owner, "worker", source, "wasm", (2,), "wasi/wasm", config),)

        benchmark = replace(
            experiment.benchmark,
            descriptor=replace(experiment.benchmark.descriptor, plan_images=images),
        )
        plan = build_plan(replace(experiment, benchmark=benchmark))
        snapshot = plan_snapshot(plan)
        self.assertTrue(
            all(image["platform"] == "linux/amd64" for image in snapshot["phases"][1]["images"])
        )
        self.assertEqual(
            snapshot["phases"][2]["images"],
            [
                {
                    "owner": "benchmark.stage:classify-images",
                    "role": "worker",
                    "source_ref": source,
                    "local_name": "wasm",
                    "target_vm_ids": [2],
                    "platform": "wasi/wasm",
                    "expected_config_digest": config,
                }
            ],
        )
        self.assertEqual(plan.phases[2].actions, build_plan(experiment).phases[2].actions)

    def test_wasi_callback_cannot_change_owner_target_authority_or_cross_phase_alias(self):
        """Image platform never grants new action, assignment or alias authority."""
        experiment = self._pinned_experiment()
        leaf = "sha256:" + hashlib.sha256(WASI_MANIFEST).hexdigest()
        source = "docker.io/example/wasm@" + leaf
        for owner, targets, alias, expected in (
            ("benchmark.stage:unrelated", (2,), "wasm", "image owner"),
            ("benchmark.stage:classify-images", (1,), "wasm", "image targets outside"),
            ("benchmark.stage:classify-images", (2,), "pause:3.9", "Conflicting image alias"),
        ):

            def images(
                _selection,
                _owner,
                _resources,
                _actions,
                owner_value=owner,
                target_value=targets,
                alias_value=alias,
            ):
                return (
                    ImageDeclaration(
                        owner_value, "worker", source, alias_value, target_value, "wasi/wasm"
                    ),
                )

            benchmark = replace(
                experiment.benchmark,
                descriptor=replace(
                    experiment.benchmark.descriptor,
                    plan_images=images,
                ),
            )
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                build_plan(replace(experiment, benchmark=benchmark))
        descriptor = replace(
            experiment.software[0].descriptor,
            plan_images=lambda _s, owner, _r, _a: (
                ImageDeclaration(owner, "worker", source, "wasm", (3,), "wasi/wasm"),
            ),
        )
        software = (replace(experiment.software[0], descriptor=descriptor), experiment.software[1])
        with self.assertRaisesRegex(ValueError, "image targets outside"):
            build_plan(replace(experiment, software=software))
        descriptor = replace(
            experiment.benchmark.descriptor,
            plan_images=lambda _s, owner, _r, _a: (
                ImageDeclaration(owner, "worker", "example/wasm:mutable", "wasm", (2,), "wasi/wasm"),
            ),
        )
        with self.assertRaisesRegex(ValueError, "requires a pinned source"):
            build_plan(
                replace(experiment, benchmark=replace(experiment.benchmark, descriptor=descriptor))
            )

    def _pinned_experiment(self, experiment=None):
        kube, vision = pilot_pin_fixture()
        experiment = self.experiment if experiment is None else experiment
        k8s, endpoint = experiment.software
        benchmark = experiment.benchmark
        return replace(
            experiment,
            software=(replace(k8s, config={
                **k8s.config, "image_pins": kube,
                "flannel_manifest_sha256": FLANNEL_MANIFEST_SHA256,
            }), endpoint),
            benchmark=replace(benchmark, config={**benchmark.config, "image_pins": vision}),
        )

    def test_pilot_images_follow_exact_owned_roles_and_capability_targets(self):
        """Lock every exact role, alias and VM ID in its approved phase."""
        plan = build_plan(self._pinned_experiment())
        images = [phase.get("images", []) for phase in plan_snapshot(plan)["phases"]]
        self.assertEqual(images[0], [])
        expected_kube = {
            "kube-apiserver": ("kube-apiserver:v1.27.0", [1]),
            "kube-controller-manager": ("kube-controller-manager:v1.27.0", [1]),
            "kube-scheduler": ("kube-scheduler:v1.27.0", [1]),
            "etcd": ("etcd:3.5.7-0", [1]),
            "coredns": ("coredns:v1.10.1", [1, 2]),
            "kube-proxy": ("kube-proxy:v1.27.0", [1, 2]),
            "pause": ("pause:3.9", [1, 2]),
            "flannel": ("flannel", [1, 2]),
            "flannel-cni-plugin": ("flannel-cni-plugin", [1, 2]),
        }
        self.assertEqual(
            {image["role"]: (image["local_name"], image["target_vm_ids"])
             for image in images[1]}, expected_kube,
        )
        self.assertEqual({image["owner"] for image in images[1]}, {"software.module:k8s-main"})
        self.assertEqual(
            [(image["owner"], image["role"], image["target_vm_ids"]) for image in images[2]],
            [("benchmark.stage:classify-images", "publisher", [3, 4]),
             ("benchmark.stage:classify-images", "subscriber", [2])],
        )
        for image in images[1] + images[2]:
            self.assertEqual(image["platform"], "linux/amd64")
            self.assertTrue(image["expected_config_digest"].startswith("sha256:"))
        self.assertEqual(len(plan.image_declarations), 11)
        self.assertEqual(
            plan_snapshot(plan)["phases"][1]["actions"][0]["extra_vars"],
            {"flannel_manifest_sha256": FLANNEL_MANIFEST_SHA256},
        )

    def test_original_cluster_selector_can_include_controller_without_subscriber_image(self):
        """The original cloud-cluster selection still narrows workload images by role."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "experiment.yaml"
            source = yaml.safe_load(_CASE.read_bytes())
            source["benchmark"] = source["benchmark"]["pipeline"][0]
            source["run"]["targets"] = ["infrastructure", "software", "benchmark"]
            self.assertEqual(source["benchmark"]["assign_to"]["match"], {"cluster": "cloud-1"})
            path.write_text(yaml.safe_dump(source), encoding="utf-8")
            experiment = resolve_experiment(path)
        self.assertEqual(experiment.benchmark.assigned_vm_ids, (1, 2))
        pinned = self._pinned_experiment(experiment)
        plan = build_plan(pinned)
        self.assertEqual(plan.phases[2].actions[0].action.vm_ids, (1, 2, 3, 4))
        self.assertEqual(
            {image.role: image.target_vm_ids for image in plan.phases[2].images},
            {"publisher": (3, 4), "subscriber": (2,)},
        )

        # The controller exception must not admit endpoints into the cloud assignment.
        benchmark = replace(pinned.benchmark, assigned_vm_ids=(2, 3))
        with self.assertRaisesRegex(ValueError, "assigned .*workers"):
            build_plan(replace(pinned, benchmark=benchmark))

    def test_image_callback_cannot_change_owner_or_widen_action_scope(self):
        """Validate module-emitted identity and VM IDs independently of callback input."""
        for owner, targets, diagnostic in (
            ("software.module:unrelated", (1,), "image owner"),
            ("software.module:k8s-main", (3,), "image targets outside"),
        ):
            with self.subTest(owner=owner, targets=targets):
                def image_callback(
                    _selection, _owner, _resources, _actions,
                    emitted_owner=owner, emitted_targets=targets,
                ):
                    return (ImageDeclaration(
                        emitted_owner, "fixture", "example/image:tag", "fixture", emitted_targets,
                    ),)

                descriptor = replace(self.k8s.descriptor, plan_images=image_callback)
                experiment = replace(self.experiment, software=(
                    replace(self.k8s, descriptor=descriptor), self.endpoint,
                ))
                with self.assertRaisesRegex(ValueError, diagnostic):
                    build_plan(experiment)

    def test_cross_phase_alias_collision_fails_before_staging(self):
        """Require one identity for each local alias across the complete plan."""
        experiment = self._pinned_experiment()
        benchmark = experiment.benchmark
        pin = benchmark.config["image_pins"]["publisher"]

        def images(_selection, owner, _resources, _actions):
            return (ImageDeclaration(owner, "publisher", pin["source_ref"], "pause:3.9",
                                     (3,), "linux/amd64", pin["config_digest"]),)

        descriptor = replace(benchmark.descriptor, plan_images=images)
        with self.assertRaisesRegex(ValueError, "Conflicting image alias"):
            build_plan(replace(experiment, benchmark=replace(benchmark, descriptor=descriptor)))

    def test_software_images_use_assignment_without_widening_controller_action(self):
        """An assigned worker can need an image installed by a controller action."""
        def images(selection, owner, resources, actions):
            self.assertEqual(tuple(vm.vm_id for vm in resources), (1, 2))
            self.assertEqual(selection.assigned_vm_ids, (1, 2))
            self.assertEqual(actions[0].action.vm_ids, (1,))
            return (ImageDeclaration(
                owner, "fixture", "example/agent@sha256:" + "a" * 64,
                "fixture", (2,), "linux/amd64",
            ),)

        descriptor = replace(
            self.k8s.descriptor, plan_images=images,
            plan_actions=lambda selection, resources: (PlaybookAction(
                "playbooks/resource_manager/k8s_cluster.yml", (1,),
            ),),
        )
        experiment = replace(self.experiment, software=(
            replace(self.k8s, descriptor=descriptor), self.endpoint,
        ))
        descriptors = dict(discover_modules())
        descriptors[(ModuleKind.SOFTWARE, "kubernetes")] = descriptor
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "experiment.lock.json"
            prepared = write_lock(path, experiment)
            _, replayed = load_lock(path, descriptors=descriptors)
        self.assertEqual(replayed, prepared.plan)
        phase = replayed.phases[1]
        self.assertEqual(phase.actions[0].action.vm_ids, (1,))
        self.assertEqual(phase.images[0].target_vm_ids, (2,))

    def test_software_image_assignment_excludes_unknown_resources(self):
        """A fabricated assigned ID grants no image authority."""
        def images(_selection, owner, resources, _actions):
            self.assertEqual(tuple(vm.vm_id for vm in resources), (1, 2))
            return (ImageDeclaration(
                owner, "fixture", "example/agent@sha256:" + "a" * 64,
                "fixture", (99,), "linux/amd64",
            ),)

        descriptor = replace(
            self.k8s.descriptor, plan_images=images,
            plan_actions=lambda selection, resources: (PlaybookAction(
                "playbooks/resource_manager/k8s_cluster.yml", (1,),
            ),),
        )
        experiment = replace(self.experiment, software=(
            replace(self.k8s, descriptor=descriptor, assigned_vm_ids=(1, 2, 99)), self.endpoint,
        ))
        with self.assertRaisesRegex(ValueError, "image targets outside"):
            build_plan(experiment)

    def test_benchmark_images_cannot_exceed_invocation_scope(self):
        """Software assignment authority leaves benchmark participants bounded."""
        def images(_selection, owner, resources, _actions):
            self.assertEqual(tuple(vm.vm_id for vm in resources), (2, 3, 4))
            return (ImageDeclaration(
                owner, "fixture", "example/agent@sha256:" + "a" * 64,
                "fixture", (1,), "linux/amd64",
            ),)

        benchmark = self.experiment.benchmark
        descriptor = replace(benchmark.descriptor, plan_images=images)
        with self.assertRaisesRegex(ValueError, "image targets outside"):
            build_plan(replace(self.experiment, benchmark=replace(benchmark, descriptor=descriptor)))

    def test_generic_pinned_image_can_derive_config_identity_during_preflight(self):
        """Keep config digest constraints optional at the generic planning boundary."""
        def images(_selection, owner, _resources, _actions):
            return (ImageDeclaration(
                owner, "fixture", "library/busybox@sha256:" + "a" * 64,
                "fixture", (1,), "linux/amd64",
            ),)

        descriptor = replace(self.k8s.descriptor, plan_images=images)
        experiment = replace(self.experiment, software=(
            replace(self.k8s, descriptor=descriptor), self.endpoint,
        ))
        image = build_plan(experiment).phases[1].images[0]
        self.assertIsNone(image.expected_config_digest)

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
