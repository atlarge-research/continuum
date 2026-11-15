"""Reject incomplete, reordered or substituted HTTP publisher completions."""

from copy import deepcopy
from dataclasses import asdict
import json
import unittest

from application.image_classification.src import knative_protocol as protocol
from modules.benchmarks.knative_image_classification import measurements
from modules.benchmarks.knative_image_classification.measurements import extract
from tests.unit.test_knative_protocol import fixture, result


def records():
    """Supply two complete single-flight requests with independent monotonic intervals."""
    source = fixture()
    output = [{"schema_version": 1, "kind": "start", "run_id": "run",
        "publisher_id": "endpoint1", "input_set": source.input_set,
        "manifest_sha256": source.manifest_sha256, "requested": 2, "frequency_hz": 5,
        "started_ns": 1000000000, "wall_start_ns": 2000000000,
        "route": "http://192.0.2.1:31080/classify", "host_header": "classify.scope.example.com",
        "connection_policy": "one fresh HTTP connection per invocation"}]
    for sequence in range(2):
        identity = protocol.RequestIdentity("run", "endpoint1", sequence,
            source.samples[0].sample_id, source.input_set, source.manifest_sha256,
            source.samples[0].sha256)
        scheduled = 1000000000 + sequence * 200000000
        output.append({**asdict(identity), "kind": "attempt", "schema_version": 1,
                       "scheduled_start_ns": scheduled, "admitted_ns": scheduled})
        response = asdict(result(protocol.ClassificationRequest(identity, b"")))
        response.pop("identity")
        output.append({**asdict(identity), **response, "schema_version": 1, "kind": "completion",
            "scheduled_start_ns": scheduled, "actual_start_ns": scheduled + 1,
            "schedule_lag_ns": 1, "completed_ns": scheduled + 1001,
            "round_trip_ns": 1000})
    output.append({"schema_version": 1, "kind": "summary", "run_id": "run",
        "publisher_id": "endpoint1", "requested": 2, "attempted": 2, "matched": 2,
        "elapsed_ns": 300000000, "achieved_rate_hz": 2e9 / 300000000})
    return output


def parse(rows):
    """Use the exact selected invocation, fixture, route and requested schedule."""
    return extract("\n".join(json.dumps(row) for row in rows).encode(), fixture=fixture(),
        run_id="run", publisher_id="endpoint1", count=2, frequency_hz=5,
        route="http://192.0.2.1:31080/classify", host_header="classify.scope.example.com")


class KnativeClassificationMeasurementsTests(unittest.TestCase):
    """Portable counts require exact invocation identity and coherent local durations."""

    def test_group_retains_each_endpoint_and_uses_only_controller_window_for_group_rate(self):
        """A summed publisher rate cannot stand in for measured group throughput."""
        first = parse(records())
        second = deepcopy(first)
        second.update(elapsed_ns=400000000, achieved_rate_hz=5)
        counts, metrics = measurements.combine({3: first, 4: second}, endpoint_ids=(3, 4),
                                               count=2, controller_elapsed_ns=1000000000)
        self.assertEqual(counts["requested"], 4)
        self.assertEqual(counts["matched"], 4)
        self.assertEqual(counts["publisher-4.matched"], 2)
        self.assertEqual(metrics["publisher-4.achieved_rate_hz"], 5)
        self.assertEqual(metrics["controller_group_achieved_rate_hz"], 4)
        self.assertEqual(metrics["round_trip_ns_mean"], 1000)

    def test_group_rejects_missing_extra_or_incomplete_endpoint(self):
        """Every planned participant must contribute its entire verified finite result."""
        first = parse(records())
        incomplete = {**first, "matched": 1}
        for group in ({3: first}, {3: first, 4: first, 5: first},
                      {3: first, 4: incomplete}):
            with self.subTest(group=group), self.assertRaises(ValueError):
                measurements.combine(group, endpoint_ids=(3, 4), count=2,
                                     controller_elapsed_ns=1000000000)

    def test_complete_matched_requests_preserve_roundtrip_and_service_durations(self):
        """Report only endpoint-local and function-local intervals."""
        value = parse(records())
        self.assertEqual(value["matched"], 2)
        self.assertEqual(value["round_trip_ns"], [1000, 1000])
        self.assertEqual(value["service_duration_ns"], [5, 5])
        self.assertAlmostEqual(value["achieved_rate_hz"], 2e9 / 300000000)

    def test_missing_duplicate_or_reordered_completion_is_rejected(self):
        """Partial logs never become a completed workload by trusting their summary."""
        original = records()
        for rows in (original[:-1], original[:2] + original[3:],
                     original[:3] + [original[2]] + original[3:],
                     original[:2] + [original[4]] + original[3:]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                parse(rows)

    def test_wrong_identity_model_schedule_and_nonfinite_predictions_are_rejected(self):
        """The collector independently verifies what the publisher counted."""
        for changes in ({"sequence": 1}, {"publisher_id": "other"},
                        {"input_sha256": "f" * 64}, {"model_sha256": "f" * 64},
                        {"round_trip_ns": -1}, {"round_trip_ns": 999},
                        {"schedule_lag_ns": 0}, {"scheduled_start_ns": 1},
                        {"schema_version": True}):
            rows = records()
            rows[2].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse(rows)
        rows = records()
        rows[2]["predictions"][0]["score"] = float("nan")
        with self.assertRaises(ValueError):
            parse(rows)

    def test_false_summary_route_and_overlapping_invocations_are_rejected(self):
        """A numerical rate alone cannot establish the selected single-flight protocol."""
        original = records()
        for index, changes in ((-1, {"matched": 1}), (-1, {"achieved_rate_hz": 1000}),
                               (0, {"host_header": "foreign.example.com"}),
                               (3, {"admitted_ns": 1000000002})):
            rows = deepcopy(original)
            rows[index].update(changes)
            with self.subTest(index=index, changes=changes), self.assertRaises(ValueError):
                parse(rows)

    def test_early_start_cannot_be_hidden_by_zero_schedule_lag(self):
        """Every request must wait for its offered schedule as well as its predecessor."""
        rows = records()
        rows[3]["admitted_ns"] = 1000002000
        rows[4].update(actual_start_ns=1000002001, completed_ns=1000003001,
                       round_trip_ns=1000, schedule_lag_ns=0)
        with self.assertRaisesRegex(ValueError, "timing"):
            parse(rows)
