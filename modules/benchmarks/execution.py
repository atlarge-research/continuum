"""Shared raw capture and portable benchmark execution evidence."""

from __future__ import annotations

import hashlib
import logging
import os
import selectors
import subprocess
import tempfile
import time
from dataclasses import dataclass

from modules.benchmarks.result_bundle import load_result_bundle, write_result_bundle

_ROOT_ARTIFACTS = {"experiment.lock": "experiment_lock.json"}


def docker_image_matches(record, reference, manifest_digest, config_digest):
    """Check an inspected local image against its verified leaf, config and platform."""
    return (
        reference in record["RepoDigests"] and record["Os"] == "linux"
        and record["Architecture"] == "amd64"
        and record["Id"] in {config_digest, manifest_digest}
    )


def owned_docker_container_matches(record, cid, name, labels, reference, image_id):
    """Check exact container identity and ownership before workload-specific policy."""
    config = record["Config"]
    return (
        record["Id"] == cid and record["Name"] == f"/{name}"
        and config["Image"] == reference and record["Image"] == image_id
        and all(config["Labels"].get(key) == value for key, value in labels.items())
    )


@dataclass(frozen=True)
class BenchmarkExecution:
    """Workload evidence and cleanup, before coordinator deployment teardown."""

    procedure_id: str
    resolved_inputs: dict
    expected_artifact_roles: tuple[str, ...]
    artifacts: dict
    images: tuple[dict, ...]
    placements: tuple[dict, ...]
    counts: dict
    metrics: dict
    status: str
    detail: str | None
    cleanup: str
    cleanup_detail: str | None


class BenchmarkFailure(RuntimeError):
    """A failed benchmark carrying whatever its owned lifecycle observed."""

    def __init__(self, evidence):
        fallback = evidence.status
        if fallback == "succeeded" and evidence.cleanup != "succeeded":
            fallback = f"workload cleanup {evidence.cleanup}"
        super().__init__(evidence.detail or evidence.cleanup_detail or fallback)
        self.evidence = evidence


class CaptureFailure(RuntimeError):
    """Incomplete bounded child streams retained when capture cannot return normally."""

    def __init__(self, cause, output, error):
        # TimeoutExpired includes the local SSH arguments, including identity file paths.
        super().__init__("Scoped benchmark command timed out"
                         if isinstance(cause, subprocess.TimeoutExpired) else str(cause))
        self.stdout = output
        self.stderr = error


def capture(argv, payload, timeout, *, stream_limit=32 * 1024 * 1024, stdout_limit=None):
    """Collect bounded raw child streams with one command deadline and exact child cleanup."""
    deadline = time.monotonic() + timeout
    data = [bytearray(), bytearray()]
    limits = (stdout_limit if stdout_limit is not None else stream_limit, stream_limit)
    with tempfile.TemporaryFile() as request, selectors.DefaultSelector() as selector:
        if payload:
            request.write(payload)
            request.seek(0)
        with subprocess.Popen(
            argv, stdin=request, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={},
        ) as child:
            try:
                selector.register(child.stdout, selectors.EVENT_READ, 0)
                selector.register(child.stderr, selectors.EVENT_READ, 1)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Scoped benchmark SSH command timed out")
                    for key, _events in selector.select(remaining):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        stream = data[key.data]
                        remaining_bytes = limits[key.data] - len(stream)
                        if len(chunk) > remaining_bytes:
                            stream.extend(chunk[:remaining_bytes])
                            raise RuntimeError("Scoped benchmark command output exceeded its limit")
                        stream.extend(chunk)
                code = child.wait(timeout=max(0, deadline - time.monotonic()))
            except Exception as error:
                raise CaptureFailure(error, bytes(data[0]), bytes(data[1])) from error
            finally:
                if child.poll() is None:
                    child.kill()
    return code, bytes(data[0]), bytes(data[1])


def publish_completion(completion, *, procedure_id, expected_artifact_roles, missing_detail, label):
    """Publish portable procedure evidence after coordinator deployment teardown."""
    primary = completion.primary_failure
    evidence = completion.benchmark
    if isinstance(primary, BenchmarkFailure):
        evidence = primary.evidence
    mismatch = None
    if isinstance(evidence, BenchmarkExecution) and evidence.procedure_id != procedure_id:
        mismatch = (
            f"Expected {procedure_id} evidence, received {evidence.procedure_id}"
        )
        evidence = None
    if not isinstance(evidence, BenchmarkExecution):
        evidence = BenchmarkExecution(
            procedure_id, {}, expected_artifact_roles, {}, (), (), {}, {},
            "execution_failed", str(primary) if primary else mismatch or missing_detail,
            "not_started", None,
        )
    outcome = {"status": evidence.status, "detail": evidence.detail}
    if primary is not None and not isinstance(primary, BenchmarkFailure):
        outcome = {"status": "execution_failed", "detail": str(primary)}
    elif primary is None and completion.phase_completed != "benchmark":
        outcome = {"status": "execution_failed", "detail": "Benchmark phase did not complete"}
    if mismatch is not None and outcome["detail"] != mismatch:
        outcome = {"status": "execution_failed", "detail": f"{outcome['detail']}; {mismatch}"}
    requested = getattr(completion, "delete_requested", True)
    explicit_teardown = getattr(completion, "deployment_teardown", None)
    if type(requested) is not bool:
        raise ValueError("Benchmark completion requires a boolean delete policy")
    if explicit_teardown is not None and completion.cleanup != "verified" and primary is None:
        outcome = {"status": "execution_failed", "detail": "Retained resource cleanup unverified"}
    teardown = completion.teardown_failure
    teardown_status = "succeeded" if completion.cleanup == "verified" and not teardown else "failed"
    if explicit_teardown is not None:
        teardown_status = explicit_teardown
    elif not requested:
        teardown_status = "not_requested"
    teardown_details = [str(teardown)] if teardown else []
    for attribute in ("cleanup_failures", "uncertain_resources"):
        items = getattr(completion, attribute, ()) or getattr(teardown, attribute, ())
        if items:
            teardown_details.append(f"{attribute}: {items}")
    if completion.cleanup != "verified" and not teardown_details:
        teardown_details.append(f"Deployment cleanup {completion.cleanup}")
    lock_file = completion.directory / _ROOT_ARTIFACTS["experiment.lock"]
    lock_sha256 = completion.lock_sha256.removeprefix("sha256:")
    artifacts = dict(evidence.artifacts)
    extra = getattr(completion, "retained_artifacts", ())
    if (not isinstance(extra, tuple) or any(not isinstance(pair, tuple) or len(pair) != 2
                                          for pair in extra)):
        raise ValueError("Invalid retained benchmark artifact bindings")
    if len({pair[0] for pair in extra}) != len(extra):
        raise ValueError("Duplicate retained benchmark artifact role")
    extra = dict(extra)
    if set(extra).intersection((*_ROOT_ARTIFACTS, *evidence.expected_artifact_roles, *artifacts)):
        raise ValueError("Retained benchmark artifact role collision")
    artifacts.update(extra)
    if lock_file.is_file() and hashlib.sha256(lock_file.read_bytes()).hexdigest() == lock_sha256:
        artifacts.update(_ROOT_ARTIFACTS)
    result = {
        "run_id": completion.run_id, "procedure_id": evidence.procedure_id,
        "lock_sha256": f"sha256:{lock_sha256}", "resolved_inputs": evidence.resolved_inputs,
        "observed_images": list(evidence.images), "placements": list(evidence.placements),
        "counts": evidence.counts, "metrics": evidence.metrics, "outcome": outcome,
        "workload_cleanup": {"status": evidence.cleanup, "detail": evidence.cleanup_detail},
        "deployment_teardown": {"requested": requested, "status": teardown_status,
                                "detail": "; ".join(teardown_details) or None},
    }
    path = write_result_bundle(
        completion.directory, result=result,
        expected_artifact_roles=(*_ROOT_ARTIFACTS, *evidence.expected_artifact_roles, *extra),
        artifact_paths=artifacts,
    )
    logging.info("%s result saved to %s", label, path)
    if (primary is None and teardown is None
        and not load_result_bundle(path.parent)["acceptance"]["passed"]):
        raise RuntimeError(f"{label} result failed acceptance at {path}")
    return path
