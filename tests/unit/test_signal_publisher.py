"""Finite R06 client evidence over real HTTP, without TensorFlow or real assets."""

import base64
from dataclasses import replace
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import io
import json
from pathlib import Path
import signal
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from applications.signal_classification.src import knative_function, protocol
from modules.benchmarks.knative_signal_classification import measurements


class SignalPublisherTests(unittest.TestCase):
    """Only exact matches receive completion credit; every failure keeps partial evidence."""

    def setUp(self):
        try:
            self.publisher = importlib.import_module(
                "applications.signal_classification.src.knative_publisher")
        except ModuleNotFoundError:
            self.fail("The finite SIGNAL HTTP publisher is missing")
        self.temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tensors = [struct.pack("<1001f", *([index / 32] * 1001)) for index in range(32)]
        self.rows = [{"sample_id": f"tomato:{index + 1}:1", "dataset_label": int(index >= 16),
                      "tensor_sha256": hashlib.sha256(tensor).hexdigest(),
                      "probability": .75, "predicted_label": 1}
                     for index, tensor in enumerate(self.tensors)]
        self.reference = self.root / "completion.json"
        self.reference.write_text(json.dumps({"kind": "R06OfflineReferences",
            "model_sha256": "1" * 64, "recipe_sha256": protocol.RECIPE_SHA256,
            "fixture": self.rows}))
        self.digest = hashlib.sha256(self.reference.read_bytes()).hexdigest()
        self.fixture = protocol.load_fixture(self.reference, self.digest)
        self.tensor_path = self.root / "fixture.f32le"
        self.tensor_path.write_bytes(b"".join(self.tensors))
        self.output = io.StringIO()

    def run_client(self, route, **options):
        """Use explicit pinned inputs and an offered schedule quick enough for offline tests."""
        return self.publisher.run_publisher(route=route, host_header="signal.continuum.test",
            run_id="a" * 32, publisher_id="endpoint2_matthijs", reference_path=self.reference,
            reference_sha256=self.digest, tensors_path=self.tensor_path,
            output=self.output, **{"count": 32, "frequency_hz": 1000, **options})

    def server(self, scorer):
        """Exercise the existing initialized function's actual HTTP handling."""
        server = knative_function.make_server(("127.0.0.1", 0), scorer, self.fixture)
        return self.serve(server)

    def serve(self, server):
        """Keep actual local HTTP lifetime separate from inference and response selection."""
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/classify"

    def records(self):
        """Read exactly what a native Docker-log collector will receive."""
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def test_all_samples_match_over_real_http_with_separate_dataset_accuracy(self):
        """Reference agreement is 100% even when prediction accuracy on these labels is 50%."""
        scorer = Mock()
        scorer.classify.side_effect = lambda request: protocol.prediction(request.identity, .75, 0)
        route = self.server(scorer)
        summary = self.run_client(route)
        self.assertEqual(summary["matched"], 32)
        self.assertEqual(summary["reference_agreement"], 32)
        self.assertEqual(summary["dataset_label_correct"], 16)
        self.assertEqual(summary["invocation_dataset_label_accuracy"], .5)
        measured = measurements.extract(self.output.getvalue().encode(),
            references=measurements.load_references(self.reference, self.digest),
            run_id="a" * 32, publisher_id="endpoint2_matthijs", count=32, frequency_hz=1000,
            route=route,
            host_header="signal.continuum.test")
        self.assertEqual(measured["reference_agreement"], 32)
        self.assertEqual(measured["dataset_label_correct"], 16)
        rows = self.records()
        self.assertEqual(len(rows), 66)
        self.assertEqual((rows[0]["kind"], rows[-1]["kind"]), ("start", "summary"))
        for index in range(32):
            attempt, completion = rows[1 + index * 2:3 + index * 2]
            self.assertEqual((attempt["kind"], completion["kind"]), ("attempt", "completion"))
            self.assertEqual(completion["request_id"],
                             f'{"a" * 32}:endpoint2_matthijs:{index}')
            self.assertEqual(completion["sample_id"], self.rows[index]["sample_id"])
            self.assertEqual(completion["reference_sha256"], self.digest)
            self.assertEqual(completion["scheduled_start_ns"],
                             rows[0]["started_ns"] + index * 1000000)
            self.assertEqual(completion["round_trip_ns"],
                             completion["completed_ns"] - completion["actual_start_ns"])
            self.assertGreaterEqual(completion["service_duration_ns"], 0)
            self.assertEqual(scorer.classify.call_args_list[index].args[0].tensor,
                             self.tensors[index])

    def test_corrupt_last_tensor_is_rejected_before_any_request_or_start_record(self):
        """Preflight verifies the complete ordered fixture rather than just the first request."""
        self.tensor_path.write_bytes(b"".join(self.tensors[:-1]) + b"x" * 4004)
        scorer = Mock()
        with self.assertRaises(protocol.ProtocolError):
            self.run_client(self.server(scorer))
        scorer.classify.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")

    def test_reference_drift_never_receives_credit(self):
        """A valid matching HTTP reply outside the fixed score tolerance remains a failure."""
        scorer = Mock()
        scorer.classify.side_effect = lambda request: protocol.prediction(request.identity, .751, 0)
        with self.assertRaises(self.publisher.PublisherFailure):
            self.run_client(self.server(scorer), count=1)
        rows = self.records()
        self.assertEqual([row["kind"] for row in rows], ["start", "attempt", "failure"])
        self.assertEqual(rows[-1]["matched"], 0)

    def test_unmatched_http_200_and_bad_response_framing_preserve_native_response(self):
        """The client itself rejects an otherwise valid response for another invocation."""
        # Each peer receives its only request before the next subtest changes fault.
        # pylint: disable=cell-var-from-loop
        fixture = self.fixture
        for fault in ("identity", "duplicate-type", "oversized"):
            self.output = io.StringIO()

            class Handler(BaseHTTPRequestHandler):
                """An explicit faulty peer, bypassing the correctly strict function handler."""
                def log_message(self, format, *args):  # pylint: disable=redefined-builtin
                    """The assertion examines retained JSONL, rather than ambient server logs."""

                def do_POST(self):  # pylint: disable=invalid-name
                    """Return an intentionally wrong identity or malformed native HTTP reply."""
                    request = protocol.decode_request(self.rfile.read(
                        int(self.headers["Content-Length"])), fixture)
                    identity = (replace(request.identity, request_id="foreign")
                                if fault == "identity" else request.identity)
                    body = protocol.encode_response(protocol.prediction(identity, .75, 0))
                    if fault == "oversized":
                        body = b"x" * (protocol.MAX_RESPONSE_BYTES + 1)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    if fault == "duplicate-type":
                        self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            route = self.serve(HTTPServer(("127.0.0.1", 0), Handler))
            with self.subTest(fault=fault), self.assertRaises(self.publisher.PublisherFailure):
                self.run_client(route, count=1)
            failure = self.records()[-1]
            self.assertEqual(failure["kind"], "failure")
            self.assertEqual(failure["matched"], 0)
            self.assertEqual(failure["http"]["status"], 200)
            self.assertTrue(failure["http"]["body_base64"])
            self.assertEqual(failure["http"]["body_truncated"], fault == "oversized")

    def test_http_failure_preserves_actual_status_body_and_prior_completion(self):
        """An inference error on the second invocation leaves the first successful row intact."""
        scorer = Mock()

        def classify(request):
            if request.identity.request_id.endswith(":1"):
                raise RuntimeError("inference failed")
            return protocol.prediction(request.identity, .75, 0)

        scorer.classify.side_effect = classify
        with self.assertRaises(self.publisher.PublisherFailure):
            self.run_client(self.server(scorer), count=3)
        rows = self.records()
        self.assertEqual([row["kind"] for row in rows],
                         ["start", "attempt", "completion", "attempt", "failure"])
        self.assertEqual(rows[-1]["matched"], 1)
        self.assertEqual(rows[-1]["http"]["status"], 500)
        self.assertEqual(base64.b64decode(rows[-1]["http"]["body_base64"]),
                         b'{"error":"inference failed"}')

    def test_absolute_deadline_interrupts_real_http_with_no_response(self):
        """A peer that accepts the TCP connection cannot consume an unbounded request."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        release = threading.Event()

        def hold_response():
            connection, _address = listener.accept()
            with connection:
                connection.recv(8192)
                release.wait(2)

        thread = threading.Thread(target=hold_response)
        thread.start()
        started = time.monotonic()
        try:
            with patch.object(self.publisher, "REQUEST_DEADLINE_SECONDS", .05), \
                 self.assertRaises(self.publisher.PublisherFailure):
                self.run_client(f"http://127.0.0.1:{listener.getsockname()[1]}/classify", count=1)
        finally:
            release.set()
            thread.join(3)
            listener.close()
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.records()[-1]["error_type"], "RequestDeadline")
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_response_prefix_survives_timeout_and_broken_chunk_termination(self):
        """Received diagnostics remain evidence when the peer never completes its HTTP body."""
        # Join each peer before the next subtest changes its local socket and event.
        # pylint: disable=cell-var-from-loop
        for fault in ("timeout", "chunked-eof"):
            self.output = io.StringIO()
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            release = threading.Event()
            prefix = b"diagnostic-prefix"

            def incomplete_response(kind=fault):
                connection, _address = listener.accept()
                with connection:
                    connection.recv(8192)
                    framing = (b"Content-Length: 100\r\n" if kind == "timeout"
                               else b"Transfer-Encoding: chunked\r\n")
                    connection.sendall(b"HTTP/1.1 500 Server Error\r\n"
                        b"Content-Type: application/json\r\n" + framing + b"\r\n"
                        + (b"25\r\n" if kind == "chunked-eof" else b"") + prefix)
                    if kind == "timeout":
                        release.wait(2)

            thread = threading.Thread(target=incomplete_response)
            thread.start()
            try:
                with self.subTest(fault=fault), \
                     patch.object(self.publisher, "REQUEST_DEADLINE_SECONDS", .1), \
                     self.assertRaises(self.publisher.PublisherFailure):
                    self.run_client(f"http://127.0.0.1:{listener.getsockname()[1]}/classify",
                                    count=1)
            finally:
                release.set()
                thread.join(3)
                listener.close()
            response = self.records()[-1]["http"]
            self.assertEqual(response["status"], 500)
            self.assertEqual(base64.b64decode(response["body_base64"]), prefix)
            self.assertFalse(response["body_complete"])
            self.assertTrue(response["body_truncated"])

    def test_bad_options_and_existing_timer_fail_before_http(self):
        """Reject invalid identity/load and a timer owned by another operation."""
        for options in ({"count": True}, {"count": 10001}, {"frequency_hz": float("nan")},
                        {"frequency_hz": 0}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.run_client("http://127.0.0.1:1/classify", **options)
        signal.setitimer(signal.ITIMER_REAL, 30)
        try:
            with self.assertRaises(self.publisher.PublisherFailure):
                self.run_client("http://127.0.0.1:1/classify", count=1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        self.assertEqual(self.output.getvalue(), "")
