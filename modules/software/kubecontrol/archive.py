"""Bounded input and archive verification for instrumented Kubernetes."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import tarfile
import time
import zlib

MIB = 1024 ** 2
GIB = 1024 ** 3
NODE_ROLES = ("kubelet", "kubeadm", "kubectl", "kubectl-convert", "kube-proxy", "kube-log-runner")
IMAGE_ROLES = ("kube-apiserver", "kube-controller-manager", "kube-scheduler", "kube-proxy")
BINARY_ROLES = NODE_ROLES + IMAGE_ROLES[:3]


def require(value, message):
    """Hold a malformed or inconsistent artifact without repairing it."""
    if not value:
        raise ValueError(message)


def identity(info):
    """Record stable no-follow input metadata through readback."""
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def finish(primary, actions):
    """Run every finalizer and preserve the first failure."""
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
        """Keep the last 30 seconds available for final persistence and verification."""
        require(time.monotonic() - self.started <= (600 if terminal else 570), "Packing wall cap")
        require(time.process_time() - self.cpu_started <= 180, "Packing CPU cap")

    def charge(self, kind, amount):
        """Count attempted bytes even when this operation exceeds its cap."""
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


def member_name(name):
    """Require a canonical, relative archive member name."""
    require(isinstance(name, str) and name and name == str(PurePosixPath(name))
            and not name.startswith("/") and ".." not in PurePosixPath(name).parts
            and "\0" not in name and len(name.encode()) <= 4096, "Unsafe member name")
    return name


@contextmanager
def reader(path, row, budget):
    """Read the exact pinned file through a bounded descriptor."""
    size = row["bytes"]
    require(type(size) is int and 0 <= size <= 640 * MIB, "Input size cap")
    budget.check()
    budget.charge("read", size + 1)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
                """Hash each block and never read beyond the declared input size."""
                nonlocal remaining
                budget.check()
                chunk = os.read(fd, min(65536, remaining) if amount < 0
                                else min(amount, remaining))
                remaining -= len(chunk)
                digest.update(chunk)
                return chunk
        yield Reader()
        require(remaining == 0 and not os.read(fd, 1), "Short or growing input")
        require(row.get("sha256") is None or digest.hexdigest() == row["sha256"],
                "Input hash changed")
        require(identity(before) == identity(os.fstat(fd)) == identity(Path(path).lstat()),
                "Input changed during read")
    except BaseException as error:
        primary = error
        error.add_note("Pinned input " + str(path) + " expected_sha256=" + str(row.get("sha256")))
    finish(primary, [("input close", lambda: os.close(fd))])


def read_bytes(path, row, budget, cap=16 * MIB):
    """Read an entire contract within the per-file and shared limits."""
    require(row["bytes"] <= cap, "Contract size cap")
    with reader(path, row, budget) as stream:
        chunks = []
        while chunk := stream.read(65536):
            chunks.append(chunk)
        return b"".join(chunks)


def check_manifest(rows, file_cap=32 * MIB):
    """Check member pins, modes, links and parents before admitting a payload."""
    require(isinstance(rows, dict) and len(rows) <= 35000, "Source member cap")
    for name, row in rows.items():
        member_name(name)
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


def tar_info(name, row, epoch):
    """Build the common canonical header for packing and verification."""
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


class _Inflate:
    """Read exactly one bounded gzip stream and validate its CRC and compressed end."""
    def __init__(self, source, budget):
        self.source, self.budget = source, budget
        self.z = zlib.decompressobj(31)
        self.pending, self.buffer, self.ended = b"", bytearray(), False

    def read(self, amount):
        """Charge decoded blocks before returning up to the requested byte count."""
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
    check_manifest(expected, file_cap=320 * MIB)
    pin = {"bytes": Path(path).stat().st_size, "sha256": expected_sha256}
    require(pin["bytes"] <= 640 * MIB, "Archive byte cap")
    with reader(path, pin, budget) as source:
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
            member_name(name)
            require(name not in seen and name in expected, "Duplicate/extra archive member")
            seen.add(name)
            row = expected[name]
            canonical_header = tar_info(name, row, epoch).tobuf(tarfile.PAX_FORMAT)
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
