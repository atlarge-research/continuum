"""Strict parsing and canonical serialization of runtime receipts."""

from collections import UserDict
import json
from pathlib import Path
from types import MappingProxyType
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json


class RuntimeReceiptTests(unittest.TestCase):
    """Keep mapping support narrow and preserve standard JSON validation."""

    def test_decode_json_preserves_text_and_bytes_for_any_json_value(self):
        """Raw protocol messages include scalars and arrays as well as objects."""
        self.assertEqual(decode_json(b'1e-7'), 1e-7)
        self.assertEqual(decode_json('[null, true]'), [None, True])
        self.assertEqual(decode_json('{"key":1}'.encode("utf-16")), {"key": 1})

    def test_decode_json_rejects_ambiguous_values_with_bounded_diagnostics(self):
        """Malformed input cannot copy an arbitrarily large field into an error."""
        key = 'x' * 4096
        for raw, error in (
            (f'{{"{key}":1,"{key}":2}}', 'duplicate JSON key'),
            ('1e' + '9' * 4096, 'non-finite JSON number'),
            ('{"values":[-1e999]}', 'non-finite JSON number'),
        ):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error) as held:
                    decode_json(raw)
                self.assertLess(len(str(held.exception)), 100)
        with patch.object(json, "loads", side_effect=RecursionError):
            with self.assertRaisesRegex(ValueError, "JSON nesting"):
                decode_json("[]")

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
