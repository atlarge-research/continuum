"""Check Knative's explicit provider and controller-only planning boundary."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest

from input.configuration.descriptor_discovery import ModuleKind, discover_modules
from input.configuration.resolved_experiment import CapabilityBinding, ModuleIdentity
from modules.software.knative.descriptor import DESCRIPTOR, validate_binding
from modules.software.knative.runtime_assets import image_declarations
from tests.unit.test_knative_assets import fixture


class KnativePlanTests(unittest.TestCase):
    """Detect wrong selected provider, misleading compatibility and image scope."""

    def setUp(self):
        self.pins = fixture()[2]
        self.selection = SimpleNamespace(id="serving", descriptor=DESCRIPTOR,
                                        assigned_vm_ids=(1, 2), config={"image_pins": self.pins})
        descriptor = SimpleNamespace(name="kubernetes", software_role="orchestrator",
                                     provides=("orchestrator.kubernetes",))
        self.provider = SimpleNamespace(id="cluster", descriptor=descriptor,
                                       assigned_vm_ids=(1, 2), config={"kube_version": "v1.35.0"})
        self.resources = (SimpleNamespace(vm_id=1, tier="cloud", tags={"role": "controller"}),
                          SimpleNamespace(vm_id=2, tier="cloud", tags={"role": "worker"}))
        self.binding = CapabilityBinding(ModuleIdentity(ModuleKind.SOFTWARE, "serving"),
                                         "orchestrator.kubernetes",
                                         (ModuleIdentity(ModuleKind.SOFTWARE, "cluster"),))
        self.experiment = SimpleNamespace(software=(self.provider, self.selection),
                                          capability_bindings=(self.binding,),
                                          infrastructure=SimpleNamespace(resources=self.resources))

    def test_descriptor_discovery_and_strict_options(self):
        """Module discovery works while unsupported options remain errors."""
        root = Path(__file__).resolve().parents[2]
        self.assertIn((ModuleKind.SOFTWARE, "knative"), discover_modules(root / "modules"))
        options = DESCRIPTOR.resolve_options({"image_pins": self.pins}, Path("x.yaml"), "knative")
        self.assertEqual(set(options["image_pins"]), set(self.pins))
        for extra in ({"ingress_http_node_port": 31081}, {"dependencies": []}, {}):
            value = {"image_pins": self.pins, **extra} if extra else {}
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                DESCRIPTOR.resolve_options(value, Path("x.yaml"), "knative")

    def test_exact_binding_plans_only_the_controller_installation(self):
        """Provider binding and action placement remain independently constrained."""
        self.assertIs(validate_binding(self.experiment, self.selection), self.provider)
        action, = DESCRIPTOR.plan_actions(self.selection, self.resources)
        self.assertEqual(action.vm_ids, (1,))
        self.assertEqual(action.playbook, "modules/software/knative/install.yml")
        endpoint = SimpleNamespace(vm_id=3, tier="endpoint", tags={})
        self.assertEqual(DESCRIPTOR.plan_actions(self.selection, self.resources + (endpoint,)),
                         (action,))

    def test_wrong_provider_and_current_cohort_fail(self):
        """Reject provider substitution, legacy versions and duplicate installations."""
        for mutation in ("version", "partial", "wrong", "missing", "multiple", "duplicate"):
            with self.subTest(mutation=mutation):
                self.setUp()
                if mutation == "version":
                    self.provider.config["kube_version"] = "v1.27.0"
                elif mutation == "partial":
                    self.selection.assigned_vm_ids = (1,)
                elif mutation == "wrong":
                    self.provider.descriptor.name = "kubecontrol"
                elif mutation == "missing":
                    self.experiment.capability_bindings = ()
                elif mutation == "multiple":
                    self.experiment.capability_bindings = (replace(
                        self.binding, providers=self.binding.providers * 2),)
                else:
                    other = SimpleNamespace(**vars(self.selection))
                    other.id = "other"
                    self.experiment.software += (other,)
                    self.experiment.capability_bindings += (replace(
                        self.binding, consumer=ModuleIdentity(ModuleKind.SOFTWARE, "other")),)
                with self.assertRaises(ValueError):
                    validate_binding(self.experiment, self.selection)

    def test_images_use_control_plane_and_queue_covers_prewarm_provider(self):
        """All image obligations retain exact owner, config and placement identities."""
        images = image_declarations(self.selection, "software.module:serving", self.resources, ())
        self.assertEqual(len(images), 7)
        for image in images:
            self.assertEqual(image.target_vm_ids, (1, 2) if image.role == "queue-proxy" else (1,))
            self.assertEqual(image.owner, "software.module:serving")
            self.assertEqual(image.platform, "linux/amd64")
            self.assertEqual(image.expected_config_digest, "sha256:" + "a" * 64)

    def test_missing_worker_or_foreign_image_scope_fails(self):
        """A valid image table cannot expand or omit the declared topology."""
        cases = (self.resources[:1], self.resources + (self.resources[0],),
                 (SimpleNamespace(vm_id=3, tier="cloud", tags={"role": "controller"}),
                  self.resources[1]))
        for resources in cases:
            with self.subTest(resources=resources), self.assertRaises(ValueError):
                image_declarations(self.selection, "software.module:serving", resources, ())


if __name__ == "__main__":
    unittest.main()
