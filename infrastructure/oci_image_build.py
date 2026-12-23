"""Prepare private contexts and record verified OCI exports for the workload recipes."""
# pylint: disable=unidiomatic-typecheck,too-many-boolean-expressions

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import socket
import stat
import struct
import subprocess
import time

from input.configuration.runtime_receipt import (
    canonical_json, read_json_object, write_private_receipt,
)
from infrastructure.oci_image_archive import _unique, verify_oci_archive

_MAX_FILE = 128 * 1024**2


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _publish(path, value):
    if path.exists():
        raise FileExistsError(path)
    write_private_receipt(path, canonical_json(value) + b"\n", "image build receipt")
    return path


def _regular(path, limit=_MAX_FILE):
    path = Path(path)
    if (not path.is_absolute() or path.resolve() != path or not path.is_file()
        or path.is_symlink() or not stat.S_ISREG(path.stat().st_mode)
        or path.stat().st_size > limit):
        raise ValueError(f"Expected a bounded canonical regular file: {path}")
    return path.read_bytes()


def _private(path):
    path = Path(path)
    info = path.stat()
    if (path.resolve() != path or not path.is_dir() or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError(f"Expected an owner-private canonical directory: {path}")
    return path


def _copy(data, destination, epoch):
    destination.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    with destination.open("xb") as output:
        output.write(data)
    destination.chmod(0o644)
    os.utime(destination, (epoch, epoch))
    return {"sha256": _sha(data), "size": len(data), "mode": "0644"}


def _snapshot(prepared, expected, output, *, max_file_bytes=_MAX_FILE):
    context = _private(prepared / "context")
    target = output / "context"
    target.mkdir(mode=0o700)
    names = set(expected["files"])
    directories = {str(parent) for name in names for parent in PurePosixPath(name).parents
                   if str(parent) != "."}
    if {str(path.relative_to(context)) for path in context.rglob("*")} != names | directories:
        raise ValueError("Prepared context contains missing or extra inputs")
    for name, record in expected["files"].items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Invalid context path")
        data = _regular(context / name, max_file_bytes)
        if (len(data) != record["size"] or _sha(data) != record["sha256"]
            or stat.S_IMODE((context / name).stat().st_mode) != int(record["mode"], 8)):
            raise ValueError(f"Changed prepared input: {name}")
        _copy(data, target / name, expected["producer_git"]["epoch"])
    for folder in sorted((p for p in target.rglob("*") if p.is_dir()), reverse=True):
        folder.chmod(0o755)
        os.utime(folder, (expected["producer_git"]["epoch"],) * 2)
    return target


def _start_ticks(pid):
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rpartition(")")[2].split()
    if len(fields) <= 19 or fields[0] in {"Z", "X", "x"}:
        raise ValueError("Admitted builder listener is not active")
    return int(fields[19])


def _admit_builder(path, expected_sha, output):
    raw = _regular(Path(path).absolute(), 64 * 1024)
    if _sha(raw) != expected_sha:
        raise ValueError("Builder admission SHA-256 differs")
    proof = json.loads(raw, object_pairs_hook=_unique)
    keys = {
        "kind", "schema_version", "uid", "root", "root_dev", "root_ino", "store", "store_dev",
        "store_ino", "socket", "socket_dev", "socket_ino", "listener_pid", "listener_start_ticks",
        "buildctl", "buildctl_sha256", "platform", "qualified_rootless_isolation",
    }
    if (set(proof) != keys or proof["kind"] != "ContinuumQualifiedPrivateBuildkit"
        or proof["schema_version"] != 1 or proof["uid"] != os.getuid()
        or proof["platform"] != "linux/amd64" or proof["qualified_rootless_isolation"] is not True):
        raise ValueError("Invalid independently qualified builder admission")
    numeric = ("schema_version", "uid", "root_dev", "root_ino", "store_dev", "store_ino",
               "socket_dev", "socket_ino", "listener_pid", "listener_start_ticks")
    if (any(type(proof[key]) is not int or proof[key] < 0 for key in numeric)
        or proof["listener_pid"] == 0 or proof["listener_start_ticks"] == 0):
        raise ValueError("Builder admission has invalid numeric identities")
    root, store = _private(proof["root"]), _private(proof["store"])
    if store == root or not store.is_relative_to(root):
        raise ValueError("Builder store is outside its private root")
    for name, value in (("root", root), ("store", store)):
        info = value.stat()
        if (info.st_dev, info.st_ino) != (proof[name + "_dev"], proof[name + "_ino"]):
            raise ValueError("Builder private root/store identity changed")
    address = Path(proof["socket"])
    if address.resolve() != address or not address.is_relative_to(root):
        raise ValueError("Builder socket is outside its canonical private root")
    info = address.stat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
        or (info.st_dev, info.st_ino) != (proof["socket_dev"], proof["socket_ino"])
        or _start_ticks(proof["listener_pid"]) != proof["listener_start_ticks"]):
        raise ValueError("Admitted builder socket/process identity changed")
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(2)
        peer.connect(str(address))
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _gid = struct.unpack("3i", credentials)
    if (pid, uid) != (proof["listener_pid"], os.getuid()):
        raise ValueError("Builder listener differs from its independent admission")
    if _start_ticks(pid) != proof["listener_start_ticks"]:
        raise ValueError("Builder listener changed during binding")
    client = _regular(Path(proof["buildctl"]))
    if _sha(client) != proof["buildctl_sha256"]:
        raise ValueError("Pinned buildctl bytes differ")
    tool = output / "buildctl"
    with tool.open("xb") as stream:
        stream.write(client)
    tool.chmod(0o700)
    write_private_receipt(output / "builder-admission.json", raw, "builder admission")
    return {"client": str(tool), "address": "unix://" + str(address)}


def _invoke(argv, directory, timeout):
    for name in ("tmp", "docker-config"):
        (directory / name).mkdir(mode=0o700)
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(directory),
                   "TMPDIR": str(directory / "tmp"),
                   "DOCKER_CONFIG": str(directory / "docker-config")}
    with (
        (directory / "build.stdout").open("xb") as out,
        (directory / "build.stderr").open("xb") as error,
    ):
        # Explicit lifetime preserves cancellation if bounded exact-child cleanup also fails.
        # pylint: disable=consider-using-with
        child = subprocess.Popen(argv, stdout=out, stderr=error, stdin=subprocess.DEVNULL,
                                 env=environment)
        primary = None
        try:
            deadline = time.monotonic() + timeout
            while child.poll() is None:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if out.tell() + error.tell() > 16 * 1024**2:
                    raise ValueError("Build logs exceed their fixed budget")
                time.sleep(0.1)
            if out.tell() + error.tell() > 16 * 1024**2:
                raise ValueError("Build logs exceed their monitored budget")
            if child.returncode:
                raise subprocess.CalledProcessError(child.returncode, argv)
        except BaseException as exc:
            primary = exc
            raise
        finally:
            try:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=3)
            except BaseException as cleanup_error:
                if primary is None:
                    raise
                primary.add_note(f"Exact client cleanup unverified: {cleanup_error}")


def export_oci(context, epoch, admission, timeout, receipt, *, max_expanded_bytes):
    """Run the admitted client and verify the image within the recipe's expansion budget."""
    directory = context.parent
    binding = _admit_builder(admission, receipt["builder_admission_sha256"], directory)
    image = directory / "image.oci.tar"
    metadata = directory / "buildkit-metadata.json"
    argv = [
        binding["client"], "--addr", binding["address"], "build", "--frontend", "dockerfile.v0",
        "--local", "context=" + str(context), "--local", "dockerfile=" + str(context),
        "--opt", "platform=linux/amd64", "--opt", "attest:provenance=mode=max",
        "--opt", "build-arg:SOURCE_DATE_EPOCH=" + str(epoch),
        "--output", "type=oci,compression=gzip,rewrite-timestamp=true,dest=" + str(image),
        "--metadata-file", str(metadata), "--progress", "plain",
    ]
    receipt["argv"] = argv
    _invoke(argv, directory, timeout)
    _regular(metadata, 4 * 1024**2)
    read_json_object(metadata, "BuildKit metadata")
    receipt["image"] = verify_oci_archive(image, max_expanded_bytes=max_expanded_bytes)


class BuildFailure(RuntimeError):
    """An incomplete build preserving its primary error and observed receipt."""

    def __init__(self, detail, receipt):
        super().__init__(detail)
        self.receipt = receipt


@contextmanager
def observe_build(directory, receipt, timeout):
    """Record the attempt from input verification to export, retaining the primary failure."""
    path = directory / "observed.json"
    cause = None
    try:
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError("Build timeout must be an integer from 1 to 3600")
        yield path
        receipt["status"] = "observed"
    except BaseException as exc:
        cause = exc
        receipt["detail"] = str(exc) or type(exc).__name__
        if not isinstance(exc, Exception):
            receipt["detail"] += "; build cancelled; builder effects remain uncertain"
    try:
        receipt["artifacts"] = {
            file.name: {"sha256": _file_sha(file), "size": file.stat().st_size}
            for file in directory.iterdir() if file.is_file() and file.name != "buildctl"
        }
        _publish(path, receipt)
    except BaseException as publication_error:
        if cause is None:
            raise
        cause.add_note(f"Failed to publish build receipt {path}: {publication_error}")
    if cause is not None:
        if not isinstance(cause, Exception):
            cause.add_note(
                f"Build receipt: {path}; builder effects uncertain; no daemon cleanup claimed"
            )
            raise cause.with_traceback(cause.__traceback__)
        raise BuildFailure(receipt["detail"], path) from cause
