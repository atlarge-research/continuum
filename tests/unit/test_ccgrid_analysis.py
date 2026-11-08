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

    def test_local_constraints_report_equality_and_signed_headroom(self):
        """Normalized demand and capacity retain the exact inclusive boundary."""
        equal = self.analysis.local_constraints(0.25, 4, 2, 0.5)
        self.assertEqual(equal, {"processing": {"demand": 1.0, "capacity": 1.0,
                         "headroom": 0.0, "unit": "normalized cores", "passes": True},
                         "viable": True})
        over = self.analysis.local_constraints(0.3125, 4, 2, 0.5)
        self.assertEqual(over["processing"]["headroom"], -0.25)
        self.assertFalse(over["processing"]["passes"])
        self.assertFalse(over["viable"])

    def test_offload_constraints_identify_each_independent_failure(self):
        """Processing, preparation and explicit bandwidth can fail separately."""
        values = [0.125, 0.25, 4, 2, 2, 0.5, 1, 1, 8, 8]
        equal = self.analysis.offload_constraints(*values)
        names = ("worker_processing", "endpoint_preparation", "bandwidth")
        self.assertTrue(equal["viable"])
        for name in names:
            self.assertEqual(equal[name]["demand"], equal[name]["capacity"])
            self.assertEqual(equal[name]["headroom"], 0)
            self.assertTrue(equal[name]["passes"])
        self.assertEqual(equal["bandwidth"]["unit"], "decimal Mbps")
        for index, failed in ((0, "worker_processing"), (1, "endpoint_preparation"),
                              (8, "bandwidth")):
            changed = list(values)
            changed[index] *= 1.25
            with self.subTest(failed=failed):
                report = self.analysis.offload_constraints(*changed)
                self.assertEqual([name for name in names if not report[name]["passes"]],
                                 [failed])
                self.assertLess(report[failed]["headroom"], 0)
                self.assertFalse(report["viable"])

    def test_boolean_and_breakdown_match_independent_fixed_cases(self):
        """Fractional quotas, endpoint counts and simultaneous excess stay distinct."""
        for values, expected in (((0.125, 4, 2, 0.5), True),
                                 ((0.25, 8, 2, 0.5), False),
                                 ((0.125, 8, 4, 0.25), True)):
            with self.subTest(local=values):
                self.assertIs(self.analysis.local_viable(*values), expected)
                self.assertIs(self.analysis.local_constraints(*values)["viable"], expected)
        for values, expected, failed in (
                ((0.0625, 0.125, 8, 4, 4, 0.5, 2, 0.5, 4, 8), True, []),
                ((0.125, 0.25, 8, 4, 4, 0.5, 2, 0.5, 16, 8), False,
                 ["worker_processing", "endpoint_preparation", "bandwidth"]),
                ((0.125, 0.125, 8, 2, 4, 0.5, 2, 0.5, 8, 8), True, [])):
            with self.subTest(offload=values):
                report = self.analysis.offload_constraints(*values)
                self.assertIs(self.analysis.offload_viable(*values), expected)
                self.assertIs(report["viable"], expected)
                self.assertEqual([name for name in ("worker_processing", "endpoint_preparation",
                                                   "bandwidth") if not report[name]["passes"]],
                                 failed)

    def test_constraint_inputs_reject_nonpositive_bool_and_nonfinite_every_position(self):
        """Shared numeric admission applies to both public diagnostics and booleans."""
        for diagnostic, boolean, values in (
                (self.analysis.local_constraints, self.analysis.local_viable, [0.25, 4, 2, 0.5]),
                (self.analysis.offload_constraints, self.analysis.offload_viable,
                 [0.125, 0.25, 4, 2, 2, 0.5, 1, 1, 8, 8])):
            for index in range(len(values)):
                for bad in (True, False, 0, -1, float("nan"), float("inf")):
                    changed = list(values)
                    changed[index] = bad
                    with self.subTest(function=diagnostic.__name__, index=index, bad=bad):
                        for function in (diagnostic, boolean):
                            with self.assertRaises(ValueError):
                                function(*changed)

    def test_derived_overflow_rejects_instead_of_emitting_infinite_model_proof(self):
        """Finite inputs may overflow; the legacy inf<=inf result is not a proof."""
        for function, values in (
                (self.analysis.local_constraints, [1e308, 1e308, 1e308, 1e308]),
                (self.analysis.local_viable, [1e308, 1e308, 1e308, 1e308]),
                (self.analysis.offload_constraints,
                 [1e308, 0.25, 4, 2, 1e308, 1e308, 1, 1, 8, 8]),
                (self.analysis.offload_viable,
                 [1e308, 0.25, 4, 2, 1e308, 1e308, 1, 1, 8, 8])):
            with self.subTest(function=function.__name__), self.assertRaises(ValueError):
                function(*values)
        with self.assertRaises((ValueError, OverflowError)):
            self.analysis.local_constraints(10**10000, 1, 1, 1)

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
