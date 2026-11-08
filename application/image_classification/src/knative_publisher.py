"""Sequential image HTTP publisher with matched outcomes and explicit timing."""
# JSON and tensor contracts deliberately require exact builtin types.
# pylint: disable=unidiomatic-typecheck


import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import http.client
import json
import math
import os
from pathlib import Path, PurePosixPath
import signal
import stat
import sys
import threading
import time
from urllib.parse import urlsplit

from application.image_classification.src import knative_protocol as protocol

SOCKET_TIMEOUT_SECONDS = 5
REQUEST_DEADLINE_SECONDS = 30


class PublisherFailure(RuntimeError):
    """An invocation failed and its partial JSONL evidence remains with the caller."""


class RequestDeadline(PublisherFailure):
    """The main-thread absolute request deadline expired."""


@dataclass(frozen=True)
class PublisherSummary:
    """Finite requested and matched counts with an endpoint-local elapsed interval."""

    requested: int
    attempted: int
    matched: int
    elapsed_ns: int
    achieved_rate_hz: float


def _check_deadline_owner():
    if threading.current_thread() is not threading.main_thread():
        raise PublisherFailure("Publisher requires the dedicated Linux main thread")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise PublisherFailure("Publisher requires exclusive request timer ownership")


def _deadline_signal(_signum, _frame):
    raise RequestDeadline("Absolute HTTP request deadline expired")


@contextmanager
def _request_deadline():
    _check_deadline_owner()
    previous = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _deadline_signal)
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
                      and "?" not in route and "#" not in route, "Unsupported HTTP route")
    protocol.require(parsed.port is None or 1 <= parsed.port <= 65535, "Invalid HTTP port")
    if host_header is not None:
        protocol.require(type(host_header) is str and 0 < len(host_header) <= 253
                          and all(32 < ord(char) < 127 for char in host_header)
                          and all(char.isalnum() or char in ".-:[]" for char in host_header),
                          "Invalid ingress Host header")
    return parsed


def _post(route, host_header, payload):
    parsed = _route(route, host_header)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port,
                                            timeout=SOCKET_TIMEOUT_SECONDS)
    try:
        headers = {"Content-Type": "application/json", "Connection": "close"}
        if host_header is not None:
            headers["Host"] = host_header
        connection.request("POST", parsed.path or "/", body=payload, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise PublisherFailure("HTTP invocation returned an unsuccessful status")
        headers = response.getheaders()
        lengths = [value for key, value in headers if key.lower() == "content-length"]
        types = [value for key, value in headers if key.lower() == "content-type"]
        if any(key.lower() == "transfer-encoding" for key, _value in headers):
            raise PublisherFailure("Unsupported HTTP transfer encoding")
        if (types != ["application/json"] or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()
                or len(lengths[0]) > 10):
            raise PublisherFailure("Unsupported HTTP response framing")
        length = int(lengths[0])
        if not 0 < length <= protocol.MAX_RESPONSE_BYTES:
            raise PublisherFailure("HTTP response exceeds byte limit")
        payload = response.read(protocol.MAX_RESPONSE_BYTES + 1)
        if len(payload) != length:
            raise PublisherFailure("Truncated or oversized HTTP response")
        return payload
    finally:
        connection.close()


def _images(images_root, fixture):
    root = Path(images_root).resolve(strict=True)
    images = []
    for sample in fixture.samples:
        relative = PurePosixPath(sample.context_path)
        protocol.require(not relative.is_absolute() and ".." not in relative.parts
                          and str(relative) == sample.context_path, "Invalid fixture path")
        candidate = root / sample.context_path
        resolved = candidate.resolve(strict=True)
        protocol.require(resolved.is_relative_to(root) and resolved == candidate,
                          "Fixture file escapes its canonical root")
        descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            protocol.require(stat.S_ISREG(info.st_mode) and info.st_size == sample.size,
                              "Fixture file type or size mismatch")
            payload = stream.read(protocol.MAX_JPEG_BYTES + 1)
        protocol.require(0 < len(payload) == sample.size <= protocol.MAX_JPEG_BYTES
                          and hashlib.sha256(payload).hexdigest() == sample.sha256,
                          "Fixture JPEG bytes mismatch")
        images.append(payload)
    protocol.require(bool(images), "Empty fixture")
    return tuple(images)


def _write(output, kind, **fields):
    output.write(json.dumps({"schema_version": 1, "kind": kind, **fields}, sort_keys=True,
                            allow_nan=False, separators=(",", ":")) + "\n")
    output.flush()


def run_publisher(*, route: str, host_header: str | None, run_id: str, publisher_id: str,
                  fixture: protocol.FixtureIdentity, images_root: Path, count: int,
                  frequency_hz: float, output) -> PublisherSummary:
    """Send one request at a time and preserve exact partial outcomes on failure.

    The caller owns the dedicated Linux process, output retention and whole-process supervision.
    images_root is the prepared context root containing each declared src/images path.
    """
    _check_deadline_owner()
    _route(route, host_header)
    protocol.require(type(count) is int and 1 <= count <= 1000000, "Invalid request count")
    protocol.require(type(frequency_hz) in (int, float) and math.isfinite(frequency_hz)
                      and frequency_hz > 0, "Invalid offered frequency")
    images = _images(images_root, fixture)
    identity = protocol.RequestIdentity(run_id, publisher_id, 0, fixture.samples[0].sample_id,
                                        fixture.input_set, fixture.manifest_sha256,
                                        fixture.samples[0].sha256)
    protocol.encode_request(identity, images[0], fixture)
    numerator, denominator = float(frequency_hz).as_integer_ratio()
    started = time.monotonic_ns()
    _write(output, "start", run_id=run_id, publisher_id=publisher_id,
           input_set=fixture.input_set, manifest_sha256=fixture.manifest_sha256,
           requested=count, frequency_hz=frequency_hz, started_ns=started,
           wall_start_ns=time.time_ns(), route=route, host_header=host_header,
           connection_policy="one fresh HTTP connection per invocation")
    matched = 0
    for sequence in range(count):
        sample = fixture.samples[sequence % len(fixture.samples)]
        identity = protocol.RequestIdentity(run_id, publisher_id, sequence, sample.sample_id,
                                            fixture.input_set, fixture.manifest_sha256,
                                            sample.sha256)
        payload = protocol.encode_request(identity, images[sequence % len(fixture.samples)],
                                          fixture)
        request = protocol.ClassificationRequest(identity, images[sequence % len(fixture.samples)])
        scheduled = started + sequence * 1000000000 * denominator // numerator
        delay = scheduled - time.monotonic_ns()
        if delay > 0:
            time.sleep(delay / 1000000000)
        _write(output, "attempt", **asdict(identity), scheduled_start_ns=scheduled,
               admitted_ns=time.monotonic_ns())
        actual = time.monotonic_ns()
        timing = {"scheduled_start_ns": scheduled, "actual_start_ns": actual,
                  "schedule_lag_ns": max(0, actual - scheduled)}
        try:
            with _request_deadline():
                response = _post(route, host_header, payload)
                result = protocol.decode_response(response, request, fixture)
            completed = time.monotonic_ns()
            _write(output, "completion", **asdict(identity), **timing, completed_ns=completed,
                   round_trip_ns=completed - actual, service_duration_ns=result.service_duration_ns,
                   model_sha256=result.model_sha256, labels_sha256=result.labels_sha256,
                   predictions=[asdict(value) for value in result.predictions])
        except BaseException as exc:
            try:
                _write(output, "failure", **asdict(identity), **timing,
                       failed_ns=time.monotonic_ns(), error_type=type(exc).__name__,
                       matched=matched)
            except BaseException as evidence_error:
                exc.add_note("Failure evidence could not be written. "
                             + type(evidence_error).__name__)
            if isinstance(exc, Exception):
                raise PublisherFailure("Image invocation failed. Preserve partial JSONL.") from exc
            raise
        matched += 1
    elapsed = time.monotonic_ns() - started
    summary = PublisherSummary(count, count, matched, elapsed,
                               matched * 1000000000 / elapsed if elapsed else 0.0)
    _write(output, "summary", run_id=run_id, publisher_id=publisher_id, **asdict(summary))
    return summary


def main(argv=None) -> int:
    """Write invocation evidence to stdout for collection by the future runtime adapter."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", required=True)
    parser.add_argument("--host-header")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--publisher-id", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--images-root", type=Path, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--frequency-hz", type=float, required=True)
    args = parser.parse_args(argv)
    run_publisher(route=args.route, host_header=args.host_header, run_id=args.run_id,
                  publisher_id=args.publisher_id, fixture=protocol.load_fixture(args.manifest),
                  images_root=args.images_root, count=args.count, frequency_hz=args.frequency_hz,
                  output=sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
