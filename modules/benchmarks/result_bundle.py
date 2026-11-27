"""Write and verify portable benchmark result receipts."""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

from input.configuration.image_requirements import (
    expected_local_config_digest, expected_source_manifest_digest, is_valid_sha256_digest,
)
from input.configuration.runtime_receipt import (
    ReceiptDurabilityError,
    canonical_json,
    read_json_object,
    write_private_receipt,
)


_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_PATH_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+")
_MANIFEST = "result.json"
_KIND = "ContinuumBenchmarkResult"
_SCHEMA_VERSION = 1
_RESULT_KEYS = {
    "run_id", "procedure_id", "lock_sha256", "resolved_inputs", "observed_images",
    "placements", "counts", "metrics", "outcome", "workload_cleanup", "deployment_teardown",
}
_RECEIPT_KEYS = _RESULT_KEYS | {
    "kind", "schema_version", "expected_artifact_roles", "artifacts", "acceptance",
}
_OUTCOMES = {
    "succeeded", "invalid_input", "launch_failed", "readiness_timeout", "execution_failed",
    "missing_required_data",
}
_CLEANUP = {"not_started", "not_needed", "succeeded", "failed"}


def _named(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _fields(value, keys, label):
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"Invalid benchmark {label} fields")


def _relative_path(value):
    if not isinstance(value, str):
        raise ValueError("Expected a relative benchmark artifact path")
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != value
        or path.parts[0] == _MANIFEST
        or any(part in (".", "..") or not _PATH_COMPONENT.fullmatch(part) for part in path.parts)
    ):
        raise ValueError(f"Unsafe benchmark artifact path {value!r}")
    return path.parts


def _open_root(directory, *, publishing=False):
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError("Benchmark result root must be a real directory") from exc
    if publishing:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            os.close(descriptor)
            raise ValueError("Benchmark result publishing requires an owner-private directory")
    return descriptor


def _fingerprint_artifact(root, relative, *, sync, expected_size=None):
    parts = _relative_path(relative)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directories = [root]
        for part in parts[:-1]:
            fd = os.open(part, flags, dir_fd=directories[-1])
            directories.append(fd)
            stack.callback(os.close, fd)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(parts[-1], flags, dir_fd=directories[-1])
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Benchmark artifact {relative!r} must be a regular file")
        if expected_size is not None and before.st_size != expected_size:
            raise ValueError(f"Benchmark artifact {relative!r} differs from its recorded bytes")
        digest = hashlib.sha256()
        size = 0
        limit = before.st_size + 1
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as stream:
            while size < limit and (chunk := stream.read(min(256 * 1024, limit - size))):
                size += len(chunk)
                digest.update(chunk)
        after = os.fstat(fd)
        if (
            size != before.st_size
            or after.st_size != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_ctime_ns != before.st_ctime_ns
        ):
            raise ValueError(f"Benchmark artifact {relative!r} changed while collecting evidence")
        if sync:
            os.fsync(fd)
            for parent in reversed(directories):
                os.fsync(parent)
    return {"path": relative, "size": size, "sha256": f"sha256:{digest.hexdigest()}"}


def _expected_roles(roles):
    if not isinstance(roles, (list, tuple)) or not roles or not all(_named(role) for role in roles):
        raise ValueError("Expected a nonempty independent set of benchmark artifact roles")
    if len(set(roles)) != len(roles):
        raise ValueError("Duplicate expected benchmark artifact role")
    return sorted(roles)


def _id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonnegative_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _metric(value):
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _values(values, validator, label):
    if not isinstance(values, dict) or any(
        not _named(key) or not validator(value) for key, value in values.items()
    ):
        raise ValueError(f"Invalid benchmark {label}: expected named finite values")


def _image_pin(ref):
    if not isinstance(ref, str):
        return None
    repo, _, digest = ref.partition("@")
    return digest if repo and not any(char.isspace() for char in repo) and (
        is_valid_sha256_digest(digest)
    ) else None


def _check_image(image):
    _fields(image, {
        "role", "vm_id", "source_ref", "staged_ref", "manifest_digest", "config_digest",
        "observed_image_id",
    }, "image")
    if not isinstance(image["observed_image_id"], str) or not image["observed_image_id"]:
        raise ValueError("Invalid benchmark observed runtime image ID")
    if (
        not is_valid_sha256_digest(image["manifest_digest"])
        or not is_valid_sha256_digest(image["config_digest"])
        or _image_pin(image["source_ref"]) is None
        or expected_source_manifest_digest(image["source_ref"]) != image["manifest_digest"]
        or _image_pin(image["staged_ref"]) != image["manifest_digest"]
    ):
        raise ValueError("Invalid benchmark image identity")
    expected_config = expected_local_config_digest(image['source_ref'])
    if expected_config is not None and expected_config != image['config_digest']:
        raise ValueError('Invalid benchmark image configuration identity')


def _check_placement(placement):
    _fields(placement, {"role", "vm_id", "guest_name", "runtime_node"}, "placement")
    if not _named(placement["guest_name"]) or not _named(placement["runtime_node"]):
        raise ValueError("Invalid benchmark observed placement")


def _observations(values, check, label):
    if not isinstance(values, list):
        raise ValueError(f"Expected a benchmark {label} list")
    keys = set()
    for value in values:
        check(value)
        role, vm_id = value["role"], value["vm_id"]
        if not _named(role) or not _id(vm_id) or (role, vm_id) in keys:
            raise ValueError(f"Invalid or duplicate benchmark {label} role and VM")
        keys.add((role, vm_id))
    return keys


def _status(record, statuses, label, *, deployment=False):
    keys = {"status", "detail", "requested"} if deployment else {"status", "detail"}
    _fields(record, keys, label)
    status = record["status"]
    if not isinstance(status, str) or status not in statuses:
        raise ValueError(f"Invalid benchmark {label} status")
    if record["detail"] is not None and not isinstance(record["detail"], str):
        raise ValueError(f"Invalid benchmark {label} detail")
    if deployment and (
        not isinstance(record["requested"], bool)
        or record["requested"] == (status == "not_requested")
    ):
        raise ValueError("Benchmark deployment teardown status contradicts its request")


def _check_result(result):
    _fields(result, _RESULT_KEYS, "result")
    if not all(_named(result[key]) for key in ("run_id", "procedure_id")):
        raise ValueError("Invalid benchmark run or procedure ID")
    if not is_valid_sha256_digest(result["lock_sha256"]):
        raise ValueError("Invalid benchmark lock SHA-256")
    if not isinstance(result["resolved_inputs"], dict):
        raise ValueError("Expected a benchmark resolved-input snapshot")
    _values(result["counts"], _nonnegative_count, "counts")
    _values(result["metrics"], _metric, "metrics")
    _status(result["outcome"], _OUTCOMES, "outcome")
    _status(result["workload_cleanup"], _CLEANUP, "workload cleanup")
    _status(result["deployment_teardown"], _CLEANUP | {"not_requested"}, "deployment teardown",
            deployment=True)
    images = _observations(result["observed_images"], _check_image, "image")
    placements = _observations(result["placements"], _check_placement, "placement")
    return images, placements


def _observed_digest(value):
    digest = value.rsplit("@", 1)[-1]
    if "://" in digest:
        digest = digest.partition("://")[2]
    return digest


def _acceptance(result, expected_roles, artifacts, images, placements):
    missing = {f"artifact:{role}" for role in expected_roles if role not in artifacts}
    for key in ("observed_images", "placements", "counts", "metrics"):
        if not result[key]:
            missing.add(key)
    missing.update(f"image:{role}/{vm}" for role, vm in placements - images)
    missing.update(f"placement:{role}/{vm}" for role, vm in images - placements)
    for image in result["observed_images"]:
        if _observed_digest(image["observed_image_id"]) not in (
            image["manifest_digest"], image["config_digest"],
        ):
            missing.add(f"verified_image:{image['role']}/{image['vm_id']}")
    passed = (
        not missing
        and result["outcome"]["status"] == "succeeded"
        and result["workload_cleanup"]["status"] == "succeeded"
        and result["deployment_teardown"]["status"] in ("succeeded", "not_requested")
    )
    return {"passed": passed, "missing_evidence": sorted(missing)}


def _collect_artifacts(root, paths):
    if not isinstance(paths, Mapping) or not all(_named(role) for role in paths):
        raise ValueError("Invalid benchmark artifact roles")
    seen = set()
    artifacts = {}
    for role, relative in sorted(paths.items()):
        parts = _relative_path(relative)
        if parts in seen:
            raise ValueError("Duplicate benchmark artifact path")
        seen.add(parts)
        try:
            artifacts[role] = _fingerprint_artifact(root, relative, sync=True)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"Cannot collect benchmark artifact {role!r}: {exc}") from exc
    return artifacts


def write_result_bundle(directory: Path, *, result: dict, expected_artifact_roles, artifact_paths):
    """Publish a v1 receipt once in a fresh private invocation directory.

    The caller supplies non-secret resolved inputs and independently expected
    artifact roles. A failed or incomplete workload still gets a receipt.
    """
    directory = Path(directory)
    expected = _expected_roles(expected_artifact_roles)
    images, placements = _check_result(result)
    root = _open_root(directory, publishing=True)
    try:
        try:
            os.stat(_MANIFEST, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f"Benchmark result already published in {directory}")
        artifacts = _collect_artifacts(root, artifact_paths)
        receipt = {
            "kind": _KIND, "schema_version": _SCHEMA_VERSION, **result,
            "expected_artifact_roles": expected, "artifacts": artifacts,
            "acceptance": _acceptance(result, expected, artifacts, images, placements),
        }
        # Linux exposes the admitted directory by descriptor even after a rename.
        anchor = Path(f"/proc/self/fd/{root}")
        with tempfile.TemporaryDirectory(prefix=".result-", dir=anchor) as staging:
            pending = Path(staging) / _MANIFEST
            write_private_receipt(pending, canonical_json(receipt) + b"\n", "benchmark result")
            # Unlike replace, link fails atomically if another writer has published.
            os.link(pending, _MANIFEST, dst_dir_fd=root, follow_symlinks=False)
        try:
            os.fsync(root)
        except OSError as exc:
            raise ReceiptDurabilityError(
                f"{directory}: benchmark result published but directory sync failed: {exc}"
            ) from exc
    finally:
        os.close(root)
    return directory / _MANIFEST


def _verify_artifacts(root, artifacts):
    if not isinstance(artifacts, dict) or not all(_named(role) for role in artifacts):
        raise ValueError("Invalid benchmark artifact records")
    seen = set()
    for role, record in artifacts.items():
        _fields(record, {"path", "size", "sha256"}, f"artifact {role!r}")
        parts = _relative_path(record["path"])
        if parts in seen or not _nonnegative_count(record["size"]):
            raise ValueError(f"Invalid or duplicate benchmark artifact {role!r}")
        seen.add(parts)
        if not is_valid_sha256_digest(record["sha256"]):
            raise ValueError(f"Invalid benchmark artifact digest for {role!r}")
        try:
            verified = _fingerprint_artifact(root, record["path"], sync=False,
                                             expected_size=record["size"])
        except OSError as exc:
            raise ValueError(f"Cannot read benchmark artifact {role!r}: {exc}") from exc
        if verified != record:
            raise ValueError(f"Benchmark artifact {role!r} differs from its recorded bytes")


class _OpenedManifest:
    """Give the shared strict JSON reader access to the already opened file."""

    def __init__(self, path, stream, max_bytes):
        self.path = path
        self.stream = stream
        self.max_bytes = max_bytes

    def __str__(self):
        return str(self.path)

    def read_text(self, *, encoding):
        """Read from the verified descriptor without reopening the path."""
        if encoding != "utf-8":
            raise ValueError("Unexpected benchmark result text encoding")
        raw = (self.stream.read() if self.max_bytes is None
               else self.stream.read(self.max_bytes + 1))
        if self.max_bytes is not None and len(raw) > self.max_bytes:
            raise ValueError("Benchmark result manifest exceeds its byte limit")
        return raw.decode(encoding)


def _read_manifest(root, directory, *, max_bytes=None):
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            descriptor = os.open(_MANIFEST, flags, dir_fd=root)
        except OSError as exc:
            raise ValueError("Cannot open benchmark result manifest") from exc
        stack.callback(os.close, descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Benchmark result manifest must be a regular file")
        if max_bytes is not None and info.st_size > max_bytes:
            raise ValueError("Benchmark result manifest exceeds its byte limit")
        with os.fdopen(descriptor, "rb", buffering=0, closefd=False) as stream:
            return read_json_object(_OpenedManifest(directory / _MANIFEST, stream, max_bytes),
                                    "benchmark result")


def _validate_receipt(root, receipt):
    _fields(receipt, _RECEIPT_KEYS, "receipt")
    version = receipt["schema_version"]
    if not _id(version) or version != _SCHEMA_VERSION or receipt["kind"] != _KIND:
        raise ValueError("Unsupported benchmark result schema")
    expected = _expected_roles(receipt["expected_artifact_roles"])
    if expected != receipt["expected_artifact_roles"]:
        raise ValueError("Benchmark artifact roles are not canonical")
    result = {key: receipt[key] for key in _RESULT_KEYS}
    images, placements = _check_result(result)
    artifacts = receipt["artifacts"]
    _verify_artifacts(root, artifacts)
    acceptance = receipt["acceptance"]
    _fields(acceptance, {"passed", "missing_evidence"}, "acceptance")
    if not isinstance(acceptance["passed"], bool) or acceptance != _acceptance(
        result, expected, artifacts, images, placements,
    ):
        raise ValueError("Benchmark result acceptance differs from the verified evidence")


def load_result_bundle(directory: Path) -> dict:
    """Read and verify a moved result bundle with no external runtime state."""
    directory = Path(directory)
    root = _open_root(directory)
    try:
        receipt = _read_manifest(root, directory)
        _validate_receipt(root, receipt)
        return receipt
    finally:
        os.close(root)
