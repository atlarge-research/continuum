"""Canonical runtime receipt serialization for mutable and read-only JSON mappings."""

from collections import UserDict
import json
from pathlib import Path
from types import MappingProxyType
import unittest

from input.configuration.runtime_receipt import canonical_json


class RuntimeReceiptTests(unittest.TestCase):
    """Keep mapping support narrow and preserve standard JSON validation."""

    def test_readonly_root_and_nested_mappings_match_existing_canonical_bytes(self):
        """Mapping implementations produce the same ordered bytes as ordinary dictionaries."""
        plain = {"z": [{"value": "é", "a": 1}], "a": {"bool": True, "null": None}}
        expected = b'{"a":{"bool":true,"null":null},"z":[{"a":1,"value":"\\u00e9"}]}'
        frozen = MappingProxyType({
            "z": [UserDict({"value": "é", "a": 1})],
            "a": MappingProxyType({"bool": True, "null": None}),
        })
        self.assertEqual(canonical_json(plain), expected)
        self.assertEqual(canonical_json(frozen), expected)
        self.assertEqual(canonical_json({"nested": frozen}), canonical_json({"nested": plain}))

    def test_nonfinite_numbers_remain_rejected_inside_readonly_mappings(self):
        """The fallback cannot bypass allow_nan=False in nested data."""
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_json(MappingProxyType({"nested": MappingProxyType({"value": value})}))

    def test_other_unsupported_leaves_retain_standard_type_error_text(self):
        """Only Mapping support is added to the standard JSON encoder."""
        for value in (Path("/example"), {1, 2}, b"bytes", object()):
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(TypeError) as standard:
                    json.dumps(value)
                with self.assertRaises(TypeError) as actual:
                    canonical_json(MappingProxyType({"leaf": value}))
                self.assertEqual(str(actual.exception), str(standard.exception))
