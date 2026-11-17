"""Explicit identity of the maintained Kata 3.1.3 public release input."""

from collections.abc import Mapping
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat

RELEASE_SHA256 = "266c906222c85b67867dea3c9bdb58c6da0b656be3a29f9e0bed227c939f3f26"
RELEASE_BYTES = 149377196


def resolve_option(value):
    """Validate a closed operator locator without controller filesystem effects."""
    if not isinstance(value, Mapping) or set(value) != {"archive", "sha256"}:
        raise ValueError("kata_artifact requires archive and sha256")
    name = value["archive"]
    if not isinstance(name, str) or not name.startswith("/") or name.startswith("//"):
        raise ValueError("kata_artifact requires a canonical absolute archive path")
    if (name != str(PurePosixPath(name)) or ".." in PurePosixPath(name).parts
        or name == "/" or any(ord(char) < 32 for char in name)):
        raise ValueError("kata_artifact requires a canonical absolute archive path")
    if value["sha256"] != RELEASE_SHA256:
        raise ValueError("kata_artifact requires a canonical absolute Kata 3.1.3 archive pin")
    return dict(value)


def verify_archive(value):
    """Hash the bounded no-follow release before any guest action is prepared."""
    option = resolve_option(value)
    path = Path(option["archive"])
    if path.resolve(strict=True) != path:
        raise ValueError("Kata archive must have a canonical physical path")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size != RELEASE_BYTES:
            raise ValueError("Kata release archive size/type differs")
        digest = hashlib.sha256()
        size = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            if size > RELEASE_BYTES:
                raise ValueError("Kata release archive grew beyond its bound")
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    if (digest.hexdigest() != option["sha256"]
        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise ValueError("Kata release archive hash changed or differs")
    return path
