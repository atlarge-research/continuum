"""Unit tests for shared schema validation helpers."""

import unittest
from pathlib import Path

from input.configuration import (
    provider_schema_validation,
    run_schema_validation,
    validation_utils,
)


class SchemaValidationTests(unittest.TestCase):
    def setUp(self):
        self.path = Path("/tmp/schema-validation.yaml")
        self.allowed_targets = {"infrastructure", "software", "application"}
        self.allowed_registry_refresh_modes = {"missing", "all"}

    def test_validate_run_normalizes_and_defaults_registry_refresh(self):
        run = {"targets": [" infrastructure ", "software"]}
        targets = run_schema_validation.validate_run(
            run,
            self.path,
            "run",
            self.allowed_targets,
            self.allowed_registry_refresh_modes,
        )
        self.assertEqual(targets, ["infrastructure", "software"])
        self.assertEqual(run["registry_refresh"], "missing")
        self.assertFalse(run["prepare_for_resume"])
        self.assertNotIn("dry_run", run)
        self.assertNotIn("clean", run)

    def test_validate_run_rejects_removed_flags(self):
        for key in ("dry_run", "clean"):
            for value in (False, True):
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(ValueError, rf"run\.{key}.*unexpected key"):
                        run_schema_validation.validate_run(
                            {"targets": ["infrastructure"], key: value},
                            self.path,
                            "run",
                            self.allowed_targets,
                            self.allowed_registry_refresh_modes,
                        )

    def test_validate_run_accepts_prepare_for_resume_for_infra_only(self):
        run = {"targets": ["infrastructure"], "prepare_for_resume": True}
        targets = run_schema_validation.validate_run(
            run,
            self.path,
            "run",
            self.allowed_targets,
            self.allowed_registry_refresh_modes,
        )
        self.assertEqual(targets, ["infrastructure"])
        self.assertTrue(run["prepare_for_resume"])

    def test_validate_run_rejects_non_boolean_prepare_for_resume(self):
        run = {"targets": ["infrastructure"], "prepare_for_resume": "true"}
        with self.assertRaises(ValueError) as exc:
            run_schema_validation.validate_run(
                run,
                self.path,
                "run",
                self.allowed_targets,
                self.allowed_registry_refresh_modes,
            )
        self.assertIn("run.prepare_for_resume", str(exc.exception))
        self.assertIn("must be boolean", str(exc.exception))

    def test_validate_run_rejects_prepare_for_resume_outside_infra_only(self):
        run = {
            "targets": ["infrastructure", "software"],
            "prepare_for_resume": True,
        }
        with self.assertRaises(ValueError) as exc:
            run_schema_validation.validate_run(
                run,
                self.path,
                "run",
                self.allowed_targets,
                self.allowed_registry_refresh_modes,
            )
        self.assertIn("run.prepare_for_resume", str(exc.exception))
        self.assertIn("run.targets is exactly [infrastructure]", str(exc.exception))

    def test_validate_run_accepts_registry_refresh_modes(self):
        for source, expected in (("missing", "missing"), ("all", "all"), (" ALL ", "all")):
            with self.subTest(source=source):
                run = {"targets": ["infrastructure"], "registry_refresh": source}
                run_schema_validation.validate_run(
                    run, self.path, "run", self.allowed_targets,
                    self.allowed_registry_refresh_modes,
                )
                self.assertEqual(run["registry_refresh"], expected)

    def test_validate_run_rejects_removed_image_prefetch_even_with_new_field(self):
        for include_new in (False, True):
            with self.subTest(include_new=include_new):
                run = {"targets": ["infrastructure"], "image_prefetch": "off"}
                if include_new:
                    run["registry_refresh"] = "missing"
                with self.assertRaisesRegex(ValueError, "run.image_prefetch") as exc:
                    run_schema_validation.validate_run(
                        run, self.path, "run", self.allowed_targets,
                        self.allowed_registry_refresh_modes,
                    )
                self.assertIn("unexpected key", str(exc.exception))

    def test_validate_run_rejects_invalid_registry_refresh(self):
        run = {"targets": ["infrastructure"], "registry_refresh": "always"}
        with self.assertRaises(ValueError) as exc:
            run_schema_validation.validate_run(
                run,
                self.path,
                "run",
                self.allowed_targets,
                self.allowed_registry_refresh_modes,
            )
        self.assertIn("run.registry_refresh", str(exc.exception))
        self.assertIn("must be one of all, missing", str(exc.exception))

    def test_is_finite_number_accepts_only_finite_builtin_numbers(self):
        """Large integers stay finite regardless of floating-point range."""
        for value in (0, -1, 0.5, -0.5, 10**1000):
            with self.subTest(value_type=type(value).__name__):
                self.assertTrue(validation_utils.is_finite_number(value))

        invalid_values = (
            True,
            False,
            None,
            "1",
            object(),
            float("inf"),
            float("-inf"),
            float("nan"),
        )
        for value in invalid_values:
            with self.subTest(value_type=type(value).__name__, value=value):
                self.assertFalse(validation_utils.is_finite_number(value))

    def test_float_representability_rejects_only_unrepresentable_numbers(self):
        """Fields converted to floats must fit the target representation."""
        for value in (0, -1, 0.5, -0.5, 10**100):
            with self.subTest(value=value):
                self.assertTrue(validation_utils.is_float_representable_number(value))

        for value in (True, None, "1", float("inf"), float("nan"), 10**400):
            with self.subTest(value=value):
                self.assertFalse(validation_utils.is_float_representable_number(value))

    def test_validate_provider_rejects_invalid_ip_middle(self):
        provider = {
            "name": "qemu",
            "config": {
                "ip": {"prefix": "192.168", "middle": 999, "middle_base": 90},
            },
        }
        with self.assertRaises(ValueError) as exc:
            provider_schema_validation.validate_provider(provider, self.path, "provider")
        self.assertIn("provider.config.ip.middle", str(exc.exception))
        self.assertIn("must be integer in [0,255]", str(exc.exception))

    def test_validate_provider_rejects_unknown_top_level_key(self):
        provider = {
            "name": "qemu",
            "config": {},
            "unexpected": True,
        }
        with self.assertRaises(ValueError) as exc:
            provider_schema_validation.validate_provider(provider, self.path, "provider")
        self.assertIn("provider.unexpected", str(exc.exception))
        self.assertIn("unexpected key for schema v1", str(exc.exception))

    def test_validate_provider_rejects_unknown_ip_key(self):
        provider = {
            "name": "qemu",
            "config": {
                "ip": {
                    "prefix": "192.168",
                    "middle": 100,
                    "middle_base": 90,
                    "unknown": "value",
                },
            },
        }
        with self.assertRaises(ValueError) as exc:
            provider_schema_validation.validate_provider(provider, self.path, "provider")
        self.assertIn("provider.config.ip.unknown", str(exc.exception))
        self.assertIn("unexpected key for schema v1", str(exc.exception))

    def test_validate_provider_defaults_optional_config_values(self):
        provider = {"name": "qemu", "config": {}}
        provider_schema_validation.validate_provider(provider, self.path, "provider")
        cfg = provider["config"]
        self.assertEqual(cfg["base_path"], provider_schema_validation.os.getenv("HOME", "~"))
        self.assertFalse(cfg["cpu_pin"])
        self.assertFalse(cfg["netperf"])
        self.assertFalse(cfg["delete_on_exit"])
        self.assertEqual(cfg["external_physical_machines"], [])
        self.assertEqual(cfg["ip"]["prefix"], "192.168")
        self.assertEqual(cfg["ip"]["middle"], 100)
        self.assertEqual(cfg["ip"]["middle_base"], 90)

    def test_validate_provider_rejects_null_config(self):
        provider = {"name": "qemu", "config": None}
        with self.assertRaises(ValueError) as exc:
            provider_schema_validation.validate_provider(provider, self.path, "provider")
        self.assertIn("provider.config", str(exc.exception))
        self.assertIn("must be a mapping", str(exc.exception))

    def test_validate_provider_rejects_null_ip_config(self):
        provider = {"name": "qemu", "config": {"ip": None}}
        with self.assertRaises(ValueError) as exc:
            provider_schema_validation.validate_provider(provider, self.path, "provider")
        self.assertIn("provider.config.ip", str(exc.exception))
        self.assertIn("must be a mapping", str(exc.exception))


if __name__ == "__main__":
    unittest.main()
