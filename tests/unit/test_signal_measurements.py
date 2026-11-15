"""Independently account for finite signal predictions without ML or downloaded assets."""

from copy import deepcopy
from dataclasses import asdict
import hashlib
import importlib
import json
from pathlib import Path
import tempfile
import unittest

from applications.signal_classification.src import protocol


class SignalMeasurementsTests(unittest.TestCase):
    """Forged completion flags cannot replace actual model, identity and timing checks."""

    def setUp(self):
        self.measurements = importlib.import_module(
            "modules.benchmarks.knative_signal_classification.measurements")
        temporary = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temporary.cleanup)
        self.reference_path = Path(temporary.name) / "references.json"
        self.references = [{"sample_id": f"tomato:{index + 1}:1",
            "tensor_sha256": hashlib.sha256(str(index).encode()).hexdigest(),
            "dataset_label": int(index >= 16), "probability": .75, "predicted_label": 1}
            for index in range(32)]
        self.write_references()
        self.run_id, self.publisher_id = "a" * 32, "endpoint2_test"
        self.route, self.host = "http://192.168.190.2:31080/classify", "signal.continuum.test"
        self.count, self.frequency = 32, 5
        self.records = self.make_records()

    def write_references(self):
        """Use a tiny balanced model reference independent of any native library."""
        self.reference_path.write_text(json.dumps({"kind": "R06OfflineReferences",
            "model_sha256": "1" * 64, "recipe_sha256": protocol.RECIPE_SHA256,
            "fixture": self.references}))
        self.digest = hashlib.sha256(self.reference_path.read_bytes()).hexdigest()

    def make_records(self):
        """Construct an explicit single-flight schedule with predictable 50% label accuracy."""
        scope = {"run_id": self.run_id, "publisher_id": self.publisher_id,
                 "reference_sha256": self.digest}
        records = [{"schema_version": 1, "kind": "start", **scope,
            "input_set": "r06-tomato-v1", "model_sha256": "1" * 64,
            "requested": self.count, "frequency_hz": self.frequency,
            "started_ns": 1000, "wall_start_ns": 1000000,
            "route": self.route, "host_header": self.host,
            "connection_policy":
                "one fresh HTTP connection and one in-flight request per invocation",
            "request_deadline_seconds": 30}]
        for sequence in range(self.count):
            sample = self.references[sequence % 32]
            identity = protocol.Identity(f"{self.run_id}:{self.publisher_id}:{sequence}",
                sample["sample_id"], "1" * 64, sample["tensor_sha256"])
            scheduled = 1000 + sequence * 200000000
            shared = {"schema_version": 1, **scope, **asdict(identity),
                      "sequence": sequence, "scheduled_start_ns": scheduled}
            records.append({**shared, "kind": "attempt", "admitted_ns": scheduled + 1})
            response = json.loads(protocol.encode_response(protocol.prediction(identity, .75, 7)))
            records.append({**shared, **response, "kind": "completion",
                "actual_start_ns": scheduled + 2, "completed_ns": scheduled + 12,
                "round_trip_ns": 10, "schedule_lag_ns": 2,
                "reference_agrees": True, "dataset_label_correct": sample["dataset_label"] == 1})
        elapsed = (self.count - 1) * 200000000 + 20
        correct = sum(self.references[index % 32]["dataset_label"] == 1
                      for index in range(self.count))
        records.append({"schema_version": 1, "kind": "summary", **scope,
            "requested": self.count, "attempted": self.count, "matched": self.count,
            "reference_agreement": self.count, "dataset_label_correct": correct,
            "invocation_dataset_label_accuracy": correct / self.count,
            "elapsed_ns": elapsed, "achieved_rate_hz": self.count * 1e9 / elapsed})
        return records

    def extract(self, raw=None):
        """Supply operator expectations independently of what the publisher declares."""
        if raw is None:
            raw = ("\n".join(json.dumps(row) for row in self.records) + "\n").encode()
        references = self.measurements.load_references(self.reference_path, self.digest)
        return self.measurements.extract(raw, references=references, run_id=self.run_id,
            publisher_id=self.publisher_id, count=self.count, frequency_hz=self.frequency,
            route=self.route, host_header=self.host)

    def test_all_predictions_recomputed_and_accuracy_separate(self):
        """Model agreement and dataset-label correctness are independent counts."""
        measured = self.extract()
        self.assertEqual((measured["matched"], measured["reference_agreement"]), (32, 32))
        self.assertEqual(measured["dataset_label_correct"], 16)
        self.assertEqual(measured["invocation_dataset_label_accuracy"], .5)
        self.assertEqual(measured["round_trip_ns"], [10] * 32)
        self.assertEqual(measured["service_duration_ns"], [7] * 32)

    def test_repeated_fixture_and_group_aggregation_count_invocations(self):
        """A repeated first sample contributes another invocation, rather than a unique sample."""
        self.count = 33
        self.records = self.make_records()
        measured = self.extract()
        self.assertEqual(measured["dataset_label_correct"], 16)
        counts, metrics = self.measurements.combine({2: measured, 3: measured},
            endpoint_ids=(2, 3), count=33, controller_elapsed_ns=7000000000)
        self.assertEqual(counts["reference_agreement"], 66)
        self.assertEqual(counts["dataset_label_correct"], 32)
        self.assertEqual(metrics["invocation_dataset_label_accuracy"], 32 / 66)

    def test_cli_float_frequency_matches_integer_configuration(self):
        """Argparse's 5.0 and a resolved configuration's 5 describe the same schedule."""
        self.records[0]["frequency_hz"] = 5.0
        self.assertEqual(self.extract()["matched"], 32)
        self.records[0]["frequency_hz"] = True
        with self.assertRaises(ValueError):
            self.extract()

    def test_identity_prediction_timing_and_summary_corruption_are_rejected(self):
        """A complete-looking stream still needs matching independent expectations."""
        original = deepcopy(self.records)
        faults = [(0, "reference_sha256", "f" * 64), (0, "model_sha256", "2" * 64),
            (0, "requested", True), (0, "request_deadline_seconds", 31),
            (1, "request_id", "foreign"), (1, "sequence", False),
            (2, "sample_id", self.references[1]["sample_id"]),
            (2, "probability", .8), (2, "probability_f32le", "00000000"),
            (2, "reference_agrees", False), (2, "dataset_label_correct", True),
            (2, "round_trip_ns", 11), (2, "schedule_lag_ns", 0),
            (3, "admitted_ns", 1000), (4, "scheduled_start_ns", 1001),
            (-1, "dataset_label_correct", 32), (-1, "reference_agreement", True),
            (-1, "invocation_dataset_label_accuracy", 1), (-1, "elapsed_ns", 1),
            (-1, "achieved_rate_hz", float("nan"))]
        for index, key, value in faults:
            with self.subTest(index=index, key=key):
                self.records = deepcopy(original)
                self.records[index][key] = value
                with self.assertRaises(ValueError):
                    self.extract()

    def test_missing_reordered_failed_and_duplicate_json_rows_are_rejected(self):
        """Neither partial failure streams nor ambiguous JSON receive completion credit."""
        original = deepcopy(self.records)
        for fault in ("missing", "reordered", "failure", "duplicate", "extra"):
            with self.subTest(fault=fault):
                self.records = deepcopy(original)
                if fault == "missing":
                    del self.records[2]
                elif fault == "reordered":
                    self.records[1:3] = reversed(self.records[1:3])
                elif fault == "failure":
                    self.records[2]["kind"] = "failure"
                elif fault == "extra":
                    self.records.append(self.records[-1])
                raw = "\n".join(json.dumps(row) for row in self.records).encode()
                if fault == "duplicate":
                    raw = raw.replace(b'"schema_version": 1',
                                      b'"schema_version": 1, "schema_version": 1', 1)
                with self.assertRaises(ValueError):
                    self.extract(raw)

    def test_reference_hash_score_label_and_balance_are_checked(self):
        """Explicit hashes, balanced sample selection and score/class consistency are required."""
        self.reference_path.write_bytes(self.reference_path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.extract()
        original = deepcopy(self.references)
        for key, value in (("probability", float("inf")), ("probability", .25),
                           ("dataset_label", 1), ("predicted_label", True)):
            with self.subTest(key=key, value=value):
                self.references = deepcopy(original)
                self.references[0][key] = value
                self.write_references()
                with self.assertRaises(ValueError):
                    self.extract()


if __name__ == "__main__":
    unittest.main()
