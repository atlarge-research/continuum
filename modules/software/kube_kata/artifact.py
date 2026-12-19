"""Explicit identity of the maintained Kata 3.1.3 public release input."""

from collections.abc import Mapping
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat

RELEASE_SHA256 = "266c906222c85b67867dea3c9bdb58c6da0b656be3a29f9e0bed227c939f3f26"
RELEASE_BYTES = 149377196
# Executables from the pinned release, for replay without the original archive.
QEMU_SHA256 = "73cf9c4aa2dfa23be14ce4e1c3eaa01b31fe1db719e2e8ce67736450dfc3fc92"
SHIM_SHA256 = "dc3adf69d6e8b9066c49bf0139bb97b64f9908cae96f3d957ed2f52055333e09"
WITNESS_SHA256 = "bead5855ba3477c460d107bf1c8a85f1fcc7a2af2349df8ac16993924c4a42b2"
WITNESS_BYTES = 51253928
WITNESS_EXECUTABLE = "/opt/kata/bin/containerd-shim-kata-v2-r04-clock-witness"


def _canonical_path(name):
    return (isinstance(name, str) and name.startswith("/") and not name.startswith("//")
            and name == str(PurePosixPath(name)) and ".." not in PurePosixPath(name).parts
            and name != "/" and not any(ord(char) < 32 for char in name))


def resolve_option(value):
    """Validate a closed operator locator without controller filesystem effects."""
    if not isinstance(value, Mapping) or set(value) != {"archive", "sha256"}:
        raise ValueError("kata_artifact requires archive and sha256")
    name = value["archive"]
    if not _canonical_path(name):
        raise ValueError("kata_artifact requires a canonical absolute archive path")
    if value["sha256"] != RELEASE_SHA256:
        raise ValueError("kata_artifact requires a canonical absolute Kata 3.1.3 archive pin")
    return dict(value)


def verify_archive(value):
    """Hash the bounded no-follow release before any guest action is prepared."""
    option = resolve_option(value)
    return _verify_file(Path(option["archive"]), RELEASE_BYTES, RELEASE_SHA256,
                        "Kata release archive")


def resolve_clock_witness(value):
    """Recognize one private shim derivative without selecting it implicitly."""
    if (not isinstance(value, Mapping) or set(value) != {"path", "sha256"}
            or not _canonical_path(value["path"]) or value["sha256"] != WITNESS_SHA256):
        raise ValueError("clock_witness requires the exact private shim path and SHA-256")
    return dict(value)


def verify_clock_witness(value):
    """Hash the private witness without following links or accepting alternate bytes."""
    option = resolve_clock_witness(value)
    return _verify_file(Path(option["path"]), WITNESS_BYTES, WITNESS_SHA256, "Kata clock witness")


def _verify_file(path, size_limit, sha256, label):
    if path.resolve(strict=True) != path:
        raise ValueError(label+" must have a canonical physical path")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size != size_limit:
            raise ValueError(label+" size/type differs")
        digest = hashlib.sha256()
        size = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            if size > size_limit:
                raise ValueError(label+" grew beyond its bound")
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    if (size != size_limit or digest.hexdigest() != sha256
        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise ValueError(label+" hash changed or differs")
    return path
