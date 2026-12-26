"""Validate QEMU transport projections and independent runtime imports."""

import unittest
import os
from pathlib import Path
import subprocess
import sys

from input.configuration import config_access
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.resolved_experiment import ModuleSelection, Selector, freeze


class ColdImportTests(unittest.TestCase):
    """Public import paths must initialize without a config_access preload."""

    def test_image_registry_result_and_cli_modules_import_in_separate_fresh_processes(self):
        root = Path(__file__).resolve().parents[2]
        script = (
            "import importlib, sys\n"
            "if 'input.configuration.config_access' in sys.modules:\n"
            "    raise SystemExit('config_access was preloaded')\n"
            "importlib.import_module(sys.argv[1])\n"
        )
        for module in (
            "input.configuration.image_requirements",
            "infrastructure.pinned_image_registry",
            "modules.benchmarks.result_bundle",
            "modules.benchmarks.image_classification.runtime",
            "continuum",
        ):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", script, module],
                    cwd=root, env={**os.environ, "PYTHONPATH": str(root)},
                    capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ConfigAccessTests(unittest.TestCase):
    """Use only the resolved orchestrator and its exact projected configuration."""

    def test_canonical_orchestrator_preserves_unknown_name_and_own_options(self):
        selection = ModuleSelection(
            "edge-owner", ModuleDescriptor(ModuleKind.SOFTWARE, "edge_stack",
                                           software_role="orchestrator"),
            Selector("cloud", ()), (1,), freeze({"release_channel": "qualified"}), freeze({}),
        )
        config = {"canonical_orchestrator": selection, "domains": {"software": {"modules": [{
            "id": selection.id, "type": selection.descriptor.name,
            "config": {"release_channel": "qualified"},
        }]}}}
        self.assertEqual(config_access.orchestrator_name(config), "edge_stack")
        self.assertEqual(config_access.orchestrator_value(config, "release_channel"), "qualified")
        with self.assertRaisesRegex(ValueError, "Missing required orchestrator config key"):
            config_access.orchestrator_value(config, "kube_version")
        del config["canonical_orchestrator"]
        with self.assertRaisesRegex(ValueError, "canonical orchestrator"):
            config_access.orchestrator_name(config)

    def test_canonical_marker_mismatch_never_falls_back_to_legacy_brand(self):
        for marker in (False, {}, "kubernetes"):
            config = {"canonical_orchestrator": marker, "domains": {"software": {"modules": [{
                "id": "k8s", "type": "kubernetes", "config": {},
            }]}}}
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "canonical"):
                config_access.orchestrator_name(config)

    def test_canonical_projection_checks_full_options_and_none_identity(self):
        selected = ModuleSelection(
            "owner", ModuleDescriptor(ModuleKind.SOFTWARE, "edge_stack",
                                      software_role="orchestrator"),
            Selector("scope", ()), (1,), freeze({"release_channel": "qualified"}), freeze({}),
        )
        expected = {"id": selected.id, "type": selected.descriptor.name,
                    "config": dict(selected.config)}
        for field, value in (("id", "other"), ("type", "kubernetes"), ("config", {})):
            config = {"canonical_orchestrator": selected, "domains": {"software": {
                "modules": [{**expected, field: value}],
            }}}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "Projected"):
                config_access.orchestrator_name(config)
        config = {"canonical_orchestrator": None, "domains": {"software": {
            "modules": [{"id": "none", "type": "none", "config": {}}],
        }}}
        self.assertEqual(config_access.orchestrator_name(config), "none")
        config["domains"]["software"]["modules"][0]["config"] = {"kube_version": "v1.27.0"}
        with self.assertRaisesRegex(ValueError, "Projected"):
            config_access.orchestrator_name(config)

        selected = ModuleSelection(
            selected.id, selected.descriptor, selected.selector, selected.assigned_vm_ids,
            freeze({"option": True}), selected.tags,
        )
        config = {"canonical_orchestrator": selected, "domains": {"software": {
            "modules": [{"id": selected.id, "type": selected.descriptor.name,
                         "config": {"option": 1}}],
        }}}
        with self.assertRaisesRegex(ValueError, "Projected"):
            config_access.orchestrator_name(config)

    def test_infrastructure_only_requires_valid_transport_targets(self):
        """Missing or malformed targets cannot select a generic base."""
        for targets, expected in ((["infrastructure"], True),
                                  (["infrastructure", "software"], False)):
            self.assertIs(config_access.infra_only({"domains": {"run": {"targets": targets}}}),
                          expected)
        for targets in (None, [], "software", ["infrastructure", 1], ["unknown"]):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                config_access.infra_only({"domains": {"run": {"targets": targets}}})
        with self.assertRaises(ValueError):
            config_access.infra_only({})
