"""CCGRID mathematical/catalog fixtures, never physical measurements."""

import unittest
import hashlib
import json
from pathlib import Path
import tempfile

from tests.unit.test_fastcontinuum_analysis import ROOT, load_project, selection_fixture


class CcgridAnalysisTests(unittest.TestCase):
    """Keep published repeat and model boundaries distinct from legacy extraction."""

    def setUp(self):
        self.analysis = load_project("ccgrid-2023")

    def test_exact_catalog_and_published_three_runs(self):
        """Only Figure 6 has an exact recovered published repeat count."""
        cases = self.analysis.catalog()["cases"]
        self.assertEqual(len(cases), 17)
        self.assertEqual({f: sum(c["figure"] == f for c in cases)
                          for f in (6, 7, 8)}, {6: 4, 7: 9, 8: 4})
        self.assertTrue(all(c["published_runs"] == 3 for c in cases if c["figure"] == 6))
        self.assertTrue(all("published_runs" not in c for c in cases if c["figure"] != 6))
        for case in cases:
            self.assertEqual(hashlib.sha256((ROOT / case["source"]).read_bytes()).hexdigest(),
                             case["current_source_SHA256"])

    def test_paper_viability_includes_equality_all_constraints(self):
        """Each independent inequality accepts equality and rejects strict excess."""
        self.assertTrue(self.analysis.local_viable(0.2, 5, 1, 1))
        self.assertFalse(self.analysis.local_viable(0.200001, 5, 1, 1))
        self.assertTrue(self.analysis.offload_viable(0.1, 0.2, 5, 2, 1, 1, 1, 1, 8, 8))
        for index in (0, 1, 8):
            values = [0.1, 0.2, 5, 2, 1, 1, 1, 1, 8, 8]
            values[index] *= 1.001
            with self.subTest(index=index):
                self.assertFalse(self.analysis.offload_viable(*values))
        with self.assertRaises(ValueError):
            self.analysis.local_viable(-1, 5, 1, 1)

    def test_payload_demand_uses_bytes_decimal_mbps(self):
        """The demand formula does not mistake decimal bytes for binary units."""
        self.assertEqual(self.analysis.payload_mbps(100000, 5), 4)

    def test_actual_reader_rejects_non_three_repeat_deployment(self):
        """The repeat rule is enforced by the reader, not just catalog prose."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected, chosen = selection_fixture(root, load_project("fastcontinuum-2023"))
            case = next(c for c in self.analysis.catalog()["cases"] if c["figure"] == 6)
            chosen["protocol"].update(case=case["case"],
                                       source_sha256=case["current_source_SHA256"],
                                       decisions=case["required_decisions"])
            fast = load_project("fastcontinuum-2023")
            chosen["protocol_sha256"] = fast.digest(json.dumps(
                chosen["protocol"], sort_keys=True, separators=(",", ":")).encode())
            selected["cases"] = {case["case"]: chosen}
            report = self.analysis.analyze(selected, root)
            record = next(c for c in report["cases"] if c["case"] == case["case"])
            self.assertIn("Published repetition count differs", record["reasons"])

    def test_all_cases_accounted_while_backend_is_held(self):
        """Missing local/wider observations remain missing rather than zeros."""
        report = self.analysis.analyze({"schema_version": 1, "cases": {}}, ".")
        self.assertEqual(len(report["cases"]), 17)
        self.assertTrue(all(c["status"] == "missing" for c in report["cases"]))
