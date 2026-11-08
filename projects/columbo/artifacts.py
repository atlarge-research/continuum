"""Prepare finite Columbo node archives and image contexts from admitted source bytes.

Callers admit the source receipts and a fresh allocation before using these functions.
The module never builds, installs, acquires, executes or publishes an artifact.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import tarfile
import time
import zlib

MIB = 1024 ** 2
GIB = 1024 ** 3
NODE_ROLES = ("kubelet", "kubeadm", "kubectl", "kubectl-convert", "kube-proxy", "kube-log-runner")
IMAGE_ROLES = ("kube-apiserver", "kube-controller-manager", "kube-scheduler", "kube-proxy")
BINARY_ROLES = NODE_ROLES + IMAGE_ROLES[:3]
BASE_ROLES = ("runner", "proxy", "setcap")
BASE_REPOSITORIES = {"runner": "registry.k8s.io/build-image/go-runner",
                     "proxy": "registry.k8s.io/build-image/distroless-iptables",
                     "setcap": "registry.k8s.io/build-image/setcap"}


def require(value, message):
    """Hold a malformed or inconsistent artifact without repairing it."""
    if not value:
        raise ValueError(message)


def canonical(value):
    """Produce bounded-contract JSON bytes with stable ordering."""
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _json(raw):
    def pairs(rows):
        result = {}
        for key, value in rows:
            require(key not in result, "Duplicate JSON key")
            result[key] = value
        return result
    def invalid(value):
        raise ValueError("Nonfinite JSON " + value)
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def identity(info):
    """Record stable no-follow input metadata through readback."""
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _finish(primary, actions):
    for label, action in actions:
        try:
            action()
        except BaseException as error:
            if primary is None:
                primary = error
            else:
                primary.add_note(label + " failed with " + repr(error))
    if primary is not None:
        raise primary


class Budget:
    """One nonresetting passive preparation envelope with conservative failed-read charges."""
    def __init__(self, read_cap=4 * GIB, decoded_cap=2 * GIB, write_cap=2 * GIB):
        require(0 <= read_cap <= 4 * GIB and 0 <= decoded_cap <= 2 * GIB
                and 0 <= write_cap <= 2 * GIB, "Resource cap cannot be widened")
        self.started, self.cpu_started = time.monotonic(), time.process_time()
        self.read_cap, self.decoded_cap, self.write_cap = read_cap, decoded_cap, write_cap
        self.read_bytes = self.decoded_bytes = self.write_bytes = 0
        self.proof_cap, self.proof_bytes = 64 * MIB, 0
        self.reservation = None

    def check(self, terminal=False):
        require(time.monotonic() - self.started <= (600 if terminal else 570), "Packing wall cap")
        require(time.process_time() - self.cpu_started <= 180, "Packing CPU cap")

    def charge(self, kind, amount):
        require(type(amount) is int and amount >= 0, "Invalid resource charge")
        field = kind + "_bytes"
        setattr(self, field, getattr(self, field) + amount)
        require(getattr(self, field) <= getattr(self, kind + "_cap"), kind + " byte cap")

    def snapshot(self):
        """Keep reservations after failure. These counters never credit deletion."""
        return {"read_bytes": self.read_bytes, "decoded_bytes": self.decoded_bytes,
                "write_bytes": self.write_bytes, "proof_bytes": self.proof_bytes,
                "reservation": self.reservation,
                "measurement_scope": "before_final_persistence"}


def _name(name):
    require(isinstance(name, str) and name and name == str(PurePosixPath(name))
            and not name.startswith("/") and ".." not in PurePosixPath(name).parts
            and "\0" not in name and len(name.encode()) <= 4096, "Unsafe member name")
    return name


def _path(root, name):
    _name(name)
    root = Path(root)
    require(root.is_absolute() and root.resolve(strict=True) == root, "Canonical source root required")
    path = root / name
    for parent in path.parents:
        if parent == root:
            break
        require(parent.is_dir() and not parent.is_symlink(), "Source parent link/type")
    return path


@contextmanager
def _reader(path, row, budget):
    size = row["bytes"]
    require(type(size) is int and 0 <= size <= 640 * MIB, "Input size cap")
    budget.check()
    budget.charge("read", size + 1)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    primary = None
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and before.st_size == size, "Input type/size/link mismatch")
        if "identity" in row:
            require(list(identity(before)) == row["identity"], "Admitted input identity changed")
        if "mode" in row:
            require(stat.S_IMODE(before.st_mode) == row["mode"], "Input mode changed")
        digest = hashlib.sha256()
        remaining = size
        class Reader:
            """A finite file view used by stdlib tar serialization."""
            def read(self, amount=-1):
                nonlocal remaining
                budget.check()
                chunk = os.read(fd, min(65536, remaining) if amount < 0
                                else min(amount, remaining))
                remaining -= len(chunk)
                digest.update(chunk)
                return chunk
        yield Reader()
        require(remaining == 0 and not os.read(fd, 1), "Short or growing input")
        require(row.get("sha256") is None or digest.hexdigest() == row["sha256"], "Input hash changed")
        require(identity(before) == identity(os.fstat(fd)) == identity(Path(path).lstat()),
                "Input changed during read")
    except BaseException as error:
        primary = error
        error.add_note("Pinned input " + str(path) + " expected_sha256=" + str(row.get("sha256")))
    _finish(primary, [("input close", lambda: os.close(fd))])


def _bytes(path, row, budget, cap=16 * MIB):
    require(row["bytes"] <= cap, "Contract size cap")
    with _reader(path, row, budget) as stream:
        chunks = []
        while chunk := stream.read(65536):
            chunks.append(chunk)
        return b"".join(chunks)


@dataclass(frozen=True)
class SourceCandidate:
    """Caller-admitted audit/acceptance bytes. Digests establish identity, not authenticity."""
    audit: bytes
    acceptance: bytes

    def __post_init__(self):
        require(type(self.audit) is bytes and type(self.acceptance) is bytes,
                "Source receipts must be frozen bytes")
        audit, acceptance = _json(self.audit), _json(self.acceptance)
        require(audit["verdict"] == "CLEAR_SOURCE_BUILD_FUNCTIONAL_CANDIDATE_ONLY"
                and acceptance["source_functional_candidate_accepted"] is True
                and acceptance["actual_audit_sha256"] == _sha(self.audit)
                and acceptance["source_patch_sha256"] == audit["source"]["patch_sha256"]
                and audit["source"]["patched_equal_after"] is True,
                "Source acceptance mismatch")


def load_candidate(audit_path, audit_sha256, acceptance_path, acceptance_sha256, budget=None):
    """Read externally pinned source-functional receipts without touching source bodies."""
    budget = budget or Budget()
    values = []
    for path, digest in ((Path(audit_path), audit_sha256), (Path(acceptance_path), acceptance_sha256)):
        require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "Receipt digest required")
        values.append(_bytes(path, {"bytes": path.stat().st_size, "sha256": digest}, budget, MIB))
    audit, acceptance = map(_json, values)
    require(audit["verdict"] == "CLEAR_SOURCE_BUILD_FUNCTIONAL_CANDIDATE_ONLY"
            and acceptance["source_functional_candidate_accepted"] is True
            and acceptance["actual_audit_sha256"] == audit_sha256
            and acceptance["source_patch_sha256"] == audit["source"]["patch_sha256"]
            and audit["source"]["patched_equal_after"] is True, "Source acceptance mismatch")
    return SourceCandidate(values[0], values[1])


def _manifest(rows, file_cap=32 * MIB):
    require(isinstance(rows, dict) and len(rows) <= 35000, "Source member cap")
    for name, row in rows.items():
        _name(name)
        require(row["kind"] in {"file", "directory", "link"}, "Forbidden source type")
        mode = row.get("mode", 0o777)
        require(type(mode) is int and 0 <= mode <= 0o777, "Source mode")
        if row["kind"] == "file":
            require(type(row["bytes"]) is int and 0 <= row["bytes"] <= file_cap
                    and re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is not None, "Source file pin")
        if row["kind"] == "link":
            target = row["link"]
            require(isinstance(target, str) and target and not target.startswith("/")
                    and "\0" not in target and len(target.encode()) <= 4096, "Unsafe archive link")
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
            require(resolved != ".." and not resolved.startswith("../"), "Escaping archive link")
        for parent in PurePosixPath(name).parents:
            if str(parent) != "." and str(parent) in rows:
                require(rows[str(parent)]["kind"] == "directory", "Member beneath source link")


def _inputs(candidate, source_root, budget):
    require(isinstance(candidate, SourceCandidate), "Typed source candidate required")
    audit = _json(candidate.audit)
    root = Path(source_root)
    require(root.resolve(strict=True) == root and root.is_absolute(), "Canonical source locator")
    original_root = Path(audit["root"])
    metadata = {}
    for name in ("source-patched.json", "source-after.json", "licenses.json", "toolchain-manifest.json"):
        records = tuple(row for path, row in audit["metadata_descriptors"].items()
                        if path == str(original_root / name))
        require(len(records) == 1, "Exact source metadata descriptor required")
        metadata[name], = records
    def contract(name):
        return _json(_bytes(_path(root, name), metadata[name], budget))
    rows = contract("source-patched.json")
    require(metadata["source-patched.json"] == metadata["source-after.json"], "Final source differs")
    _bytes(_path(root, "source-after.json"), metadata["source-after.json"], budget)
    _manifest(rows)
    licenses = contract("licenses.json")
    toolchain = contract("toolchain-manifest.json")
    binaries = {}
    forks = set()
    for row in audit["remaining_packaging_handoff"]["binary_receipt_projection"]:
        path = Path(row["path"])
        name = path.name
        require(name in BINARY_ROLES and name not in binaries, "Unexpected/duplicate binary role")
        relative = str(path.relative_to(original_root))
        _name(relative)
        fork, separator, suffix = relative.partition("/_output/")
        require(separator and suffix == "dockerized/bin/linux/amd64/" + name,
                "Binary differs from the exact normal output layout")
        forks.add(fork)
        require(type(row["bytes"]) is int and 0 < row["bytes"] <= 128 * MIB
                and re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is not None
                and isinstance(row["identity"], list) and len(row["identity"]) == 9,
                "Binary size/hash/identity pin")
        binaries[name] = dict(row, relative=relative, mode=0o755, kind="file")
    require(len(forks) == 1 and set(binaries) == set(BINARY_ROLES)
            and sum(row["bytes"] for row in binaries.values()) <= 640 * MIB, "Nine binary closure")
    require(binaries["kubelet"]["CGO_ENABLED"] == "1"
            and all(binaries[name]["CGO_ENABLED"] == "0" for name in BINARY_ROLES
                    if name != "kubelet"), "Recorded native requirements changed")
    notices = {}
    for origin in ("source", "go"):
        require(isinstance(licenses[origin], dict), "Notice inventory required")
        count = audit["source"]["source_notices" if origin == "source" else "Go_notices"]
        require(len(licenses[origin]) == count, "Incomplete admitted notice inventory")
        for name, row in licenses[origin].items():
            _manifest({name: row})
            require(row["kind"] in {"file", "directory"}, "Notice must be an admitted file/directory")
            if origin == "source":
                require(rows.get(name) == row, "Notice differs from source manifest")
            else:
                require(toolchain.get(name) == row, "Notice differs from toolchain manifest")
            # The source subtree is the prefix before its generated _output directory.
            fork = next(iter(binaries.values()))["relative"].split("/_output/", 1)[0]
            relative = fork + "/" + name if origin == "source" else name
            label = "source" if origin == "source" else "toolchain"
            notices[label + "/" + name] = dict(row, path=_path(root, relative))
    require(notices and len(notices) <= 2000, "Notice member closure")
    fork = next(iter(binaries.values()))["relative"].split("/_output/", 1)[0]
    return audit, root, rows, binaries, notices, fork


def _info(name, row, epoch):
    info = tarfile.TarInfo(name)
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = epoch
    info.mode = row.get("mode", 0o777)
    info.type = {"file": tarfile.REGTYPE, "directory": tarfile.DIRTYPE,
                 "link": tarfile.SYMTYPE}[row["kind"]]
    info.size = row.get("bytes", 0) if row["kind"] == "file" else 0
    info.linkname = row.get("link", "")
    return info


class _Output:
    def __init__(self, stream, cap, budget, resident=True):
        self.stream, self.cap, self.budget, self.resident = stream, cap, budget, resident
        self.count, self.digest = 0, hashlib.sha256()

    def write(self, raw):
        self.budget.check()
        self.count += len(raw)
        require(self.count <= self.cap, "Archive output cap")
        if self.resident:
            self.budget.charge("write", len(raw))
        if self.stream is not None:
            require(self.stream.write(raw) == len(raw), "Short output write")
        self.digest.update(raw)
        return len(raw)

    def flush(self):
        if self.stream is not None:
            self.stream.flush()


def _emit(entries, stream, cap, epoch, budget, resident):
    output = _Output(stream, cap, budget, resident)
    compressed, archive, primary = None, None, None
    try:
        compressed = gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=epoch)
        archive = tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT)
        for name, row in sorted(entries.items()):
            budget.check()
            _name(name)
            info = _info(name, row, epoch)
            if row["kind"] == "file":
                with _reader(row["path"], row, budget) as source:
                    archive.addfile(info, source)
            else:
                if "path" in row:
                    before = row["path"].lstat()
                    if row["kind"] == "link":
                        require(stat.S_ISLNK(before.st_mode)
                                and os.readlink(row["path"]) == row["link"], "Source link changed")
                    else:
                        require(stat.S_ISDIR(before.st_mode)
                                and stat.S_IMODE(before.st_mode) == row["mode"], "Source directory changed")
                archive.addfile(info)
                if "path" in row:
                    require(identity(before) == identity(row["path"].lstat()), "Source metadata changed")
    except BaseException as error:
        primary = error
    actions = []
    if archive is not None:
        actions.append(("tar close", archive.close))
    if compressed is not None:
        actions.append(("gzip close", compressed.close))
    _finish(primary, actions)
    return {"bytes": output.count, "sha256": output.digest.hexdigest()}


def _archive(path, entries, cap, epoch, budget):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    stream, primary, result = None, None, None
    try:
        stream = os.fdopen(fd, "wb")
        result = _emit(entries, stream, cap, epoch, budget, True)
    except BaseException as error:
        primary = error
    actions = ([("archive flush", stream.flush), ("archive fsync", lambda: os.fsync(fd)),
                ("archive close", stream.close)] if stream is not None
               else [("archive fd close", lambda: os.close(fd))])
    _finish(primary, actions)
    repeat = _emit(entries, None, cap, epoch, budget, False)
    require(result == repeat, "Frozen-byte archive repetition differs")
    verify_archive(path, _portable(entries), epoch, budget, result["sha256"])
    return result


def _portable(entries):
    return {name: {key: value for key, value in row.items()
                   if key in {"kind", "mode", "bytes", "sha256", "link"}}
            for name, row in sorted(entries.items())}


def _tar_size(entries, epoch):
    size = 1024
    for name, row in entries.items():
        size += len(_info(name, row, epoch).tobuf(tarfile.PAX_FORMAT))
        size += ((row.get("bytes", 0) + 511) // 512 * 512) if row["kind"] == "file" else 0
    return (size + 10239) // 10240 * 10240


def _gzip_bound(size):
    # Conservative stored-block deflate bound plus fixed gzip header/trailer.
    return size + (size // 16383 + 1) * 5 + 18


def _reserve(budget, reads, decoded, writes):
    budget.reservation = {"additional_read_max": reads, "additional_decoded_max": decoded,
                          "additional_resident_write_max": writes,
                          "proof_reservation_in_write_max": 64 * MIB,
                          "repeat_archive_output": "hash/count sink, no resident second copy"}
    require(budget.read_bytes + reads <= budget.read_cap
            and budget.decoded_bytes + decoded <= budget.decoded_cap
            and budget.write_bytes + writes <= budget.write_cap,
            "Complete packing pass maxima cannot be reserved")


class _Inflate:
    """Read exactly one bounded gzip stream and validate its CRC and compressed end."""
    def __init__(self, source, budget):
        self.source, self.budget = source, budget
        self.z = zlib.decompressobj(31)
        self.pending, self.buffer, self.ended = b"", bytearray(), False

    def read(self, amount):
        while len(self.buffer) < amount and not self.ended:
            raw = self.pending or self.source.read(65536)
            require(raw, "Truncated gzip stream")
            decoded = self.z.decompress(raw, 65536)
            self.budget.charge("decoded", len(decoded))
            self.buffer.extend(decoded)
            self.pending = self.z.unconsumed_tail
            if self.z.eof:
                require(not self.z.unused_data and not self.pending
                        and not self.source.read(1), "Trailing gzip member or bytes")
                self.ended = True
        result = bytes(self.buffer[:amount])
        del self.buffer[:amount]
        return result


def _exact(stream, size):
    raw = stream.read(size)
    require(len(raw) == size, "Truncated tar record")
    return raw


def _pax(raw):
    fields = {}
    while raw:
        prefix, separator, _tail = raw.partition(b" ")
        require(separator and prefix.isdigit(), "Malformed PAX length")
        size = int(prefix)
        require(0 < size <= len(raw) and raw[size-1:size] == b"\n", "PAX length mismatch")
        key, separator, value = raw[len(prefix)+1:size-1].partition(b"=")
        require(separator and key in (b"path", b"linkpath") and key not in fields,
                "Unsupported/duplicate PAX field")
        fields[key] = value.decode("utf-8")
        raw = raw[size:]
    return fields


def verify_archive(path, expected, epoch, budget, expected_sha256=None):
    """Independently check canonical headers, exact payloads, finite PAX and gzip end."""
    _manifest(expected, file_cap=320 * MIB)
    pin = {"bytes": Path(path).stat().st_size, "sha256": expected_sha256}
    require(pin["bytes"] <= 640 * MIB, "Archive byte cap")
    with _reader(path, pin, budget) as source:
        stream = _Inflate(source, budget)
        seen = set()
        while True:
            header = _exact(stream, 512)
            if header == bytes(512):
                require(_exact(stream, 512) == bytes(512), "Tar end marker")
                while rest := stream.read(65536):
                    require(not any(rest), "Trailing tar content")
                break
            original = header
            info = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
            fields = {}
            if info.type == tarfile.XHDTYPE:
                require(info.size <= 65536, "PAX header cap")
                payload = _exact(stream, info.size)
                padding = _exact(stream, -info.size % 512)
                require(not any(padding), "PAX padding")
                fields = _pax(payload)
                header = _exact(stream, 512)
                original += payload + padding + header
                info = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
            name = fields.get(b"path", info.name)
            if info.type == tarfile.DIRTYPE and name.endswith("/"):
                name = name[:-1]
            _name(name)
            require(name not in seen and name in expected, "Duplicate/extra archive member")
            seen.add(name)
            row = expected[name]
            canonical_header = _info(name, row, epoch).tobuf(tarfile.PAX_FORMAT)
            require(original == canonical_header, "Noncanonical or unsupported tar header")
            digest = hashlib.sha256()
            remaining = row.get("bytes", 0) if row["kind"] == "file" else 0
            while remaining:
                raw = _exact(stream, min(remaining, 65536))
                digest.update(raw)
                remaining -= len(raw)
            if row["kind"] == "file":
                require(digest.hexdigest() == row["sha256"], "Archive payload hash differs")
            require(not any(_exact(stream, -info.size % 512)), "Tar payload padding")
        require(seen == set(expected), "Missing archive members")


def _save(path, raw, budget, durable=True, proof=True):
    if proof:
        budget.charge("proof", len(raw))
    budget.charge("write", len(raw))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    primary = None
    try:
        offset = 0
        while offset < len(raw):
            count = os.write(fd, raw[offset:])
            require(0 < count <= len(raw) - offset, "Output write stalled or exceeded payload")
            offset += count
    except BaseException as error:
        primary = error
    actions = [("output fsync", lambda: os.fsync(fd))] if durable else []
    _finish(primary, actions + [("output close", lambda: os.close(fd))])


def _operate(output, budget, action):
    budget.check()
    output = Path(output)
    require(output.is_absolute() and output.parent.resolve(strict=True) == output.parent,
            "Canonical fresh output required")
    require(shutil.disk_usage(output.parent).free >= 4 * GIB, "Packing initial capacity hold")
    output.mkdir(mode=0o700)
    primary, result = None, None
    try:
        result = action(output)
        require(shutil.disk_usage(output).free >= 2 * GIB, "Packing headroom hold")
        _save(output / "expected.json", canonical(result), budget)
    except BaseException as error:
        primary = error
        try:
            _save(output / "failure.json", canonical({"status": "failed", "primary": repr(error),
                "notes": list(getattr(error, "__notes__", ())),
                "budget": budget.snapshot(), "partial_output": str(output),
                "qualified": False, "no_automatic_retry_or_cleanup": True}), budget)
        except BaseException as secondary:
            primary.add_note("Failure evidence error " + repr(secondary))
    try:
        budget.check(terminal=True)
    except BaseException as error:
        if primary is None:
            primary = error
        else:
            primary.add_note("Terminal accounting error " + repr(error))
    if primary is not None:
        primary.add_note("Preserve partial artifact preparation at " + str(output))
        raise primary
    return result


def _base_result(candidate, audit):
    return {"kind": "ColumboPortableArtifactInputs", "schema_version": 1,
        "status": "offline_prepared", "epoch": int(audit["source"]["epoch"]),
        "measurement_scope": "before_final_persistence", "terminal_budget_verified": False,
        "source": audit["source"], "audit_sha256": _sha(candidate.audit),
        "acceptance_sha256": _sha(candidate.acceptance), "platform": "linux/amd64",
        "qualification": {"native_runtime": False, "images": False, "rights": False,
                          "publication": False, "normal_consumer": False},
        "native_requirements": {row["path"].rsplit("/", 1)[-1]: {
            "CGO_ENABLED": row["CGO_ENABLED"], "ELF_needed_lines": row["ELF_needed_lines"]}
            for row in audit["remaining_packaging_handoff"]["binary_receipt_projection"]}}


def prepare_node_archive(candidate, source_root, output, budget=None):
    """Package six exact binaries, complete patched source and admitted notices."""
    budget = budget or Budget()
    def action(directory):
        _save(directory / "private-source.json", canonical({"source_root": str(source_root),
              "audit_sha256": _sha(candidate.audit)}), budget)
        audit, root, rows, binaries, notices, fork = _inputs(candidate, source_root, budget)
        epoch = int(audit["source"]["epoch"])
        source = {"kubernetes": {"kind": "directory", "mode": 0o755}}
        source.update({"kubernetes/" + name: dict(row, path=_path(root, fork + "/" + name))
                       for name, row in rows.items()})
        source_tar = _tar_size(source, epoch)
        source_bound = _gzip_bound(source_tar)
        source_input = sum(row.get("bytes", 0) + 1 for row in source.values() if row["kind"] == "file")
        estimate = {"kubernetes/kubernetes-src.tar.gz": {
            "kind": "file", "mode": 0o400, "bytes": source_bound}}
        estimate.update({"kubernetes/node/bin/" + role: binaries[role] for role in NODE_ROLES})
        estimate.update({"kubernetes/LICENSES/" + name: row for name, row in notices.items()})
        estimate["kubernetes"] = {"kind": "directory", "mode": 0o755}
        node_tar = _tar_size(estimate, epoch)
        node_bound = _gzip_bound(node_tar)
        node_input = sum(row.get("bytes", 0) + 1 for row in estimate.values() if row["kind"] == "file")
        require(source_bound <= 320 * MIB and node_bound <= 640 * MIB, "Archive maxima exceed caps")
        _reserve(budget, 2 * source_input + source_bound + 1 + 2 * node_input + node_bound + 1,
                 source_tar + node_tar, source_bound + node_bound + 64 * MIB)
        source_archive = _archive(directory / "source.tar.gz", source, 320 * MIB, epoch, budget)
        node = {"kubernetes": {"kind": "directory", "mode": 0o755},
                "kubernetes/kubernetes-src.tar.gz": dict(source_archive, kind="file", mode=0o400,
                                                        path=directory / "source.tar.gz")}
        for role in NODE_ROLES:
            row = binaries[role]
            node["kubernetes/node/bin/" + role] = dict(row, path=_path(root, row["relative"]))
        node.update({"kubernetes/LICENSES/" + name: row for name, row in notices.items()})
        node_archive = _archive(directory / "node.tar.gz", node, 640 * MIB, epoch, budget)
        result = _base_result(candidate, audit)
        result.update(source_archive=source_archive, node_archive=node_archive,
                      source_members=_portable(source), node_members=_portable(node),
                      budget=budget.snapshot())
        return result
    return _operate(output, budget, action)


def _bases(bases):
    require(isinstance(bases, dict) and set(bases) == set(BASE_ROLES), "Three explicit base inputs required")
    for role, row in bases.items():
        require(set(row) == {"source_ref", "config_digest", "platform", "proof_sha256"}
                and re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9_./-]+@sha256:[0-9a-f]{64}",
                                 row["source_ref"]) is not None
                and re.fullmatch(r"sha256:[0-9a-f]{64}", row["config_digest"]) is not None
                and re.fullmatch(r"[0-9a-f]{64}", row["proof_sha256"]) is not None
                and row["proof_sha256"] != "0" * 64
                and row["config_digest"] != "sha256:" + "0" * 64
                and not row["source_ref"].endswith("sha256:" + "0" * 64)
                and row["platform"] == "linux/amd64"
                and row["source_ref"].partition("@")[0] == BASE_REPOSITORIES[role],
                "Missing/foreign base identity")


def prepare_image_contexts(candidate, source_root, base_inputs, output, budget=None):
    """Prepare four finite contexts. Actual builder, OCI and capability proof remain open."""
    base_inputs = _json(canonical(base_inputs))
    _bases(base_inputs)
    budget = budget or Budget()
    def action(directory):
        _save(directory / "private-source.json", canonical({"source_root": str(source_root),
              "audit_sha256": _sha(candidate.audit)}), budget)
        audit, root, _rows, binaries, notices, _fork = _inputs(candidate, source_root, budget)
        epoch = int(audit["source"]["epoch"])
        notice_tar = _tar_size(notices, epoch)
        notice_bound = _gzip_bound(notice_tar)
        notice_input = sum(row["bytes"] + 1 for row in notices.values() if row["kind"] == "file")
        image_bytes = sum(binaries[role]["bytes"] for role in IMAGE_ROLES)
        require(notice_bound <= 16 * MIB and image_bytes + 4 * notice_bound + MIB <= 384 * MIB,
                "Complete context maxima exceed caps")
        _reserve(budget, 3 * image_bytes + 12 + 4 * (2 * notice_input + 2 * notice_bound + 2)
                 + MIB, 4 * notice_tar, image_bytes + 4 * notice_bound + 64 * MIB)
        result = _base_result(candidate, audit)
        contexts = {}
        for role in IMAGE_ROLES:
            target = directory / role
            target.mkdir(mode=0o700)
            row = binaries[role]
            # Context files are transient, fully read back before their durable manifest.
            with _reader(_path(root, row["relative"]), row, budget) as stream:
                raw = b"".join(iter(lambda: stream.read(65536), b""))
            _save(target / role, raw, budget, durable=False, proof=False)
            os.chmod(target / role, 0o755)
            copied = dict(row, identity=list(identity((target / role).stat())))
            _bytes(target / role, copied, budget, 128 * MIB)
            notice_archive = _archive(target / "notices.tar.gz", notices, 16 * MIB, epoch, budget)
            base = base_inputs["proxy" if role == "kube-proxy" else "runner"]["source_ref"]
            recipe = "FROM " + base + "\n"
            if role == "kube-apiserver":
                recipe = ("FROM " + base_inputs["setcap"]["source_ref"] + " AS cap\n"
                          "COPY kube-apiserver /kube-apiserver\n"
                          "RUN setcap cap_net_bind_service=+ep /kube-apiserver\nFROM " + base + "\n"
                          "COPY --from=cap /kube-apiserver /usr/local/bin/kube-apiserver\n")
            else:
                recipe += "COPY " + role + " /usr/local/bin/" + role + "\n"
            recipe += "COPY notices.tar.gz /usr/share/doc/continuum/notices.tar.gz\n"
            _save(target / "Dockerfile", recipe.encode(), budget, durable=False)
            files = {role: {"bytes": row["bytes"], "sha256": row["sha256"], "mode": 0o755},
                     "Dockerfile": {"bytes": len(recipe.encode()), "sha256": _sha(recipe.encode()),
                                    "mode": 0o400}, "notices.tar.gz": dict(notice_archive, mode=0o400)}
            for name, pin in files.items():
                _bytes(target / name, pin, budget, 128 * MIB)
            contexts[role] = {"files": files, "bases": base_inputs,
                              "capability_xattr_qualified": False}
        require(sum(pin["bytes"] for ctx in contexts.values() for pin in ctx["files"].values())
                <= 384 * MIB, "Context aggregate cap")
        result.update(contexts=contexts, budget=budget.snapshot())
        return result
    return _operate(output, budget, action)
