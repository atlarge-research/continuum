"""Check the R12 case selection shared by both figure readers."""

import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "wasm_analysis", ROOT / "projects/wasm-memory/analysis.py")
analysis = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analysis)


def catalog():
    """Read an unmodified project catalog for each variation."""
    return json.loads((ROOT / "projects/wasm-memory/cases.json").read_bytes())


class WasmAnalysisTests(unittest.TestCase):
    """Keep the original selection independent of the available results."""

    def test_exact_matrix_provenance_and_defensive_copy(self):
        """The accepted missing result must still have a catalog entry."""
        original = catalog()
        value = analysis.load_catalog(original)
        self.assertEqual(len(value["cases"]), 27)
        self.assertEqual(sum(row["pods"] == 400 for row in value["cases"]), 9)
        self.assertTrue(value["shape"]["cpu_pin"])
        self.assertEqual(len(value["provenance"]["recovered_nine"]), 9)
        self.assertEqual(len(value["provenance"]["companions"]), 4)
        value["shape"]["cpu_pin"] = False
        self.assertTrue(original["shape"]["cpu_pin"])

    def test_changed_selection_or_provenance_rejected(self):
        """A changed deployment or qualification claim invalidates the catalog."""
        for change in ("missing", "duplicate", "density", "cpu", "cpu-missing",
                       "source", "artifact", "qualification"):
            value = catalog()
            if change == "missing":
                value["cases"].pop()
            elif change == "duplicate":
                value["cases"][-1] = value["cases"][0]
            elif change == "density":
                value["cases"][0]["pods"] = 20
            elif change == "cpu":
                value["shape"]["cpu_pin"] = False
            elif change == "cpu-missing":
                value["shape"].pop("cpu_pin")
            elif change == "source":
                value["provenance"]["source_commit"] = "0" * 40
            elif change == "artifact":
                value["provenance"]["recovered_nine"]["runc"]["sha256"] = "0" * 64
            else:
                value["qualification"]["scientific_qualified"] = True
            with self.subTest(change=change), self.assertRaises(ValueError):
                analysis.load_catalog(value)


if __name__ == "__main__":
    unittest.main()
