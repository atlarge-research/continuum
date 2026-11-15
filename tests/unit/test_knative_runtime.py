"""Offline preparation uses real owner-context cardinality and synthetic source bytes."""

from dataclasses import FrozenInstanceError, replace
from copy import deepcopy
import hashlib
import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock
from uuid import UUID

import yaml

from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import ImageDeclaration
from input.configuration.resolved_experiment import (
    CapabilityBinding, ModuleIdentity, ModuleSelection, Selector,
)
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import SoftwareContext
from modules.software.knative import runtime_assets as assets
from modules.software.knative.descriptor import DESCRIPTOR
from resource_manager.owned_plan import OwnedAction, PlaybookAction
from tests.unit.test_knative_assets import fixture


class KnativePreparationTests(unittest.TestCase):
    """Prepare exact source/image/placement evidence without any runtime effects."""

    def setUp(self):
        self.files, ledger, pins, _refs, _placement = fixture()
        patcher = mock.patch.object(assets, "SOURCE", ledger)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.selection = ModuleSelection("serving", DESCRIPTOR, Selector("all", ({},)),
                                         (1, 2), {"image_pins": pins}, {})
        provider = SimpleNamespace(id="cluster", assigned_vm_ids=(1, 2),
            descriptor=SimpleNamespace(name="kubernetes", software_role="orchestrator",
                                       provides=("orchestrator.kubernetes",)),
            config={"kube_version": "v1.35.0"})
        self.resources = tuple(SimpleNamespace(vm_id=i, tier="cloud", tags={"role": role})
                               for i, role in ((1, "controller"), (2, "worker")))
        owner = ModuleIdentity(ModuleKind.SOFTWARE, "serving")
        self.experiment = SimpleNamespace(software=(provider, self.selection),
            infrastructure=SimpleNamespace(resources=self.resources),
            capability_bindings=(CapabilityBinding(owner, "orchestrator.kubernetes",
                (ModuleIdentity(ModuleKind.SOFTWARE, "cluster"),)),))
        self.guests = tuple(GuestBinding(i, "owner", "runner", f"cloud_{i}runner",
            str(UUID(int=i)), f"192.0.2.{10+i}", Path(f"/tmp/vm{i}.qcow2"),
            Path(f"/tmp/vm{i}.iso")) for i in (1, 2, 3))
        self.registry = OwnedRegistry("127.0.0.1:5000", "127.0.0.1:5000", "a" * 64,
                                      True, "b" * 32)
        self.forward_child = mock.Mock(spec=["assert_live"])
        self.forwards = RegistryForwards(self.registry, self.guests, (self.forward_child,))
        declarations = assets.image_declarations(self.selection, "software.module:serving",
                                                 self.resources, ())
        extra = ImageDeclaration("software.module:cluster", "pause",
            "example.invalid/pause@sha256:" + "8" * 64, "cluster-pause", (1, 2),
            "linux/amd64", "sha256:" + "c" * 64)
        self.declarations = declarations + (extra,)
        self.staged = tuple(self.stage(declaration) for declaration in self.declarations)
        action = OwnedAction(owner, "knative", PlaybookAction(
            "modules/software/knative/install.yml", (1,), {}))
        self.context = SoftwareContext(self.selection, (action,),
            ((self.resources[0], self.guests[0]),), None, Path("/tmp/key"), Path("/tmp/hosts"),
            Path("/tmp/scratch"), self.declarations, self.staged, self.forwards, None,
            Path("/tmp/evidence"))

    def stage(self, declaration):
        """Construct synthetic authenticated identities without blobs or image execution."""
        identity = ImageIdentity(LeafManifest(declaration.source_manifest_digest,
            BlobDescriptor(declaration.expected_config_digest, 10, "application/json"), ()),
            declaration.platform)
        return StagedImage(declaration.local_name,
            self.registry.loopback + "/" + declaration.local_name + "@" + identity.manifest_digest,
            identity, ((declaration.owner, declaration.role),))

    def prepare(self, context=None, experiment=None, files=None):
        """Call the production seam, which remains outside normal dispatch."""
        self.assertIsNotNone(importlib.util.find_spec("modules.software.knative.runtime"))
        runtime = importlib.import_module("modules.software.knative.runtime")
        return runtime.prepare_installation(context or self.context,
            experiment=experiment or self.experiment,
            source_files=self.files if files is None else files)

    def test_controller_only_context_with_phase_extras_prepares_deterministically(self):
        """The controller action retains full worker image and placement obligations."""
        result = self.prepare()
        self.assertEqual(result.controller_vm_ids, (1,))
        self.assertEqual(result.worker_vm_ids, (2,))
        self.assertEqual(result.guests, self.guests[:2])
        self.assertEqual(len(result.images), 7)
        self.assertEqual(dict((row[0], row[3]) for row in result.images)["queue-proxy"], (1, 2))

        reordered = replace(self.context, images=tuple(reversed(self.declarations)),
                            staged_images=tuple(reversed(self.staged)))
        self.assertEqual(result, self.prepare(reordered))
        with self.assertRaises(FrozenInstanceError):
            result.guests = ()
        documents = [yaml.safe_load(raw) for _name, raw in result.manifests]
        for doc in documents:
            if doc["kind"] == "Deployment":
                pod = doc["spec"]["template"]["spec"]
                self.assertEqual(pod["containers"][0]["resources"]["requests"], {"cpu": "100m"})
                self.assertEqual(pod["affinity"]["nodeAffinity"][
                    "requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0][
                        "matchExpressions"][0]["values"], ["cloud1runner"])
        self.forward_child.assert_live.assert_called()
        runtime = importlib.import_module("modules.software.knative.runtime")
        self.assertEqual(runtime.RUNTIME.module_type, "knative")
        self.assertIsNone(runtime.RUNTIME.verify_retained)
        action, = DESCRIPTOR.plan_actions(self.selection, self.resources)
        self.assertEqual(action.vm_ids, (1,))
        self.assertEqual(action.playbook, "modules/software/knative/install.yml")

    def test_core_assignment_bindings_prepare_without_a_reconstructed_experiment(self):
        """Use actual assigned bindings while preserving the controller-only action."""
        runtime = importlib.import_module("modules.software.knative.runtime")
        context = replace(self.context, assigned_guests=self.guests[:2])
        actual = runtime.prepare_installation(context, source_files=self.files)
        self.assertEqual(actual, self.prepare(context=context))
        self.assertEqual(context.targets, ((self.resources[0], self.guests[0]),))

    def test_runtime_preparation_requires_the_exact_full_assignment(self):
        """Missing, duplicate or mismatched worker bindings cannot acquire authority."""
        runtime = importlib.import_module("modules.software.knative.runtime")
        for guests in ((), self.guests[:1], self.guests[:2] + (self.guests[1],), self.guests,
                       (self.guests[0], replace(self.guests[1], ip="192.0.2.99"))):
            with self.subTest(guests=guests), self.assertRaises(ValueError):
                runtime.prepare_installation(replace(self.context, assigned_guests=guests),
                                             source_files=self.files)

    def test_runtime_preflight_requires_its_provider_action_and_complete_image_plan(self):
        """Reject changed installation obligations before any source or guest operation."""
        runtime = importlib.import_module("modules.software.knative.runtime")
        plan = SimpleNamespace(phases=(
            SimpleNamespace(phase="software", images=self.declarations),))
        runtime.preflight(self.experiment, plan, self.selection, self.context.actions)
        action = self.context.actions[0]
        for actions, images in (
            ((replace(action, action=PlaybookAction("wrong.yml", (1,), {})),), self.declarations),
            ((replace(action, action=PlaybookAction("modules/software/knative/install.yml",
                                                   (1, 2), {})),), self.declarations),
            (self.context.actions, self.declarations[1:]),
        ):
            with self.subTest(actions=actions, images=images), self.assertRaises(ValueError):
                runtime.preflight(self.experiment, SimpleNamespace(phases=(
                    SimpleNamespace(phase="software", images=images),)), self.selection, actions)
        recipe = runtime.base_recipe(self.selection, "127.0.0.1:5000")
        self.assertEqual(recipe.playbooks, ())
        self.assertEqual(dict(recipe.variables), {})

    def test_runtime_preparation_writes_only_private_local_inputs_before_provider_install(self):
        """All module preparations run before Kubernetes playbooks, so defer guest queries."""
        runtime = importlib.import_module("modules.software.knative.runtime")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scratch").mkdir(mode=0o700)
            (root / "evidence").mkdir(mode=0o700)
            context = replace(self.context, assigned_guests=self.guests[:2],
                              scratch=root / "scratch", evidence_root=root / "evidence")
            files = dict(self.files)
            files["fixture.yaml"] += (
                b"---\napiVersion: networking.internal.knative.dev/v1alpha1\n"
                b"kind: Certificate\nmetadata:\n  name: routing-serving-certs\n"
                b"  namespace: knative-serving\nspec:\n  secretName: routing-serving-certs\n")
            ledger = deepcopy(assets.SOURCE)
            ledger["files"]["fixture.yaml"].update({"bytes": len(files["fixture.yaml"]),
                "sha256": hashlib.sha256(files["fixture.yaml"]).hexdigest()})
            ledger["objects"].append(["networking.internal.knative.dev", "Certificate",
                                      "knative-serving", "routing-serving-certs"])
            with mock.patch.object(assets, "SOURCE", ledger), \
                    mock.patch.object(assets, "fetch_sources", return_value=files), \
                    mock.patch.object(runtime, "retained_query",
                                      side_effect=AssertionError("provider not installed yet")):
                prepared = runtime.prepare(context)
            self.assertEqual(len(prepared.inventories), 1)
            inventory = prepared.inventories[0]["all"]
            hosts = inventory["children"]["cloudcontroller"]["hosts"]
            self.assertEqual(set(hosts), {"vm_1"})
            self.assertEqual(hosts["vm_1"]["ansible_host"], self.guests[0].ip)
            self.assertEqual(inventory["vars"]["continuum_knative_namespaces"],
                             ["knative-serving", "kourier-system"])
            self.assertTrue((context.evidence_root / "source.json").is_file())
            self.assertTrue((context.evidence_root / "sources/fixture.yaml").is_file())
            self.assertTrue(list((context.scratch / "prepared/crds").glob("*.yaml")))
            self.assertTrue(list((context.scratch / "prepared/manifests").glob("*.yaml")))
            certificates = list((context.scratch / "prepared/certificates").glob("*.yaml"))
            self.assertEqual(len(certificates), 1)
            self.assertEqual(yaml.safe_load(certificates[0].read_bytes())["kind"], "Certificate")
            bootstrap = (context.scratch / "prepared/manifests").glob("*.yaml")
            self.assertTrue(all(yaml.safe_load(path.read_bytes())["kind"] != "Certificate"
                                for path in bootstrap))

    def test_noncanonical_selection_provider_and_resource_claims_reject(self):
        """Reject changed selected ownership or incomplete provider assignments."""
        for selection in (replace(self.selection, config={}),
                          replace(self.selection, assigned_vm_ids=(1,))):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                self.prepare(replace(self.context, selection=selection))
        for resources in (self.resources[:1], self.resources + (self.resources[0],)):
            experiment = SimpleNamespace(**vars(self.experiment))
            experiment.infrastructure = SimpleNamespace(resources=resources)
            with self.assertRaises(ValueError):
                self.prepare(experiment=experiment)
        experiment = SimpleNamespace(**vars(self.experiment))
        experiment.capability_bindings = ()
        with self.assertRaises(ValueError):
            self.prepare(experiment=experiment)

    def test_action_targets_and_controller_forward_identity_must_match(self):
        """The action cannot acquire authority from another guest binding."""
        for field, value in (("name", "other"), ("ip", "192.0.2.99"),
                             ("uuid", str(UUID(int=99))), ("owner_id", "other"),
                             ("overlay_path", Path("/tmp/other"))):
            guest = replace(self.guests[0], **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.prepare(replace(self.context, targets=((self.resources[0], guest),)))
        for targets in ((), tuple(zip(self.resources, self.guests)),
                        ((self.resources[1], self.guests[1]),)):
            with self.assertRaises(ValueError):
                self.prepare(replace(self.context, targets=targets))
        bad_action = replace(self.context.actions[0], owner_type="other")
        with self.assertRaises(ValueError):
            self.prepare(replace(self.context, actions=(bad_action,)))

    def test_full_forward_set_types_liveness_and_authority_are_required(self):
        """Current forwards must exactly cover admitted guests without duplication."""
        for forwards in (None, replace(self.forwards, guests=self.guests[:1]),
                         replace(self.forwards, guests=self.guests[:2] + self.guests[:1]),
                         replace(self.forwards, registry=replace(
                             self.registry, listener_nonce=None))):
            with self.subTest(forwards=forwards), self.assertRaises(ValueError):
                self.prepare(replace(self.context, forwards=forwards))
        self.forward_child.assert_live.side_effect = ValueError("stale forward")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.prepare()

    def test_exact_owner_images_and_staged_bindings_without_rejecting_other_owners(self):
        """Phase sharing cannot substitute the selected owner's finite image obligations."""
        first = self.declarations[0]
        for declarations in (self.declarations[1:], self.declarations + (first,),
            (replace(first, target_vm_ids=(2,)),) + self.declarations[1:],
            (replace(first, expected_config_digest="sha256:" + "f" * 64),) + self.declarations[1:]):
            with self.assertRaises(ValueError):
                self.prepare(replace(self.context, images=declarations))
        first_stage = self.staged[0]
        for stages in (self.staged[1:], self.staged + (first_stage,),
            (replace(first_stage, bindings=(("software.module:serving", "unknown"),)),)
                + self.staged[1:],
            (replace(first_stage, bindings=(("software.module:foreign", "foreign"),)),)
                + self.staged[1:],
            (replace(first_stage, immutable_ref="127.0.0.1:9999/wrong@sha256:" + "f" * 64),)
                + self.staged[1:]):
            with self.assertRaises(ValueError):
                self.prepare(replace(self.context, staged_images=stages))

    def test_changed_source_and_ambiguous_names_remain_held(self):
        """Verified source bytes and distinct native guest names are mandatory."""
        with self.assertRaises(ValueError):
            self.prepare(files={"fixture.yaml": self.files["fixture.yaml"] + b"\n"})
        duplicate = replace(self.guests[1], name=self.guests[0].name)
        forwards = replace(self.forwards, guests=(self.guests[0], duplicate))
        with self.assertRaises(ValueError):
            self.prepare(replace(self.context, forwards=forwards))

    def test_prepared_source_evidence_matches_the_verified_snapshot(self):
        """Read source members once so mutable mappings cannot change provenance."""
        class ChangingFiles(dict):
            """Expose why evidence must use the same captured member bytes as rendering."""
            def items(self):
                """Offer different bytes through an unused second iteration path."""
                return [(name, raw + b"foreign") for name, raw in super().items()]
        result = self.prepare(files=ChangingFiles(self.files))
        self.assertEqual(result.sources[0][1], len(self.files["fixture.yaml"]))

    def test_shared_staged_artifact_can_retain_legitimate_other_owner_binding(self):
        """Another legitimate owner does not invalidate an exact selected binding."""
        first = self.staged[0]
        shared = replace(first, bindings=first.bindings + (("software.module:cluster", "shared"),))
        self.assertEqual(self.prepare(), self.prepare(replace(
            self.context, staged_images=(shared,) + self.staged[1:])))


if __name__ == "__main__":
    unittest.main()
