"""Prepare and observe private publisher/subscriber OCI builds with an admitted existing builder."""

# Standalone entry point loads the existing repository identity/receipt helpers below.
# Exact integer checks intentionally reject booleans; admission checks stay together.
# pylint: disable=wrong-import-position,unidiomatic-typecheck,too-many-boolean-expressions

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import time

sys.dont_write_bytecode = True
_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parents[2]
sys.path.insert(0, str(_REPO))
from infrastructure.oci_image_identity import verify_leaf, verify_leaf_manifest
from input.configuration.runtime_receipt import (
    canonical_json, read_json_object, write_private_receipt,
)

_BASE_REF = (
    "docker.io/library/python@sha256:"
    "0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4"
)
_BASE_CONFIG = "sha256:313cf8f190a1abab00472c1f0c950c10486c22114bcd8aef2a8198fb587a6d18"
_MODEL_HASHES = {
    "model.tflite": "a6e60eb9b50ca82aedbe12f1340b3bfbc57d1e771b71d2f98bfed3cd01e339f9",
    "labels.txt": "0b3bf061c4308369f2bba235681459528ea80dbb97c8abd697d2d1ff07dfbc98",
}
_MAX_FILE = 128 * 1024**2
_MAX_ARCHIVE = 512 * 1024**2
_MAX_UNCOMPRESSED = 1024**3
_INDEX = "application/vnd.oci.image.index.v1+json"
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _file_sha(path):
    hashed = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024**2):
            hashed.update(chunk)
    return hashed.hexdigest()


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


def _fresh(path):
    path = Path(path).absolute()
    if path.parent.resolve() != path.parent:
        raise ValueError("Output parent must be canonical")
    path.mkdir(mode=0o700)
    return _private(path)


def _publish(path, value):
    if path.exists():
        raise FileExistsError(path)
    write_private_receipt(path, canonical_json(value) + b"\n", "classification build receipt")
    return path


def _source_git(role):
    relevant = [
        str(_SRC / "build_image.py"), str(_SRC / role), str(_SRC.parent / "README.md"),
        str(_SRC / ("images" if role == "publisher" else "model")),
    ]

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(_REPO), *args], env={"PATH": "/usr/bin:/bin"}, timeout=10,
        )

    return {
        "revision": git("rev-parse", "HEAD").decode().strip(),
        "epoch": int(git("show", "-s", "--format=%ct", "HEAD")),
        "full_status": git("status", "--porcelain=v1", "--untracked-files=all").decode(),
        "relevant_status": git("status", "--porcelain=v1", "--untracked-files=all", "--",
                               *relevant).decode(),
        "relevant_diff_sha256": _sha(git("diff", "--binary", "HEAD", "--", *relevant)),
    }


def _copy(data, destination, epoch):
    destination.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    with destination.open("xb") as output:
        output.write(data)
    destination.chmod(0o644)
    os.utime(destination, (epoch, epoch))
    return {"sha256": _sha(data), "size": len(data), "mode": "0644"}


def _wheel_inputs(wheelhouse, lock):
    hashes = []
    for line in lock.decode().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(
            r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+ --hash=sha256:([0-9a-f]{64})", line,
        )
        if match is None:
            raise ValueError("Expected one exact package pin and SHA-256 per lock line")
        hashes.append(match[1])
    if not hashes or len(hashes) != len(set(hashes)):
        raise ValueError("Empty or duplicate wheel lock")
    wheelhouse = Path(wheelhouse).absolute()
    if wheelhouse.resolve() != wheelhouse:
        raise ValueError("Wheelhouse must be canonical")
    files = list(wheelhouse.glob("*.whl"))
    if len(files) > 32 or sum(file.stat().st_size for file in files) > 256 * 1024**2:
        raise ValueError("Wheelhouse exceeds its fixed budget")
    selected = {}
    for file in files:
        data = _regular(file)
        digest = _sha(data)
        if digest in hashes:
            if digest in selected:
                raise ValueError("Ambiguous wheel bytes")
            selected[digest] = (file.name, data)
    if set(selected) != set(hashes):
        raise ValueError("Missing or changed hash-locked wheel")
    return tuple(selected[digest] for digest in hashes)


def _fixed_from(data):
    """Admit only this recipe's literal single-stage base, not arbitrary Dockerfiles."""
    text = data.decode("utf-8")
    lines = text.splitlines()
    if (not lines or lines[0] != "FROM " + _BASE_REF
        or any(re.match(r"\s*#\s*(syntax|escape)\s*=", line, re.I) for line in lines)):
        raise ValueError("Expected the fixed literal FROM on the first line")
    joined = re.sub(r"\\\r?\n", "", text)
    stages = re.findall(r"^\s*FROM(?:\s|$)", joined, re.I | re.M)
    if len(stages) != 1:
        raise ValueError("Expected exactly one literal pinned FROM stage")


def prepare(role, wheelhouse, output):
    """Snapshot exactly one role's internal candidate inputs into a fresh private allocation."""
    directory = _fresh(output)
    try:
        if role not in ("publisher", "subscriber"):
            raise ValueError("Unsupported classification role")
        source = _source_git(role)
        epoch = source["epoch"]
        context = directory / "context"
        context.mkdir(mode=0o700)
        inputs = {"Dockerfile": _regular(_SRC / role / "Dockerfile")}
        _fixed_from(inputs["Dockerfile"])
        for name in (role + ".py", "requirements.txt"):
            inputs["src/" + name] = _regular(_SRC / role / "src" / name)
        if role == "publisher":
            for number in range(1, 61):
                name = f"ILSVRC2012_val_{number:08d}.JPEG"
                inputs["src/images/" + name] = _regular(_SRC / "images" / name)
        else:
            for name, digest in _MODEL_HASHES.items():
                data = _regular(_SRC / "model" / name)
                if _sha(data) != digest:
                    raise ValueError(f"Changed exact model/labels input: {name}")
                inputs["src/" + name] = data
        inputs.update({
            "wheels/" + name: data
            for name, data in _wheel_inputs(wheelhouse, inputs["src/requirements.txt"])
        })
        files = {name: _copy(data, context / name, epoch) for name, data in sorted(inputs.items())}
        for folder in sorted((path for path in context.rglob("*") if path.is_dir()), reverse=True):
            folder.chmod(0o755)
            os.utime(folder, (epoch, epoch))
        return _publish(directory / "expected.json", {
            "kind": "ContinuumClassificationBuildInputs", "schema_version": 1,
            "role": role, "platform": "linux/amd64", "producer_git": source, "consumer_git": None,
            "base": {"reference": _BASE_REF, "config_digest": _BASE_CONFIG},
            "driver_sha256": _sha(_regular(Path(__file__).resolve())),
            "recipe_inputs": {
                name: _sha(_regular(_SRC / role / name))
                for name in ("docker.sh", "src/requirements.in")
            },
            "files": files,
            "distribution": {"photos": "pending", "model_labels_notices": "pending"},
        })
    except Exception as exc:
        _publish(directory / "failure.json", {"stage": "prepare", "detail": str(exc)})
        raise


def _snapshot(prepared, expected, output):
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
        data = _regular(context / name)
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


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate OCI JSON key")
        result[key] = value
    return result


def verify_oci_archive(path):
    """Authenticate OCI bytes and streamed ordered layer diff IDs without extracting files."""
    if path.stat().st_size > _MAX_ARCHIVE:
        raise ValueError("OCI archive exceeds its fixed budget")
    with tarfile.open(path, "r:") as archive:
        members = {}
        seen_names = set()
        declared_bytes = 0
        for member in archive:
            if len(seen_names) >= 4096 or member.name in seen_names:
                raise ValueError("Too many or duplicate OCI members")
            seen_names.add(member.name)
            if member.isdir():
                continue
            declared_bytes += member.size
            if (not member.isfile() or member.issparse() or member.size < 0
                or declared_bytes > _MAX_ARCHIVE):
                raise ValueError("Invalid OCI member")
            if member.name not in {"index.json", "oci-layout"} and not re.fullmatch(
                r"blobs/sha256/[0-9a-f]{64}", member.name,
            ):
                raise ValueError("Unexpected OCI member path")
            members[member.name] = member
            if member.name.startswith("blobs/"):
                hashed = hashlib.sha256()
                with archive.extractfile(member) as stream:
                    while chunk := stream.read(1024**2):
                        hashed.update(chunk)
                if hashed.hexdigest() != member.name.rsplit("/", 1)[1]:
                    raise ValueError("OCI compressed/blob SHA-256 differs")

        def read(name, limit=2 * 1024**2):
            member = members[name]
            if member.size > limit:
                raise ValueError("OCI metadata exceeds its budget")
            return archive.extractfile(member).read()

        def blob(descriptor):
            name = "blobs/sha256/" + descriptor["digest"].removeprefix("sha256:")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", descriptor["digest"]):
                raise ValueError("Invalid OCI descriptor digest")
            if members[name].size != descriptor["size"]:
                raise ValueError("OCI descriptor size differs")
            return read(name)

        def obj(raw):
            return json.loads(raw, object_pairs_hook=_unique)

        index_raw = read("index.json")
        if obj(read("oci-layout")) != {"imageLayoutVersion": "1.0.0"}:
            raise ValueError("Unsupported OCI layout")
        runnable, attestations, seen = [], [], set()

        def visit(index, depth=0):
            if (depth > 3 or index.get("schemaVersion") != 2 or index.get("mediaType") != _INDEX
                or not isinstance(index.get("manifests"), list)):
                raise ValueError("Invalid OCI index")
            for descriptor in index["manifests"]:
                digest = descriptor["digest"]
                if digest in seen:
                    raise ValueError("Duplicate or cyclic OCI index descriptor")
                seen.add(digest)
                raw = blob(descriptor)
                if descriptor["mediaType"] == _INDEX:
                    visit(obj(raw), depth + 1)
                elif descriptor["mediaType"] == _MANIFEST:
                    annotations = descriptor.get("annotations", {})
                    if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
                        if descriptor.get("platform") != {
                            "architecture": "unknown", "os": "unknown",
                        }:
                            raise ValueError("Attestation has an unexpected platform")
                        document = obj(raw)
                        if (document.get("schemaVersion") != 2
                            or document.get("mediaType") != _MANIFEST
                            or not isinstance(document.get("layers"), list)):
                            raise ValueError("Invalid attestation manifest")
                        blob(document["config"])
                        for layer in document["layers"]:
                            blob(layer)
                        attestations.append({"digest": digest, "annotations": annotations})
                    else:
                        if descriptor.get("platform") != {
                            "architecture": "amd64", "os": "linux",
                        }:
                            raise ValueError("Runnable index platform differs")
                        manifest = verify_leaf_manifest(raw, digest)
                        config_raw = blob({"digest": manifest.config.digest,
                                           "size": manifest.config.size})
                        identity = verify_leaf(raw, config_raw, digest, "linux/amd64")
                        runnable.append((identity, obj(config_raw)))
                else:
                    raise ValueError("Unexpected OCI descriptor type")

        visit(obj(index_raw))
        if len(runnable) != 1:
            raise ValueError("Expected exactly one runnable linux/amd64 image")
        identity, config = runnable[0]
        if any(row["annotations"].get("vnd.docker.reference.digest") != identity.manifest_digest
               for row in attestations):
            raise ValueError("Attestation is not bound to the runnable leaf")
        layers, total = [], 0
        for layer, diff_id in zip(identity.layers, config["rootfs"]["diff_ids"]):
            hashed = hashlib.sha256()
            member = members["blobs/sha256/" + layer.digest[7:]]
            if member.size != layer.size:
                raise ValueError("Layer descriptor size differs")
            with archive.extractfile(member) as compressed:
                if layer.media_type.endswith("+gzip") or layer.media_type.endswith(".gzip"):
                    stream = gzip.GzipFile(fileobj=compressed)
                elif layer.media_type.endswith(".tar"):
                    stream = compressed
                else:
                    raise ValueError("Only gzip/plain layer streams are supported")
                with stream:
                    while chunk := stream.read(1024**2):
                        total += len(chunk)
                        if total > _MAX_UNCOMPRESSED:
                            raise ValueError("Uncompressed layer budget exceeded")
                        hashed.update(chunk)
            actual = "sha256:" + hashed.hexdigest()
            if actual != diff_id:
                raise ValueError("Uncompressed ordered layer diff_id differs")
            layers.append({"digest": layer.digest, "size": layer.size, "verified_diff_id": actual})
    return {"index_digest": "sha256:" + _sha(index_raw),
            "manifest_digest": identity.manifest_digest, "config_digest": identity.config_digest,
            "layers": layers, "attestations": attestations}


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


class BuildFailure(RuntimeError):
    """An incomplete build preserving its primary error and observed receipt."""

    def __init__(self, detail, receipt):
        super().__init__(detail)
        self.receipt = receipt


def build(role, prepared, expected_sha, admission, admission_sha, output, timeout=1800):
    # pylint: disable=too-many-positional-arguments
    """Consume exact prepared inputs using only the supplied independently qualified builder."""
    directory = _fresh(output)
    receipt = {"kind": "ContinuumClassificationBuildObservation", "schema_version": 1,
               "role": role, "expected_sha256": expected_sha,
               "builder_admission_sha256": admission_sha,
               "status": "failed", "image": None,
               "qualification": {"bookworm_runtime": False, "broker": False,
                                 "two_clean_builds": False, "distribution": False}}
    cause = None
    try:
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError("Build timeout must be an integer from 1 to 3600")
        prepared = _private(Path(prepared).absolute())
        raw = _regular(prepared / "expected.json", 2 * 1024**2)
        if _sha(raw) != expected_sha:
            raise ValueError("Expected receipt SHA-256 differs")
        expected = json.loads(raw, object_pairs_hook=_unique)
        if (expected["kind"] != "ContinuumClassificationBuildInputs"
            or expected["schema_version"] != 1
            or expected["role"] != role or role not in ("publisher", "subscriber")
            or expected["platform"] != "linux/amd64"
            or expected["base"] != {"reference": _BASE_REF, "config_digest": _BASE_CONFIG}):
            raise ValueError("Prepared role/platform/base differs")
        context = _snapshot(prepared, expected, directory)
        _fixed_from(_regular(context / "Dockerfile"))
        write_private_receipt(directory / "expected.json", raw, "classification build inputs")
        binding = _admit_builder(admission, admission_sha, directory)
        argv = [
            binding["client"], "--addr", binding["address"], "build", "--frontend", "dockerfile.v0",
            "--local", "context=" + str(context), "--local", "dockerfile=" + str(context),
            "--opt", "platform=linux/amd64", "--opt", "attest:provenance=mode=max",
            "--opt", "build-arg:SOURCE_DATE_EPOCH=" + str(expected["producer_git"]["epoch"]),
            "--output", "type=oci,compression=gzip,dest=" + str(directory / "image.oci.tar"),
            "--metadata-file", str(directory / "buildkit-metadata.json"), "--progress", "plain",
        ]
        receipt["argv"] = argv
        _invoke(argv, directory, timeout)
        _regular(directory / "buildkit-metadata.json", 4 * 1024**2)
        read_json_object(directory / "buildkit-metadata.json", "BuildKit metadata")
        receipt["image"] = verify_oci_archive(directory / "image.oci.tar")
        receipt["status"] = "observed"
    except BaseException as exc:
        cause = exc
        receipt["detail"] = str(exc) or type(exc).__name__
        if not isinstance(exc, Exception):
            receipt["detail"] += "; build cancelled; builder effects remain uncertain"
    path = directory / "observed.json"
    try:
        receipt["artifacts"] = {
            path.name: {"sha256": _file_sha(path), "size": path.stat().st_size}
            for path in directory.iterdir() if path.is_file() and path.name != "buildctl"
        }
        _publish(path, receipt)
    except BaseException as publication_error:
        if cause is None:
            raise
        cause.add_note(f"Failed to publish build receipt {path}: {publication_error}")
    if cause is not None and not isinstance(cause, Exception):
        cause.add_note(
            f"Build receipt: {path}; builder effects uncertain; no daemon cleanup claimed"
        )
        raise cause.with_traceback(cause.__traceback__)
    if cause is not None:
        raise BuildFailure(receipt["detail"], path) from cause
    return path


def main(argv=None):
    """Expose only fixed-role prepare and admitted local-build commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("publisher", "subscriber"))
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_args = commands.add_parser("prepare")
    prepare_args.add_argument("--wheelhouse", required=True, type=Path)
    prepare_args.add_argument("--output", required=True, type=Path)
    build_args = commands.add_parser("build")
    build_args.add_argument("--prepared", required=True, type=Path)
    build_args.add_argument("--expected-sha256", required=True)
    build_args.add_argument("--builder-admission", required=True, type=Path)
    build_args.add_argument("--builder-admission-sha256", required=True)
    build_args.add_argument("--output", required=True, type=Path)
    build_args.add_argument("--timeout-seconds", type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            path = prepare(args.role, args.wheelhouse, args.output)
        else:
            path = build(args.role, args.prepared, args.expected_sha256, args.builder_admission,
                         args.builder_admission_sha256, args.output, args.timeout_seconds)
    except BuildFailure as exc:
        print(exc.receipt, file=sys.stderr)
        return 1
    print(path)
    print(hashlib.sha256(path.read_bytes()).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
