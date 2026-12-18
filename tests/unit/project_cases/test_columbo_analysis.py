"""Check the Columbo catalog, instrumentation patch and project analysis command."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from modules.benchmarks.empty import analysis
from tests.unit.empty_clock_fixtures import digest, fixture


ROOT = Path(__file__).resolve().parents[3]


class ColumboAnalysisTests(unittest.TestCase):
    def canonical_hunk_sections(self, raw):
        """Check this artifact's three-line context and real-change hunk contract."""
        sections = {}
        current = None
        old_count = new_count = old_expected = new_expected = 0
        active = False
        hunk = []
        for line in raw.splitlines() + ["diff --git END"]:
            if line.startswith(("diff --git ", "@@ ")) and active:
                self.assertEqual((old_count, new_count), (old_expected, new_expected))
                changes = [i for i, operand in enumerate(hunk) if operand[0] in "+-"]
                self.assertTrue(changes, "context-only hunk has no source change")
                self.assertLessEqual(changes[0], 3, "noncanonical leading context")
                self.assertLessEqual(len(hunk) - changes[-1] - 1, 3,
                                     "noncanonical trailing context")
                active = False
            if line.startswith("diff --git a/"):
                current = line.split()[2][2:]
                sections[current] = []
            elif line.startswith("@@ "):
                match = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", line)
                self.assertIsNotNone(match)
                old_expected = int(match[2] or 1)
                new_expected = int(match[4] or 1)
                old_count = new_count = 0
                active = True
                hunk = []
            elif active:
                hunk.append(line)
                old_count += line.startswith((" ", "-"))
                new_count += line.startswith((" ", "+"))
                if line.startswith("+"):
                    sections[current].append(line[1:])
        return sections

    def test_corrected_patch_keeps_exact_scope_hunks_and_addressable_ids(self):
        raw = (ROOT / "projects/columbo/instrumentation/r03-correlated-v1.patch").read_text()
        sections = self.canonical_hunk_sections(raw)
        self.assertEqual(len(sections), 13)
        job = "\n".join(sections["pkg/controller/job/job_controller.go"])
        self.assertNotIn('"encoding/json"', job)
        self.assertIn("json.Marshal(continuumRecord)", job)
        container = "\n".join(sections["pkg/kubelet/kuberuntime/kuberuntime_container.go"])
        self.assertEqual(container.count("(&kubecontainer.ContainerID{"), 2)
        self.assertNotIn("(kubecontainer.ContainerID{", container)

    def test_patch_contract_rejects_context_only_and_asymmetric_hunks(self):
        header = "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
        fixtures = ["@@ -1,3 +1,3 @@\n a\n b\n c\n",
                    "@@ -18,8 +18,9 @@\n a\n b\n c\n d\n e\n+added\n f\n g\n h\n"]
        for hunk in fixtures:
            with self.subTest(hunk=hunk), self.assertRaises(AssertionError):
                self.canonical_hunk_sections(header + hunk)

    def test_corrected_patch_catalog_separates_failed_old_cohort(self):
        catalog = json.loads((ROOT / "projects/columbo/cases.json").read_bytes())
        record = catalog["correlated_instrumentation"]
        patch_bytes = (ROOT / "projects/columbo/instrumentation/r03-correlated-v1.patch").read_bytes()
        self.assertEqual(record["patch_sha256"], digest(patch_bytes))
        self.assertFalse(record["compiled"])
        self.assertFalse(record["Go_tests_executed"])
        self.assertFalse(record["build_qualified"])
        prior = record["compile_correction"]["previous_patch_attempt"]
        self.assertEqual(prior["patch_sha256"],
                         "9513c4680f1b123b1fda629569653fb6fe121ee73bfbf4d9b37b9965f1abd401")
        self.assertFalse(prior["all_selected_tests_complete"])
        self.assertFalse(prior["nine_component_build_reached"])
        self.assertEqual(prior["passing_packages"],
                         ["pkg/controller", "pkg/scheduler"])
        application = record["application_correction"]
        self.assertEqual(application["previous_patch_attempt"]["patch_sha256"],
                         "0f031d03cd6485d43e4b09612772cb2af302b350c465a2a46bfc7e08de2bb9f2")
        self.assertFalse(application["previous_patch_attempt"]["Go_executed"])
        self.assertFalse(application["previous_patch_attempt"]["tests_reached"])
        self.assertEqual(application["stock_GNU_validation"]["proof_sha256"],
                         "f09edb3010e074819e38f0e63b41679cc02caf51b6dd12c4abc32301982fe4e3")

    def test_catalog_preserves_the_exact_six_case_meanings(self):
        catalog = json.loads((ROOT / "projects/columbo/cases.json").read_bytes())
        self.assertEqual(catalog["case"], "r03-call-1")
        self.assertFalse(catalog["runtime_ready"])
        self.assertEqual([(x["marker"], x["column"]) for x in catalog["timings"]],
                         [(code, field) for code, field, _component in analysis.FIELDS])
        self.assertEqual(catalog["shape"]["cloud_nodes"], 2)
        self.assertEqual(catalog["shape"]["empty_workers"], 1)

    def test_json_ambiguity_rejected_and_normal_cli_only_emits_json(self):
        self.assertEqual(analysis.decode('{"finite":1e-7}'), {"finite": 1e-7})
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', "1e999", b'{"a":[-1e999]}'):
            with self.assertRaises(ValueError):
                analysis.decode(raw)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            raw = analysis.encode(manifest)
            path = root / "manifest.json"
            path.write_bytes(raw)
            command = [sys.executable, "-I", "-S", "-B", str(ROOT / "projects/columbo/analysis.py"),
                       "--manifest", str(path), "--sha256", digest(raw)]
            child = subprocess.run(command, cwd=root, capture_output=True, check=False, timeout=5)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stdout, analysis.encode(analysis.analyze(manifest, root)))
            result = json.loads(child.stdout)
            self.assertTrue(result["analysis_complete"])
            self.assertFalse(result["qualified"])
            held = {**manifest, "files": manifest["files"][:-1]}
            raw = analysis.encode(held)
            path.write_bytes(raw)
            child = subprocess.run(command[:-1] + [digest(raw)], cwd=root,
                                   capture_output=True, check=False, timeout=5)
            self.assertEqual(child.returncode, 1, child.stderr)
            self.assertEqual(child.stdout, analysis.encode(analysis.analyze(held, root)))
            self.assertFalse(json.loads(child.stdout)["analysis_complete"])
            child = subprocess.run(command[:-1] + ["0" * 64], cwd=root,
                                   capture_output=True, check=False, timeout=5)
            self.assertNotEqual(child.returncode, 0)
            self.assertEqual(child.stdout, b"")


if __name__ == "__main__":
    unittest.main()
