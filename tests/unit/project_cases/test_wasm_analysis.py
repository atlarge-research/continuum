"""R12 synthetic raw consistency fixtures, with no runtime or density qualification."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "wasm_analysis", ROOT / "projects/wasm-memory/analysis.py")
analysis = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analysis)


def catalog():
    return json.loads((ROOT / "projects/wasm-memory/cases.json").read_bytes())


def source(role, text, name=None):
    raw = text.encode()
    return {"role": role, "name": name or role + ".csv", "raw": raw,
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def evidence(density=10, arm="crun-wamr"):
    image = catalog()["provenance"]["workloads"]["python" if arm.endswith("python") else "wasm"]["leaf_digest"]
    return {"run_id": "synthetic-only", "synthetic": True, "arm": arm,
            "density": density, "pass": "memory", "repetition": 1,
            "source_commit": analysis.SOURCE_COMMIT, "artifact_cohort_sha256": "a" * 64,
            "source_proof_sha256": "b" * 64, "runtime_sha256": "c" * 64,
            "library_sha256": ["d" * 64], "image_digest": image,
            "worker": "worker", "node_uid": "node", "boot_id": "boot", "job_uid": "job",
            "cpu_pin": True, "placement_proof_sha256": "e" * 64,
            "kernel_limits_proof_sha256": "f" * 64,
            "origin_ns": 1, "origin_clock_id": "clock", "origin_proof_sha256": "1" * 64,
            "window_start_ns": 100, "window_end_ns": 200,
            "clock_id": "clock", "clock_proof_sha256": "2" * 64,
            "baseline_proof_sha256": "3" * 64, "memory_coverage_sha256": "4" * 64,
            "concurrency_proof_sha256": "5" * 64,
            "kubernetes_memory_proof_sha256": "6" * 64, "free_memory_proof_sha256": "7" * 64,
            "pods": [{"uid": "pod-" + str(i), "owner_uid": "job", "container_id": "container-" + str(i),
                      "node_uid": "node", "image_digest": image, "restarts": 0,
                      "containers": 1, "running": True, "application_start_ns": 50}
                     for i in range(density)]}


def inputs():
    return [source("legacy-kubernetes", "timestamp,worker_cpu,worker_memory\n100,15,1Gi\n190,16,512Mi\n"),
            source("legacy-free", "timestamp,cpu-used (%),memory-used (%),free memory (KB)\n100,1,20,12345\n190,2,21,12000\n")]


class WasmAnalysisTests(unittest.TestCase):
    def test_exact_matrix_provenance_and_defensive_copy(self):
        original = catalog()
        value = analysis.load_catalog(original)
        self.assertEqual(len(value["cases"]), 27)
        self.assertEqual(sum(row["pods"] == 400 for row in value["cases"]), 9)
        self.assertTrue(value["shape"]["cpu_pin"])
        self.assertEqual(len(value["provenance"]["recovered_nine"]), 9)
        self.assertEqual(len(value["provenance"]["companions"]), 4)
        value["shape"]["cpu_pin"] = False
        self.assertTrue(original["shape"]["cpu_pin"])

    def test_catalog_omission_extra_density_cpu_and_provenance_reject(self):
        for change in ("missing", "duplicate", "density", "cpu", "cpu-missing", "source", "artifact"):
            value = catalog()
            if change == "missing": value["cases"].pop()
            elif change == "duplicate": value["cases"][-1] = value["cases"][0]
            elif change == "density": value["cases"][0]["pods"] = 20
            elif change == "cpu": value["shape"]["cpu_pin"] = False
            elif change == "cpu-missing": value["shape"].pop("cpu_pin")
            elif change == "source": value["provenance"]["source_commit"] = "0" * 40
            else: value["provenance"]["recovered_nine"]["runc"]["sha256"] = "0" * 64
            with self.subTest(change=change), self.assertRaises(ValueError):
                analysis.load_catalog(value)

    def test_raw_units_rows_hashes_and_producer_defects_preserved(self):
        value = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", inputs(), evidence())
        self.assertEqual(value["observations"][0]["rows"][0]["worker_memory_bytes"], 1024 ** 3)
        self.assertEqual(value["observations"][0]["rows"][1]["worker_memory_bytes"], 512 * 1024 ** 2)
        self.assertEqual(value["observations"][1]["rows"][0]["cells"][-1], "12345")
        self.assertIsNone(value["observations"][1]["rows"][0]["free_memory_bytes"])
        self.assertEqual(value["observations"][0]["rows"][0]["raw"], "100,15,1Gi")
        self.assertIn("producer-sleeps-elapsed", value["holds"])
        self.assertIn("free-unit-unproved", value["holds"])
        self.assertFalse(value["qualified"])
        self.assertFalse(value["scientific_qualified"])
        self.assertFalse(value["runtime_ready"])
        self.assertEqual(value, analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", inputs(), evidence()))

    def test_stripped_memory_and_irregular_cadence_are_not_repaired(self):
        rows = inputs()
        rows[0] = source("legacy-kubernetes", "timestamp,worker_cpu,worker_memory\n100,15,1000\n190,15,1001\n")
        value = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", rows, evidence())
        self.assertIsNone(value["observations"][0]["rows"][0]["worker_memory_bytes"])
        self.assertIn("legacy-memory-unit-stripped", value["holds"])
        self.assertEqual(value["observations"][0]["intervals_ns"], [90])

    def test_malformed_duplicate_nonfinite_negative_timestamp_and_units_hold(self):
        samples = ["timestamp,worker_cpu,worker_memory\n100,NaN,1Mi\n",
                   "timestamp,worker_cpu,worker_memory\n-1,1,1Mi\n",
                   "timestamp,worker_cpu,worker_memory\n100,1,1GB\n",
                   "timestamp,worker_cpu,worker_memory\n100,1,-1Mi\n",
                   "timestamp,worker_cpu,worker_memory\n100,1,1Mi\n100,2,1Mi\n",
                   "timestamp,worker_cpu,worker_cpu\n100,1,2\n"]
        for text in samples:
            with self.subTest(text=text):
                result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010",
                                              [source("legacy-kubernetes", text)], evidence())
                self.assertFalse(result["raw_consistent"])
                self.assertFalse(result["analysis_complete"])

    def test_all_required_current_evidence_is_explicit(self):
        keys = ("node_uid", "boot_id", "source_proof_sha256", "runtime_sha256", "cpu_pin",
                "placement_proof_sha256", "kernel_limits_proof_sha256", "origin_ns",
                "clock_proof_sha256", "memory_coverage_sha256", "concurrency_proof_sha256")
        for key in keys:
            value = evidence()
            value.pop(key)
            with self.subTest(key=key):
                result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", inputs(), value)
                self.assertFalse(result["evidence_consistent"])
                self.assertFalse(result["qualified"])

    def test_400th_pod_restart_wrong_worker_owner_and_container_hold(self):
        for change in ("missing", "restart", "node", "owner", "container", "image", "start", "pin"):
            value = evidence(400)
            if change == "missing": value["pods"].pop()
            elif change == "restart": value["pods"][-1]["restarts"] = 1
            elif change == "node": value["pods"][-1]["node_uid"] = "foreign"
            elif change == "owner": value["pods"][-1]["owner_uid"] = "foreign"
            elif change == "container": value["pods"][-1]["container_id"] = value["pods"][0]["container_id"]
            elif change == "image": value["pods"][-1]["image_digest"] = "sha256:" + "0" * 64
            elif change == "start": value["pods"][-1]["application_start_ns"] = 201
            else: value["cpu_pin"] = False
            with self.subTest(change=change):
                result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods400", inputs(), value)
                self.assertFalse(result["evidence_consistent"])

    def test_positive_fixture_is_only_internal_consistency(self):
        value = analysis.analyze_run(catalog(), "r12-crun-wamr-pods400", inputs(), evidence(400))
        self.assertTrue(value["evidence_consistent"], value["holds"])
        self.assertTrue(value["synthetic"])
        self.assertFalse(value["analysis_complete"])
        self.assertFalse(value["scientific_qualified"])

    def test_unanimous_foreign_owner_and_missing_job_do_not_supply_ownership(self):
        for change in ("foreign", "missing"):
            value = evidence()
            if change == "foreign":
                for pod in value["pods"]:
                    pod["owner_uid"] = "foreign"
            else:
                value.pop("job_uid")
            with self.subTest(change=change):
                result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", inputs(), value)
                self.assertFalse(result["evidence_consistent"])

    def test_input_hash_file_line_row_aggregate_caps(self):
        original = inputs()
        bad = copy.deepcopy(original)
        bad[0]["sha256"] = "0" * 64
        self.assertFalse(analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", bad, evidence())["raw_consistent"])
        for name, limit in (("FILE_CAP", 1), ("TOTAL_CAP", 10), ("LINE_CAP", 5), ("ROW_CAP", 1)):
            with self.subTest(name=name), patch.object(analysis, name, limit):
                self.assertFalse(analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", original, evidence())["raw_consistent"])

    def test_raw_file_boundary_and_output_omission_keep_exact_source_references(self):
        rows = [dict(inputs()[index % 2], name=str(index) + ".csv") for index in range(32)]
        result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", rows, evidence())
        self.assertTrue(result["raw_consistent"])
        self.assertFalse(analysis.analyze_run(catalog(), "r12-crun-wamr-pods010",
                                             rows + [dict(rows[0], name="extra")], evidence())["raw_consistent"])
        with patch.object(analysis, "OUTPUT_CAP", 1000):
            result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", inputs(), evidence())
        self.assertTrue(result["observations_omitted"])
        self.assertEqual(result["sources"][0]["sha256"], inputs()[0]["sha256"])

    def test_window_requires_admitted_samples_from_each_required_source(self):
        for outside in ("both-before", "both-after", "kubernetes", "free", "bracketing-gap"):
            rows = inputs()
            for index, row in enumerate(rows):
                change = outside.startswith("both") or outside == "bracketing-gap"
                change = change or outside == ("kubernetes" if index == 0 else "free")
                if change:
                    times = (10, 20) if outside == "both-before" else (
                        (50, 250) if outside == "bracketing-gap" else (1000, 2000))
                    text = row["raw"].decode().replace("\n100,", "\n" + str(times[0]) + ",")
                    text = text.replace("\n190,", "\n" + str(times[1]) + ",")
                    rows[index] = source(row["role"], text, row["name"])
            with self.subTest(outside=outside):
                result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", rows, evidence())
                self.assertTrue(result["raw_consistent"])
                self.assertFalse(result["evidence_consistent"])
                self.assertTrue(any("window/source coverage" in hold for hold in result["holds"]))
                for observation, original in zip(result["observations"], rows):
                    self.assertEqual(observation["sha256"], original["sha256"])
                    self.assertEqual(len(observation["rows"]), 2)
                    self.assertEqual(observation["rows"][0]["raw"],
                                     original["raw"].decode().splitlines()[1])
                self.assertFalse(result["qualified"])

    def test_inclusive_window_sample_is_necessary_not_continuous_coverage(self):
        rows = inputs()
        # Large irregular gaps remain raw. Only an actual sample in the window is required here.
        rows[0] = source("legacy-kubernetes", "timestamp,worker_cpu,worker_memory\n10,1,1Mi\n100,2,1Mi\n9000,3,1Mi\n")
        rows[1] = source("legacy-free", "timestamp,cpu-used (%),memory-used (%),free memory (KB)\n20,1,2,3\n200,2,3,4\n8000,3,4,5\n")
        result = analysis.analyze_run(catalog(), "r12-crun-wamr-pods010", rows, evidence())
        self.assertTrue(result["raw_consistent"])
        self.assertTrue(result["evidence_consistent"], result["holds"])
        self.assertFalse(any("window/source coverage" in hold for hold in result["holds"]))
        self.assertIn("producer-sleeps-elapsed", result["holds"])
        self.assertFalse(result["analysis_complete"])
        self.assertFalse(result["scientific_qualified"])

    def test_matrix_requires_full_cases_pass_repetition_and_cohort(self):
        runs = []
        for case in catalog()["cases"]:
            runs.append(analysis.analyze_run(catalog(), case["id"], inputs(), evidence(case["pods"], case["arm"])))
        result = analysis.analyze_matrix(catalog(), runs)
        self.assertEqual(result["missing_cases"], [])
        self.assertTrue(result["matrix_consistent"])
        self.assertFalse(result["qualified"])
        for change in ("missing", "duplicate", "cohort", "pass", "repetition", "runtime", "arm", "pods"):
            changed = copy.deepcopy(runs)
            if change == "missing": changed.pop()
            elif change == "duplicate": changed.append(changed[0])
            elif change == "cohort": changed[-1]["cohort"]["artifact_cohort_sha256"] = "0" * 64
            elif change == "pass": changed[-1]["pass"] = "startup"
            elif change == "repetition": changed[-1]["repetition"] = 2
            elif change == "runtime": changed[-1]["cohort"]["runtime_sha256"] = "0" * 64
            elif change == "arm": changed[-1]["arm"] = "foreign"
            else: changed[-1]["pods"] = 10
            with self.subTest(change=change):
                self.assertFalse(analysis.analyze_matrix(catalog(), changed)["matrix_consistent"])


if __name__ == "__main__":
    unittest.main()
