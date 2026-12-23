"""Offline checks for QEMU's pinned guest Python build."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.infrastructure.qemu import build_guest_python as builder
from modules.infrastructure.qemu import python_bootstrap

# pylint: disable=protected-access


class BuildGuestPythonTests(unittest.TestCase):
    """Use tiny stand-ins for the source inputs and real packaging and trust checks."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.output = self.root / "published"
        self.enterContext(patch.object(os, "geteuid", return_value=1000))

    def test_stages_every_digest_before_extracting_or_executing(self):
        """A wrong final wheel must stop the build before the first tool runs."""
        pins = {}
        for name in builder._INPUTS:
            (self.inputs / name).write_bytes(name.encode())
            pins[name] = (len(name), hashlib.sha256(name.encode()).hexdigest())
        last = self.inputs / builder._WHEEL
        last.write_bytes(b"X" * last.stat().st_size)
        with (
            patch.object(builder, "_INPUTS", pins),
            patch.object(builder, "_compile") as compile_sources,
            self.assertRaisesRegex(ValueError, "SHA-256"),
        ):
            builder.build(self.inputs, self.output)
        compile_sources.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_refuses_link_fifo_and_oversized_input(self):
        """Inputs must be bounded regular files, even when the path points at a FIFO."""
        path = self.inputs / builder._PYTHON
        for kind in ("link", "fifo", "size"):
            if kind == "link":
                path.symlink_to(self.root)
            elif kind == "fifo":
                os.mkfifo(path)
            else:
                with path.open("xb") as stream:
                    stream.truncate(builder._INPUTS[path.name][0] + 1)
            with self.subTest(kind=kind), self.assertRaises((ValueError, OSError)):
                builder.build(self.inputs, self.output)
            self.assertFalse(self.output.exists())
            path.unlink()

    def test_preexisting_output_is_preserved(self):
        """A previously issued bundle or a dangling alias cannot be replaced."""
        self.output.mkdir()
        sentinel = self.output / "preserve"
        sentinel.write_bytes(b"earlier")
        with self.assertRaises(FileExistsError):
            builder.build(self.inputs, self.output)
        self.assertEqual(sentinel.read_bytes(), b"earlier")
        alias = self.root / "alias"
        alias.symlink_to(self.root / "absent")
        with self.assertRaises(FileExistsError):
            builder.build(self.inputs, alias)
        self.assertTrue(alias.is_symlink())

    def _pack(self, root, mode, mtime):
        directory = root / "bundle/python/bin"
        directory.mkdir(parents=True)
        executable = directory / "python3.12"
        executable.write_bytes(b"executable")
        executable.chmod(mode)
        os.utime(executable, (mtime, mtime))
        (directory / "python").symlink_to("python3.12")
        builder._package(root)
        return root / builder._ARCHIVE, root / builder._MANIFEST

    def test_package_is_relocatable_and_deterministic(self):
        """Only the payload and executable bits may affect package identity."""
        first = self._pack(self.root / "a", 0o700, 12345)
        second = self._pack(self.root / "b", 0o755, 78901)
        self.assertEqual([path.read_bytes() for path in first],
                         [path.read_bytes() for path in second])
        with tarfile.open(first[0]) as archive:
            members = list(archive)
            self.assertEqual([m.name for m in members],
                             ["python", "python/bin", "python/bin/python", "python/bin/python3.12"])
            self.assertTrue(all(m.mtime == m.uid == m.gid == 0 for m in members))
            self.assertEqual(members[2].linkname, "python3.12")
            self.assertEqual(members[-1].mode, 0o755)
        rows = json.loads(first[1].read_bytes())
        self.assertEqual(rows[-1]["sha256"], hashlib.sha256(b"executable").hexdigest())
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            python_bootstrap.prepare_bundle(*first)

    def test_only_the_build_copy_uses_the_recorded_diagnostic_path(self):
        """A compiler diagnostic uses the original location without modifying installed headers."""
        path = self.root / "python/include/python3.12/cpython/bytesobject.h"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture\n")
        headers = builder._build_headers(self.root)
        directive, contents = (headers / "cpython/bytesobject.h").read_bytes().split(b"\n", 1)
        self.assertEqual(directive, b'#line 1 "/tmp/continuum-br23-python312.fM3aabuo/python/'
                         b'include/python3.12/cpython/bytesobject.h"')
        self.assertEqual(path.read_bytes(), b"fixture\n")
        self.assertEqual(contents, path.read_bytes())

    def test_failed_build_or_pin_check_never_creates_output(self):
        """Neither a compiler failure nor a wrong output digest can produce a usable pair."""
        with (
            patch.object(builder, "_stage"),
            patch.object(builder, "_compile") as compile_sources,
            patch.object(builder, "_assemble"),
            patch.object(builder, "_package"),
            patch.object(builder, "prepare_bundle") as verify,
        ):
            compile_sources.side_effect = subprocess.CalledProcessError(1, ["setup.py"])
            with self.assertRaises(subprocess.CalledProcessError):
                builder.build(self.inputs, self.output)
            verify.assert_not_called()
            self.assertFalse(self.output.exists())
            compile_sources.side_effect = None
            verify.side_effect = ValueError("digest mismatch")
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                builder.build(self.inputs, self.output)
            self.assertFalse(self.output.exists())

    def test_only_frozen_verified_bytes_reach_private_output(self):
        """The verifier returns immutable bytes independent of the build workspace."""
        verified = SimpleNamespace(archive_bytes=b"frozen", manifest_bytes=b"members")
        with (
            patch.object(builder, "_stage"),
            patch.object(builder, "_compile"),
            patch.object(builder, "_assemble"),
            patch.object(builder, "_package"),
            patch.object(builder, "prepare_bundle", return_value=verified),
        ):
            builder.build(self.inputs, self.output)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for name, value in ((builder._ARCHIVE, b"frozen"), (builder._MANIFEST, b"members")):
            path = self.output / name
            self.assertEqual(path.read_bytes(), value)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
