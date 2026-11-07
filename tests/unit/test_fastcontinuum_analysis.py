"""Offline project tests; synthetic observations are never figure evidence."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from modules.benchmarks import result_bundle
from modules.benchmarks.image_classification import measurements
from tests.unit.test_benchmark_result_bundle import _result


ROOT = Path(__file__).resolve().parents[2]


def load_project(name):
    """Load the file without requiring a Python package or executing its CLI."""
    path = ROOT / "projects" / name / "analysis.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture(directory):
    """Use the real bundle writer and native extractor, with fake log bytes only."""
    directory.mkdir(mode=0o700)
    run = _result()
    publisher = run["observed_images"][0]
    subscriber = dict(publisher, role="subscriber", vm_id=1)
    run["observed_images"].append(subscriber)
    run["resolved_inputs"] = {"frequency": 5, "duration": 2}
    run["counts"] = {"publisher.3.sent": 10, "publisher.3.received": 10,
                     "subscriber.processed": 10}
    run["placements"].append(dict(run["placements"][0], role="subscriber", vm_id=1))
    raw = {
        "publisher": b"".join(
            f"2026-01-01T00:00:{i:02d}Z Sending data (bytes): 100\n"
            f"2026-01-01T00:00:{i:02d}Z Preparation and preprocessing (ns): 5000000\n"
            f"2026-01-01T00:00:{i:02d}Z Latency (ns): 200000000\n".encode()
            for i in range(10)),
        "subscriber": b"".join(
            f"2026-01-01T00:00:{i:02d}Z [ForkPoolWorker-1] Latency (ns): 40000000\n"
            f"2026-01-01T00:00:{i:02d}Z [ForkPoolWorker-1] Processing (ns): 100000000\n"
            f"2026-01-01T00:00:{i:02d}Z [ForkPoolWorker-1] Queue wait (ns): 10000000\n".encode()
            for i in range(10)),
    }
    components = []
    artifacts = {}
    for image in run["observed_images"]:
        role = image["role"]
        path = role + ".stdout"
        (directory / path).write_bytes(raw[role])
        artifacts[path] = path
        components.append({"role": role, "vm_id": image["vm_id"], "image": image,
                           "container_id": "d" * 64, "artifact": path,
                           "raw": raw[role], "format": "docker"})
    samples, metadata, _ = measurements.extract(
        components, {"subscriber": 10, "publisher.3": 10}, configured_demand={
            "frequency_hz_per_publisher": 5, "duration_seconds": 2,
            "publisher_count": 1, "kind": "configured_nominal_demand_not_observed_offer_rate"})
    (directory / "samples.csv").write_bytes(samples)
    (directory / "measurement.json").write_text(json.dumps(metadata), encoding="utf-8")
    artifacts.update({"samples.csv": "samples.csv", "measurement.json": "measurement.json"})
    result_bundle.write_result_bundle(directory, result=run,
                                      expected_artifact_roles=tuple(artifacts),
                                      artifact_paths=artifacts)
    return run, metadata


def selection_fixture(root, analysis):
    """Synthetic pinned inputs exercise admission; no actual producer/backend claim."""
    run, metadata = fixture(root / "bundle")
    case = next(c for c in analysis.catalog()["cases"] if c["case"] == "r01-f05-cloud-ep1")
    protocol = {"case": case["case"], "source_sha256": case["current_source_SHA256"],
                "decisions": case["required_decisions"], "worker_processes": 4,
                "configured_demand": metadata["configured_demand"],
                "expected_component_counts": metadata["expected_component_counts"],
                **{key: run[key] for key in ("resolved_inputs", "placements", "observed_images")}}

    def receipt(name, value):
        raw = json.dumps(value).encode()
        (root / name).write_bytes(raw)
        return {"path": name, "sha256": hashlib.sha256(raw).hexdigest()}

    producers = {}
    for role in ("publisher", "subscriber"):
        names = ([f"src/images/ILSVRC2012_val_{i:08d}.JPEG" for i in range(1, 61)]
                 if role == "publisher" else ["src/model.tflite", "src/labels.txt"])
        names.append(f"src/{role}.py")
        files = {name: {"sha256": "e" * 64, "size": 1, "mode": "0644"} for name in names}
        expected = {"kind": "ContinuumClassificationBuildInputs", "schema_version": 1,
                    "role": role, "platform": "linux/amd64", "files": files,
                    "producer_git": {"revision": "f" * 40}}
        expected_ref = receipt(role + "-expected.json", expected)
        observed = {"kind": "ContinuumClassificationBuildObservation", "schema_version": 1,
                    "role": role, "expected_sha256": expected_ref["sha256"], "status": "observed",
                    "image": {key: run["observed_images"][0][key]
                              for key in ("manifest_digest", "config_digest")}}
        producers[role] = {"expected": expected_ref,
                           "observed": receipt(role + "-observed.json", observed),
                           "producer_revision": "f" * 40, "files": files}
    result_sha = hashlib.sha256((root / "bundle/result.json").read_bytes()).hexdigest()
    evidence = {"run_id": run["run_id"], "result_sha256": result_sha,
                "lock_sha256": run["lock_sha256"], "protocol": protocol}
    chosen = {"protocol": protocol,
              "protocol_sha256": hashlib.sha256(json.dumps(
                  protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
              "repetitions": 1, "metrics": ["service_ms", "rtt_ms", "load_percent"],
              "runs": [{"directory": "bundle", "run_id": run["run_id"],
                        "result_sha256": result_sha, "evidence": receipt("evidence.json", evidence),
                        "producers": producers}]}
    return {"schema_version": 1, "cases": {case["case"]: chosen}}, chosen


class FastcontinuumAnalysisTests(unittest.TestCase):
    """Check catalog, mathematical definitions, native integrity and refusal gates."""

    def setUp(self):
        self.analysis = load_project("fastcontinuum-2023")

    def test_exact_catalog_and_no_serverless(self):
        """Every catalog source matches actual retained bytes."""
        catalog = self.analysis.catalog()
        self.assertEqual(len(catalog["cases"]), 68)
        self.assertEqual({f: sum(c["figure"] == f for c in catalog["cases"])
                          for f in (4, 5, 6)}, {4: 4, 5: 9, 6: 55})
        for case in catalog["cases"]:
            source = ROOT / case["source"]
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),
                             case["current_source_SHA256"])
            self.assertFalse(case["runtime_ready"])

    def test_equal_samples_are_not_deduplicated_and_trim_is_marginal(self):
        """Duplicate numbers are observations; tiny or invalid series are unavailable."""
        result = self.analysis.summarize([10] * 10, worker=False)
        self.assertEqual(result, {"raw_count": 10, "retained_count": 9,
                                  "mean": 10.0, "std_ddof0": 0.0})
        self.assertEqual(self.analysis.summarize([1000001, 1000002], worker=True)["mean"],
                         1.0)
        with self.assertRaises(ValueError):
            self.analysis.summarize([1])
        for values in ([1, -1], [1, float("nan")], [True, 1]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.analysis.summarize(values)

    def test_preserved_plan_mathematical_vectors(self):
        """Use the approved 20-sample, load and three-run synthetic expectations."""
        summary = self.analysis.summarize([i * 1000000 for i in range(20)], worker=True)
        self.assertEqual(summary["retained_count"], 17)
        self.assertEqual(summary["mean"], 9)
        self.assertAlmostEqual(summary["std_ddof0"], 4.898979485566356)
        self.assertAlmostEqual(self.analysis.load_percent(140, 2, 5, 2), 70)
        repeats = self.analysis.aggregate_runs([("a", 10), ("b", 20), ("c", 30)], 3)
        self.assertEqual(repeats["mean"], 20)
        self.assertAlmostEqual(repeats["std_ddof0"], 8.16496580927726)

    def test_historical_residual_negative_is_derived_not_queue(self):
        """Preserve the source formula without claiming a measured queue."""
        result = self.analysis.historical_residual(40, 100, 200, 5)
        self.assertEqual(result["derived_queue_residual_ms"], -15)
        self.assertEqual(result["derived_communication_residual_ms"], 110)
        self.assertIn("unpaired", result["qualification"])

    def test_load_is_demand_over_capacity_not_cpu_or_offer_rate(self):
        """Demand can exceed estimated capacity."""
        self.assertEqual(self.analysis.load_percent(100, 4, 5, 8), 100)
        self.assertEqual(self.analysis.load_percent(100, 4, 5, 16), 200)
        with self.assertRaises(ValueError):
            self.analysis.load_percent(0, 4, 5, 8)

    def test_load_counts_require_positive_integers_and_frequency_can_be_fractional(self):
        """Concurrency and publisher cardinality are counts, not quotas or rates."""
        for invalid in (0.5, 2.0, True, False, 0, -1, "2", None):
            for field in ("processes", "publishers"):
                with self.subTest(invalid=invalid, field=field):
                    arguments = {"service_ms": 100, "processes": 2,
                                 "frequency": 2.5, "publishers": 2}
                    arguments[field] = invalid
                    with self.assertRaisesRegex(ValueError, "positive integer"):
                        self.analysis.load_percent(**arguments)
        self.assertEqual(self.analysis.load_percent(100, 2, 2.5, 2), 25)
        self.assertEqual(self.analysis.aggregate_runs([("a", 25), ("b", 25)], 2),
                         {"runs": 2, "mean": 25, "std_ddof0": 0})

    def test_rehashed_fractional_process_selection_preserves_valid_local_metrics(self):
        """Actual source-bound selection marks invalid capacity unavailable only."""
        for invalid in (0.5, 2.0, True):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection, chosen = selection_fixture(root, self.analysis)
                chosen["protocol"]["worker_processes"] = invalid
                chosen["protocol_sha256"] = hashlib.sha256(json.dumps(
                    chosen["protocol"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                run = chosen["runs"][0]
                evidence_path = root / run["evidence"]["path"]
                evidence = json.loads(evidence_path.read_bytes())
                evidence["protocol"] = chosen["protocol"]
                evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
                run["evidence"]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                report = self.analysis.analyze(selection, root)
                case = next(c for c in report["cases"] if c["case"] in selection["cases"])
                self.assertFalse(case["observations_complete"])
                self.assertEqual(case["metrics"]["rtt_ms"]["mean"], 200)
                self.assertEqual(case["metrics"]["service_ms"]["mean"], 100)
                self.assertEqual(case["unavailable_metrics"], {"load_percent": ["pilot-01"]})

    def test_runs_equal_weight_std_and_duplicates(self):
        """Run IDs establish repetitions, never the number of endpoint samples."""
        result = self.analysis.aggregate_runs([("run-a", 1), ("run-b", 3)], 2)
        self.assertEqual(result, {"runs": 2, "mean": 2.0, "std_ddof0": 1.0})
        for values, count in (([("a", 1), ("a", 1)], 2), ([("a", 1)], 3)):
            with self.assertRaises(ValueError):
                self.analysis.aggregate_runs(values, count)

    def test_native_reextraction_moved_bundle_preserves_equal_ordinals(self):
        """Portable bundle authentication survives moving its directory."""
        with tempfile.TemporaryDirectory() as temporary:
            original = Path(temporary) / "original"
            fixture(original)
            moved = Path(temporary) / "moved"
            original.rename(moved)
            result, metadata, rows = self.analysis.read_measurements(moved)
            self.assertEqual(result["run_id"], "pilot-01")
            self.assertFalse(metadata["study_data_complete"])
            queue = [r for r in rows if r["metric"] == "queue_wait"]
            self.assertEqual(len(queue), 10)
            self.assertEqual([int(r["ordinal"]) for r in queue], list(range(1, 11)))

    def test_rehashed_forged_parsed_samples_still_fail_native_comparison(self):
        """Rehashing a fabricated CSV does not make it agree with the native bytes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "bundle"
            fixture(root)
            samples = root / "samples.csv"
            samples.write_bytes(samples.read_bytes().replace(b"10000000", b"90000000"))
            receipt = json.loads((root / "result.json").read_bytes())
            receipt["artifacts"]["samples.csv"].update(
                size=samples.stat().st_size,
                sha256="sha256:" + hashlib.sha256(samples.read_bytes()).hexdigest())
            (root / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "native"):
                self.analysis.read_measurements(root)

    def test_metric_specific_clock_and_queue_requirements(self):
        """Missing direct queue or synchronization is not a local RTT veto."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "bundle"
            fixture(root)
            _, metadata, rows = self.analysis.read_measurements(root)
            self.assertEqual(self.analysis.metric_values(metadata, rows, "service_ms"), [100])
            self.assertEqual(self.analysis.metric_values(metadata, rows, "rtt_ms"), [200])
            self.assertEqual(self.analysis.metric_values(metadata, rows, "queue_ms"), [10])
            with self.assertRaisesRegex(ValueError, "clock"):
                self.analysis.metric_values(metadata, rows, "one_way_ms")
            damaged = copy.deepcopy(metadata)
            damaged["series"]["subscriber.queue_wait"]["complete"] = False
            self.assertEqual(self.analysis.metric_values(damaged, rows, "rtt_ms"), [200])
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.analysis.metric_values(damaged, rows, "queue_ms")

    def test_empty_selection_accounts_every_case_and_refuses_figures(self):
        """Unknown cases fail; known missing cases remain explicitly counted."""
        report = self.analysis.analyze({"schema_version": 1, "cases": {}}, Path("."))
        self.assertEqual(len(report["cases"]), 68)
        self.assertTrue(all(c["status"] == "missing" for c in report["cases"]))
        self.assertFalse(hasattr(self.analysis, "plot"))
        with self.assertRaisesRegex(ValueError, "Unknown"):
            self.analysis.analyze({"schema_version": 1, "cases": {"invented": {}}}, Path("."))

    def test_metric_complete_source_bound_packet_keeps_backend_gate_open(self):
        """Synthetic consistent inputs cannot bypass actual physical qualification."""
        with tempfile.TemporaryDirectory() as temporary:
            selection, _ = selection_fixture(Path(temporary), self.analysis)
            report = self.analysis.analyze(selection, Path(temporary))
            selected = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertTrue(selected["observations_complete"])
            self.assertEqual(selected["metrics"]["rtt_ms"]["mean"], 200)
            self.assertEqual(selected["status"], "incomplete")
            self.assertIn("qualification_held", selected["reasons"][0])

    def test_selection_mismatches_are_incomplete_never_silent_drop(self):
        """Adversarial changes leave a visible incomplete case."""
        changes = {
            "result": lambda c: c["runs"][0].update(result_sha256="0" * 64),
            "identity": lambda c: c["runs"][0].update(run_id="wrong"),
            "missing_source": lambda c: c["runs"][0]["producers"].pop("publisher"),
            "data": lambda c: c["runs"][0]["producers"]["publisher"]["files"].clear(),
            "repetition": lambda c: c.update(repetitions=2),
            "duplicate": lambda c: (c.update(repetitions=2), c["runs"].append(c["runs"][0])),
            "unknown_metric": lambda c: c.update(metrics=["cpu_usage"]),
            "source": lambda c: c["protocol"].update(source_sha256="0" * 64),
        }
        for name, change in changes.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                selection, chosen = selection_fixture(Path(temporary), self.analysis)
                change(chosen)
                report = self.analysis.analyze(selection, Path(temporary))
                selected = next(c for c in report["cases"] if c["case"] in selection["cases"])
                self.assertEqual(selected["status"], "incomplete")
                self.assertFalse(selected.get("observations_complete", False))
                self.assertTrue(selected["reasons"])

    def test_unavailable_one_way_does_not_hide_valid_local_rtt(self):
        """Selecting a cross-clock metric cannot veto valid local-clock observations."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            chosen["metrics"] = ["rtt_ms", "one_way_ms"]
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertEqual(case["metrics"]["rtt_ms"]["mean"], 200)
            self.assertEqual(case["unavailable_metrics"], {"one_way_ms": ["pilot-01"]})

    def test_native_count_expectations_cannot_disagree_with_nominal_duration(self):
        """Native series expectations are recomputed from the configured demand."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            # Rewrite both parsed/native-derived expectation metadata and its result hash.
            # All actual rows still have ten samples, but nominal demand now claims twenty.
            metadata_path = root / "bundle/measurement.json"
            metadata = json.loads(metadata_path.read_bytes())
            metadata["configured_demand"]["duration_seconds"] = 4
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
            manifest_path = root / "bundle/result.json"
            manifest = json.loads(manifest_path.read_bytes())
            manifest["artifacts"]["measurement.json"].update(
                size=metadata_path.stat().st_size,
                sha256="sha256:" + hashlib.sha256(metadata_path.read_bytes()).hexdigest())
            manifest["resolved_inputs"]["duration"] = 4
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            protocol = chosen["protocol"]
            protocol["configured_demand"]["duration_seconds"] = 4
            protocol["resolved_inputs"]["duration"] = 4
            chosen["protocol_sha256"] = hashlib.sha256(json.dumps(
                protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            run = chosen["runs"][0]
            run["result_sha256"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            evidence_path = root / run["evidence"]["path"]
            evidence = json.loads(evidence_path.read_bytes())
            evidence.update(protocol=protocol, result_sha256=run["result_sha256"])
            evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            run["evidence"]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertFalse(case.get("observations_complete", False))

    def test_receipt_links_and_changed_bytes_rejected(self):
        """Every supplemental receipt must have safe paths and exact selected bytes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "real.json").write_text("{}", encoding="utf-8")
            (root / "link.json").symlink_to("real.json")
            for path, sha in (("link.json", hashlib.sha256(b"{}").hexdigest()),
                              ("real.json", "0" * 64), ("../outside", "0" * 64)):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    self.analysis.pinned_json(root, {"path": path, "sha256": sha})

    def test_run_directory_is_contained_under_selection(self):
        """An absolute run directory cannot bypass project selection containment."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection, chosen = selection_fixture(root, self.analysis)
            chosen["runs"][0]["directory"] = str(root / "bundle")
            report = self.analysis.analyze(selection, root)
            case = next(c for c in report["cases"] if c["case"] in selection["cases"])
            self.assertFalse(case.get("observations_complete", False))

    def test_cli_emits_inventory_without_overwriting_and_has_no_plotting_mode(self):
        """The actual usable entrypoint writes an incomplete report with a clear exit."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selection = root / "selection.json"
            selection.write_text('{"schema_version":1,"cases":{}}', encoding="utf-8")
            output = root / "report.json"
            self.assertEqual(self.analysis.main([str(selection), str(output)]), 2)
            self.assertEqual(len(json.loads(output.read_bytes())["cases"]), 68)
            with self.assertRaises(FileExistsError):
                self.analysis.main([str(selection), str(output)])
