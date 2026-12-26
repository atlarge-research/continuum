"""Unit tests for shared schema validation helpers."""

import unittest
from pathlib import Path

from input.configuration import (
    provider_schema_validation,
    validation_utils,
)


class SchemaValidationTests(unittest.TestCase):
    def setUp(self):
        self.path = Path("/tmp/schema-validation.yaml")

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
