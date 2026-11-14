"""Freeze and authenticate local OCI exports for a private transport lifetime."""

import os
from pathlib import Path
import re
import shutil
import stat
import tarfile

from .oci_image_archive import MAX_ARCHIVE, verify_oci_archive


def freeze_archive(source: Path, destination: Path):
    """Copy one admitted regular file through a stable descriptor, then verify its bytes."""
    if not source.is_absolute() or source.resolve() != source:
        raise ValueError("Expected a canonical absolute OCI archive")
    parent_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(parent_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise ValueError("OCI archive parent must be owner-private")
        descriptor = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=parent_fd)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_size > MAX_ARCHIVE):
                raise ValueError("Expected a bounded current-user regular OCI archive")
            destination.mkdir(mode=0o700)
            snapshot = destination / "source.tar"
            with snapshot.open("xb") as output:
                remaining = before.st_size
                while remaining:
                    chunk = stream.read(min(1024**2, remaining))
                    if not chunk:
                        raise ValueError("OCI archive changed while freezing")
                    output.write(chunk)
                    remaining -= len(chunk)
                if stream.read(1):
                    raise ValueError("OCI archive changed while freezing")
            after = os.fstat(stream.fileno())
            identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                     info.st_mtime_ns, info.st_ctime_ns)
            if identity(before) != identity(after):
                raise ValueError("OCI archive changed while freezing")
        current_parent = source.parent.stat()
        if (current_parent.st_dev, current_parent.st_ino) != (parent.st_dev, parent.st_ino):
            raise ValueError("OCI archive parent changed while freezing")
    finally:
        os.close(parent_fd)

    verified = verify_oci_archive(snapshot)
    layout = destination / "layout"
    (layout / "blobs" / "sha256").mkdir(mode=0o700, parents=True)
    with tarfile.open(snapshot, "r:") as archive:
        for member in archive:
            # Directory records never choose filesystem paths or permissions.
            if member.isdir():
                continue
            if not member.isfile() or (member.name not in {"index.json", "oci-layout"}
                                      and not re.fullmatch(r"blobs/sha256/[0-9a-f]{64}",
                                                           member.name)):
                raise ValueError("Unexpected OCI materialization member")
            with archive.extractfile(member) as stream, (layout / member.name).open("xb") as out:
                shutil.copyfileobj(stream, out, 1024**2)
    return layout, verified
