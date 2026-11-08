"""Sequential publisher evidence and bounded stdlib transport tests."""

# These tests exercise narrow internal transport and timer ownership boundaries.
# pylint: disable=protected-access

import dataclasses
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from application.image_classification.src import knative_protocol as protocol
from application.image_classification.src import knative_publisher as publisher
from tests.unit.test_knative_protocol import fixture, result


class Clock:
    """Advance only through explicit sleeps and fake request execution."""

    def __init__(self):
        self.now = 1000000000

    def monotonic_ns(self):
        """Return the controlled monotonic timestamp."""
        return self.now

    def sleep(self, seconds):
        """Advance pacing without actual waiting."""
        self.now += int(seconds * 1000000000)


class KnativePublisherTests(unittest.TestCase):
    """Successful completion records require actual exact response validation."""

    def setUp(self):
        # enterContext registers cleanup even when startup assertions fail.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        target = self.root / fixture().samples[0].context_path
        target.parent.mkdir(parents=True)
        target.write_bytes(b"jpeg")
        self.output = io.StringIO()
        self.clock = Clock()

    def run_publisher(self, **changes):
        """Invoke production publisher with explicit synthetic inputs."""
        values = {"route": "http://127.0.0.1/classify", "host_header": None,
                  "run_id": "run", "publisher_id": "endpoint", "fixture": fixture(),
                  "images_root": self.root, "count": 3, "frequency_hz": 5, "output": self.output}
        values.update(changes)
        with mock.patch.object(publisher.time, "monotonic_ns", self.clock.monotonic_ns), \
             mock.patch.object(publisher.time, "sleep", self.clock.sleep):
            return publisher.run_publisher(**values)

    def test_sequential_matches_pacing_and_summary(self):
        """Verify sequential matches pacing and summary."""
        active = 0
        maximum = 0
        identities = []

        def send(_route, _host, payload):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            req = protocol.decode_request(payload, fixture())
            identities.append(req.identity)
            self.clock.now += 300000000
            active -= 1
            return protocol.encode_response(result(req))

        with mock.patch.object(publisher, "_post", side_effect=send):
            summary = self.run_publisher()
        self.assertEqual(maximum, 1)
        self.assertEqual([value.sequence for value in identities], [0, 1, 2])
        self.assertEqual(summary.matched, 3)
        records = [json.loads(line) for line in self.output.getvalue().splitlines()]
        completed = [value for value in records if value["kind"] == "completion"]
        self.assertEqual([value["schedule_lag_ns"] for value in completed],
                         [0, 100000000, 200000000])
        self.assertTrue(all(value["round_trip_ns"] == 300000000 for value in completed))
        self.assertTrue(all(value["service_duration_ns"] == 5 for value in completed))
        self.assertEqual(records[-1]["kind"], "summary")

    def test_manifest_cycle_and_actual_wait(self):
        """Verify manifest cycle and actual wait."""
        source = fixture()
        second = dataclasses.replace(source.samples[0], sample_id="second",
                                     context_path="src/images/second.JPEG")
        (self.root / second.context_path).write_bytes(b"jpeg")
        source = dataclasses.replace(source, samples=(source.samples[0], second))
        seen = []

        def send(_route, _host, payload):
            req = protocol.decode_request(payload, source)
            seen.append(req.identity.sample_id)
            return protocol.encode_response(result(req))

        with mock.patch.object(publisher, "_post", side_effect=send):
            self.run_publisher(fixture=source)
        self.assertEqual(seen, [source.samples[0].sample_id, "second", source.samples[0].sample_id])
        self.assertEqual(self.clock.now, 1400000000)

    def test_mismatch_and_transport_failure_stop_next_dispatch(self):
        """Verify mismatch and transport failure stop next dispatch."""
        for effect in (OSError("transport"), lambda *_args: b"{}"):
            self.output = io.StringIO()
            with mock.patch.object(publisher, "_post", side_effect=effect) as send:
                with self.assertRaises(publisher.PublisherFailure):
                    self.run_publisher()
            self.assertEqual(send.call_count, 1)
            records = [json.loads(line) for line in self.output.getvalue().splitlines()]
            self.assertEqual([value["kind"] for value in records], ["start", "attempt", "failure"])

    def test_impossible_prediction_is_never_matched_or_dispatched_again(self):
        """The real publisher must stop before counting a correct-hash impossible class."""
        source = protocol.load_fixture(
            Path("application/image_classification/src/assets/inputs.json"))
        source = dataclasses.replace(source, samples=fixture().samples)

        def send(_route, _host, payload):
            req = protocol.decode_request(payload, source)
            value = dataclasses.replace(result(req), model_sha256=source.model_sha256,
                                        labels_sha256=source.labels_sha256)
            document = json.loads(protocol.encode_response(value))
            document["predictions"][-1]["class_index"] = 99999
            return json.dumps(document).encode()

        with mock.patch.object(publisher, "_post", side_effect=send) as transport:
            with self.assertRaises(publisher.PublisherFailure) as caught:
                self.run_publisher(fixture=source)
        self.assertIsInstance(caught.exception.__cause__, protocol.ProtocolError)
        self.assertEqual(transport.call_count, 1)
        records = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual([record["kind"] for record in records], ["start", "attempt", "failure"])
        self.assertEqual(records[-1]["matched"], 0)

    def test_all_inputs_verified_before_dispatch(self):
        """Verify all inputs verified before dispatch."""
        for change in ({"route": "http://name/path?query"}, {"host_header": "bad\r\nheader"},
                       {"count": True}, {"frequency_hz": float("nan")}):
            with mock.patch.object(publisher, "_post") as send:
                with self.assertRaises((ValueError, protocol.ProtocolError)):
                    self.run_publisher(**change)
                send.assert_not_called()
        (self.root / fixture().samples[0].context_path).write_bytes(b"wrong")
        with mock.patch.object(publisher, "_post") as send:
            with self.assertRaises(protocol.ProtocolError):
                self.run_publisher()
            send.assert_not_called()

    def test_symlink_and_escaping_inputs_rejected(self):
        """Verify symlink and escaping inputs rejected."""
        source = fixture()
        target = self.root / source.samples[0].context_path
        other = self.root / "other"
        other.write_bytes(b"jpeg")
        target.unlink()
        target.symlink_to(other)
        with self.assertRaises(protocol.ProtocolError):
            self.run_publisher()
        source = dataclasses.replace(source, samples=(dataclasses.replace(
            source.samples[0], context_path="../escape"),))
        with self.assertRaises(protocol.ProtocolError):
            self.run_publisher(fixture=source)

    def test_timer_ownership_and_handler_restoration(self):
        """Verify timer ownership and handler restoration."""
        previous = signal.getsignal(signal.SIGALRM)
        with publisher._request_deadline():
            self.assertNotEqual(signal.getsignal(signal.SIGALRM), previous)
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        with self.assertRaises(OSError):
            with publisher._request_deadline():
                raise OSError("failed")
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        signal.setitimer(signal.ITIMER_REAL, 60)
        try:
            with self.assertRaises(publisher.PublisherFailure):
                self.run_publisher()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        errors = []

        def nonmain():
            try:
                publisher._check_deadline_owner()
            except publisher.PublisherFailure as exc:
                errors.append(exc)

        thread = threading.Thread(target=nonmain)
        thread.start()
        thread.join(1)
        self.assertEqual(len(errors), 1)

    def test_transport_rejects_status_framing_and_truncation(self):
        """Verify transport rejects status framing and truncation."""
        response = mock.Mock(status=200)
        response.getheaders.return_value = [("Content-Type", "application/json"),
                                           ("Content-Length", "2")]
        response.read.return_value = b"{}"
        connection = mock.Mock()
        connection.getresponse.return_value = response
        with mock.patch.object(publisher.http.client, "HTTPConnection", return_value=connection):
            self.assertEqual(publisher._post("http://127.0.0.1/classify", None, b"{}"), b"{}")
            for status, headers, body in (
                    (302, [], b""), (200, [("Transfer-Encoding", "chunked")], b"{}"),
                    (200, [("Content-Type", "application/json"),
                           ("Content-Length", "9999999")], b""),
                    (200, [("Content-Type", "application/json"), ("Content-Length", "2")], b"{")):
                response.status, response.getheaders.return_value, response.read.return_value = (
                    status, headers, body)
                with self.assertRaises(publisher.PublisherFailure):
                    publisher._post("http://127.0.0.1/classify", None, b"{}")
        self.assertGreaterEqual(connection.close.call_count, 5)

    def test_actual_header_and_body_stall_deadline(self):
        """Actual blocked HTTP reads must stop at the absolute request deadline."""
        # A separate process supervises each real loopback transport deadline.
        script = '''
import socket, threading, time
from application.image_classification.src import knative_publisher as p
try:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
except PermissionError:
    raise SystemExit(77)
listener.listen(1)
def serve():
    conn, _ = listener.accept()
    with conn:
        conn.recv(65536)
        if BODY:
            conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\nContent-Length: 2\\r\\n\\r\\n{")
        time.sleep(2)
threading.Thread(target=serve, daemon=True).start()
p.REQUEST_DEADLINE_SECONDS = .15
started = time.monotonic()
try:
    with p._request_deadline():
        p._post("http://127.0.0.1:%s/classify" % listener.getsockname()[1], None, b"{}")
except p.RequestDeadline:
    assert time.monotonic() - started < 1
else:
    raise AssertionError("deadline did not interrupt transport")
finally:
    listener.close()
'''
        for body in (False, True):
            child = subprocess.run([sys.executable, "-c", "BODY=" + repr(body) + "\n" + script],
                                   capture_output=True, text=True, timeout=4, check=False)
            if child.returncode == 77:
                self.skipTest("Loopback sockets unavailable in this sandbox. Run the focused "
                              "unittest command in an environment admitting local loopback.")
            self.assertEqual(child.returncode, 0, child.stderr)

    def test_cancellation_identity_and_failure_evidence(self):
        """Retain original cancellation and exact failure identity without another request."""
        cancelled = KeyboardInterrupt("stop")
        with mock.patch.object(publisher, "_post", side_effect=cancelled) as send:
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.run_publisher()
        self.assertIs(caught.exception, cancelled)
        self.assertEqual(send.call_count, 1)
        record = json.loads(self.output.getvalue().splitlines()[-1])
        self.assertEqual(record["kind"], "failure")
        self.assertEqual(record["sequence"], 0)
        self.assertEqual(record["error_type"], "KeyboardInterrupt")

    def test_output_failure_does_not_mask_primary_cancellation(self):
        """An evidence write failure remains secondary to the actual cancellation."""
        cancelled = KeyboardInterrupt("stop")
        original = publisher._write

        def write(output, kind, **fields):
            if kind == "failure":
                raise OSError("evidence full")
            return original(output, kind, **fields)

        with mock.patch.object(publisher, "_post", side_effect=cancelled), \
             mock.patch.object(publisher, "_write", side_effect=write):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.run_publisher()
        self.assertIs(caught.exception, cancelled)
        self.assertTrue(any("OSError" in note for note in getattr(cancelled, "__notes__", [])))

    def test_wall_clock_does_not_affect_monotonic_roundtrip(self):
        """Wall clock attribution must never enter interval arithmetic."""
        def send(_route, _host, payload):
            req = protocol.decode_request(payload, fixture())
            self.clock.now += 200
            return protocol.encode_response(result(req))

        with mock.patch.object(publisher.time, "time_ns", return_value=-999999), \
             mock.patch.object(publisher, "_post", side_effect=send):
            self.run_publisher(count=1)
        records = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual(records[0]["wall_start_ns"], -999999)
        self.assertEqual(records[2]["round_trip_ns"], 200)


if __name__ == "__main__":
    unittest.main()
