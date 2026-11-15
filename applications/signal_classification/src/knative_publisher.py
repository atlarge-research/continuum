"""Finite one-in-flight R06 HTTP client with matched prediction and timing evidence."""
# The wire contract deliberately distinguishes bool from numeric values.
# pylint: disable=unidiomatic-typecheck

import argparse
import base64
from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import http.client
import json
import math
from pathlib import Path
import re
import signal
import sys
import threading
import time
from urllib.parse import urlsplit

if __package__:
    from . import protocol
else:
    import protocol  # pylint: disable=import-error

SOCKET_TIMEOUT_SECONDS = 5
REQUEST_DEADLINE_SECONDS = 30


class PublisherFailure(RuntimeError):
    """The caller retains the JSONL stream, including every completed and failed attempt."""


class RequestDeadline(PublisherFailure):
    """One absolute HTTP request allowance expired."""


def _timer_owner():
    if (threading.current_thread() is not threading.main_thread()
        or signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0)):
        raise PublisherFailure("Publisher needs the dedicated Linux main thread and request timer")


def _expired(_signum, _frame):
    raise RequestDeadline("Absolute signal request deadline expired")


@contextmanager
def _deadline():
    _timer_owner()
    previous = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, REQUEST_DEADLINE_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _route(route, host_header):
    protocol.require(type(route) is str and not any(ord(char) <= 32 for char in route),
                     "Invalid HTTP route")
    parsed = urlsplit(route)
    protocol.require(parsed.scheme == "http" and parsed.hostname and not parsed.username
        and not parsed.password and not parsed.query and not parsed.fragment
        and "?" not in route and "#" not in route and parsed.path == "/classify"
        and (parsed.port is None or 1 <= parsed.port <= 65535), "Unsupported HTTP route")
    protocol.require(host_header is None or type(host_header) is str
        and re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", host_header), "Invalid Host header")
    return parsed


def _remember_body(observation, body, complete):
    observation.update(body_base64=base64.b64encode(
        body[:protocol.MAX_RESPONSE_BYTES]).decode("ascii"), body_complete=complete,
        body_truncated=not complete or len(body) > protocol.MAX_RESPONSE_BYTES)


def _post(route, host_header, payload):
    parsed = _route(route, host_header)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port,
                                             timeout=SOCKET_TIMEOUT_SECONDS)
    observation = None
    body, complete = bytearray(), False
    try:
        headers = {"Content-Type": "application/json", "Connection": "close"}
        if host_header is not None:
            headers["Host"] = host_header
        connection.request("POST", parsed.path, body=payload, headers=headers)
        response = connection.getresponse()
        headers = response.getheaders()
        observation = {"status": response.status,
            "headers": [[name[:128], value[:1024]] for name, value in headers[:20]],
            "headers_truncated": len(headers) > 20 or any(
                len(name) > 128 or len(value) > 1024 for name, value in headers),
            "body_base64": "", "body_complete": False, "body_truncated": False}
        while len(body) <= protocol.MAX_RESPONSE_BYTES:
            chunk = response.read1(protocol.MAX_RESPONSE_BYTES + 1 - len(body))
            if not chunk:
                complete = response.length in (0, None)
                break
            body.extend(chunk)
            _remember_body(observation, body, False)
        _remember_body(observation, body, complete)
        lengths = [value for name, value in headers if name.lower() == "content-length"]
        types = [value for name, value in headers if name.lower() == "content-type"]
        protocol.require(response.status == 200, "HTTP invocation returned unsuccessful status")
        protocol.require(not any(name.lower() == "transfer-encoding" for name, _ in headers)
            and len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdigit()
            and len(lengths[0]) <= 10 and types == ["application/json"],
            "Unsupported HTTP response framing")
        protocol.require(0 < len(body) == int(lengths[0]) <= protocol.MAX_RESPONSE_BYTES,
                         "Truncated or oversized HTTP response")
        return bytes(body), observation
    except BaseException as error:
        if observation is not None:
            if isinstance(error, http.client.IncompleteRead):
                body.extend(error.partial[:protocol.MAX_RESPONSE_BYTES + 1 - len(body)])
            _remember_body(observation, body, complete)
            error.http = observation
        raise
    finally:
        connection.close()


def _inputs(reference_path, reference_sha256, tensors_path):
    fixture = protocol.load_fixture(reference_path, reference_sha256)
    references = protocol.decode_json(protocol.verified_file(
        reference_path, reference_sha256, 1024**2), 1024**2)["fixture"]
    maximum = len(fixture.samples) * protocol.TENSOR_BYTES
    with Path(tensors_path).open("rb") as stream:
        raw = stream.read(maximum + 1)
    protocol.require(len(raw) == maximum, "Complete ordered tensor fixture required")
    tensors = tuple(raw[index:index + protocol.TENSOR_BYTES]
                    for index in range(0, maximum, protocol.TENSOR_BYTES))
    for sample, tensor, reference in zip(fixture.samples, tensors, references):
        protocol.require(hashlib.sha256(tensor).hexdigest() == sample.tensor_sha256,
                         "Fixture tensor hash or order differs")
        # Check references before any HTTP effect as well as against actual responses later.
        identity = protocol.Identity("reference-check", sample.sample_id,
                                     fixture.model_sha256, sample.tensor_sha256)
        protocol.compare_reference(protocol.prediction(identity, reference["probability"], 0),
                                   reference)
    return fixture, references, tensors


def _write(output, kind, **fields):
    output.write(json.dumps({"schema_version": 1, "kind": kind, **fields},
                           sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n")
    output.flush()


def run_publisher(*, route, host_header, run_id, publisher_id, reference_path,
                  reference_sha256, tensors_path, count=32, frequency_hz=5, output):
    """Verify all assets first, then send one request at a time under finite deadlines."""
    # Explicit workload inputs belong to the existing single-component CLI interface.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    _timer_owner()
    _route(route, host_header)
    protocol.require(type(run_id) is str and re.fullmatch(r"[0-9a-f]{32}", run_id)
        and type(publisher_id) is str and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", publisher_id),
        "Invalid run or publisher identity")
    protocol.require(type(count) is int and 1 <= count <= 10000
        and type(frequency_hz) in (int, float) and math.isfinite(frequency_hz)
        and .1 <= frequency_hz <= 1000, "Invalid finite request count or offered frequency")
    fixture, references, tensors = _inputs(reference_path, reference_sha256, tensors_path)
    scope = {"run_id": run_id, "publisher_id": publisher_id,
             "reference_sha256": fixture.reference_sha256}
    numerator, denominator = float(frequency_hz).as_integer_ratio()
    started = time.monotonic_ns()
    _write(output, "start", **scope, input_set="r06-tomato-v1", requested=count,
        model_sha256=fixture.model_sha256, frequency_hz=frequency_hz, started_ns=started,
        wall_start_ns=time.time_ns(), route=route, host_header=host_header,
        connection_policy="one fresh HTTP connection and one in-flight request per invocation",
        request_deadline_seconds=REQUEST_DEADLINE_SECONDS)
    correct = 0
    for sequence in range(count):
        index = sequence % len(tensors)
        sample = fixture.samples[index]
        payload = protocol.encode_request(f"{run_id}:{publisher_id}:{sequence}", sample.sample_id,
                                           tensors[index], fixture)
        request = protocol.decode_request(payload, fixture)
        identity = asdict(request.identity)
        scheduled = started + sequence * 1000000000 * denominator // numerator
        delay = scheduled - time.monotonic_ns()
        if delay > 0:
            time.sleep(delay / 1000000000)
        _write(output, "attempt", **scope, **identity, sequence=sequence,
               scheduled_start_ns=scheduled, admitted_ns=time.monotonic_ns())
        actual = time.monotonic_ns()
        timing = {"scheduled_start_ns": scheduled, "actual_start_ns": actual,
                  "schedule_lag_ns": max(0, actual - scheduled)}
        http_observation = None
        try:
            with _deadline():
                raw, http_observation = _post(route, host_header, payload)
                result = protocol.decode_response(raw, request, fixture)
                protocol.compare_reference(result, references[index])
            completed = time.monotonic_ns()
            agrees = result.predicted_label == references[index]["dataset_label"]
            fields = asdict(result)
            del fields["identity"]
            _write(output, "completion", **scope, **identity, sequence=sequence, **timing,
                completed_ns=completed, round_trip_ns=completed - actual,
                reference_agrees=True, dataset_label_correct=agrees, **fields)
            correct += agrees
        except BaseException as error:
            try:
                _write(output, "failure", **scope, **identity, sequence=sequence, **timing,
                    failed_ns=time.monotonic_ns(), matched=sequence,
                    error_type=type(error).__name__, detail=str(error),
                    http=getattr(error, "http", http_observation))
            except BaseException as evidence_error:
                error.add_note("Failure JSONL could not be written: "
                               + type(evidence_error).__name__)
            if isinstance(error, Exception):
                raise PublisherFailure(
                    "Signal invocation failed; preserve partial JSONL") from error
            raise
    elapsed = time.monotonic_ns() - started
    summary = {"requested": count, "attempted": count, "matched": count,
        "reference_agreement": count, "dataset_label_correct": correct,
        "invocation_dataset_label_accuracy": correct / count,
        "elapsed_ns": elapsed, "achieved_rate_hz": count * 1000000000 / elapsed}
    _write(output, "summary", **scope, **summary)
    return summary


def main(argv=None):
    """Assets stay outside Git and are explicit, verified local inputs to the publisher."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("route", "run-id", "publisher-id", "references-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--host-header")
    parser.add_argument("--references", type=Path, required=True)
    parser.add_argument("--tensors", type=Path, required=True)
    parser.add_argument("--count", type=int, default=32)
    parser.add_argument("--frequency-hz", type=float, default=5)
    args = parser.parse_args(argv)
    run_publisher(route=args.route, host_header=args.host_header, run_id=args.run_id,
        publisher_id=args.publisher_id, reference_path=args.references,
        reference_sha256=args.references_sha256, tensors_path=args.tensors,
        count=args.count, frequency_hz=args.frequency_hz, output=sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
