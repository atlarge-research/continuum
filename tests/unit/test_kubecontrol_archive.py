"""Check portable Kubernetes node archives without research packaging dependencies."""

import gzip
import hashlib
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock
import zlib

from modules.software.kubecontrol import archive


def sha(raw):
    """Compute fixture digests independently of the archive reader."""
    return hashlib.sha256(raw).hexdigest()


class KubecontrolArchiveTests(unittest.TestCase):
    """Reject malformed tar streams and unsafe or changing inputs."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_tar_headers_payload_crc_and_end_are_checked_by_production_reader(self):
        epoch = 1794147200
        payload = b"payload"
        row = {"kind": "file", "mode": 0o644, "bytes": len(payload), "sha256": sha(payload)}
        info = tarfile.TarInfo("kubernetes/file")
        info.mode, info.mtime, info.size = 0o644, epoch, len(payload)
        header = info.tobuf(tarfile.PAX_FORMAT)
        normal = header + payload + bytes(-len(payload) % 512) + bytes(1024)
        valid = self.root / "valid.tar.gz"
        valid.write_bytes(gzip.compress(normal, mtime=epoch))
        archive.verify_archive(valid, {info.name: row}, epoch, archive.Budget())
        wrong_owner = tarfile.TarInfo(info.name)
        wrong_owner.mode, wrong_owner.mtime, wrong_owner.size = 0o644, epoch, len(payload)
        wrong_owner.uid = 1
        hardlink = tarfile.TarInfo(info.name)
        hardlink.type, hardlink.linkname = tarfile.LNKTYPE, "foreign"
        extras = {
            "payload": gzip.compress(header + b"foreign" + bytes(505) + bytes(1024)),
            "duplicate": gzip.compress(normal[:-1024] * 2 + bytes(1024)),
            "owner": gzip.compress(wrong_owner.tobuf() + normal[512:]),
            "hardlink": gzip.compress(hardlink.tobuf() + bytes(1024)),
            "checksum": gzip.compress(b"X" + normal[1:]),
            "crc": valid.read_bytes()[:-8] + bytes(8),
            "truncated": valid.read_bytes()[:-5],
            "trailing_tar": gzip.compress(normal + b"foreign"),
            "trailing_gzip": valid.read_bytes() + gzip.compress(b""),
        }
        for name, raw in extras.items():
            path = self.root / (name + ".gz")
            path.write_bytes(raw)
            with self.subTest(name=name), self.assertRaises(
                    (ValueError, tarfile.TarError, zlib.error)):
                archive.verify_archive(path, {info.name: row}, epoch, archive.Budget())

    def test_pax_and_source_link_types_have_finite_safe_subset(self):
        for rows in ({"../escape": {"kind": "directory"}},
                     {"link": {"kind": "link", "link": "../../escape"}},
                     {"x": {"kind": "device"}},
                     {"x": {"kind": "link", "link": "safe"},
                      "x/child": {"kind": "directory", "mode": 0o755}}):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                archive.check_manifest(rows)
        for raw in (b"19 comment=foreign\n", b"0 path=x\n", b"999 path=x\n",
                    b"10 path=x\n10 path=y\n"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                archive._pax(raw)

    def test_long_pax_directory_keeps_strict_names_types_and_raw_headers(self):
        name = "kubernetes/" + "long-directory/" * 7 + "leaf"
        row = {"kind": "directory", "mode": 0o775}
        expected, epoch = {name: row}, 1794147200
        canonical = archive.tar_info(name, row, epoch).tobuf(tarfile.PAX_FORMAT)
        cases = {}
        for label, effective in (("double_trailing", name + "//"),
                                 ("interior_double", name.replace("/", "//", 1) + "/"),
                                 ("absolute", "/" + name + "/"),
                                 ("traversal", name + "/../escape/"),
                                 ("dot", name + "/./"), ("root", "/"), ("empty", "")):
            info = archive.tar_info(name, row, epoch)
            info.pax_headers = {"path": effective}
            cases[label] = info.tobuf(tarfile.PAX_FORMAT)
        for label, attribute, value in (("mode", "mode", 0o755),
                                        ("epoch", "mtime", epoch + 1),
                                        ("owner", "uid", 1),
                                        ("file_type", "type", tarfile.REGTYPE),
                                        ("link_type", "type", tarfile.SYMTYPE)):
            info = archive.tar_info(name, row, epoch)
            setattr(info, attribute, value)
            info.pax_headers = {"path": name + "/"}
            cases[label] = info.tobuf(tarfile.PAX_FORMAT)
        for label, fields in (("unknown_pax", {"comment": "foreign"}),
                              ("linkpath", {"linkpath": "target"})):
            info = archive.tar_info(name, row, epoch)
            info.pax_headers = fields
            cases[label] = info.tobuf(tarfile.PAX_FORMAT)
        cases["duplicate_member"] = canonical * 2
        pax = tarfile.TarInfo.frombuf(canonical[:512], "utf-8", "strict")
        payload = canonical[512:512 + pax.size] * 2
        pax.size = len(payload)
        cases["duplicate_pax"] = (pax.tobuf(tarfile.USTAR_FORMAT) + payload
                                  + bytes(-len(payload) % 512) + canonical[-512:])
        for label, headers in cases.items():
            path = self.root / (label + ".tar.gz")
            path.write_bytes(gzip.compress(headers + bytes(1024), mtime=epoch))
            with self.subTest(label=label), self.assertRaises(ValueError):
                archive.verify_archive(path, expected, epoch, archive.Budget())
        # A canonical directory header cannot satisfy a file or link manifest row.
        path = self.root / "kind-mismatch.tar.gz"
        path.write_bytes(gzip.compress(canonical + bytes(1024), mtime=epoch))
        for wrong in ({"kind": "file", "mode": 0o775, "bytes": 0, "sha256": sha(b"")},
                      {"kind": "link", "link": "target"}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                archive.verify_archive(path, {name: wrong}, epoch, archive.Budget())

    def test_nonregular_input_is_rejected_without_waiting_for_a_writer(self):
        """A FIFO must reach the file type check without blocking during open."""
        path = self.root / "manifest"
        os.mkfifo(path)
        budget = archive.Budget()
        open_file = os.open

        def guarded_open(name, flags):
            self.assertTrue(flags & os.O_NONBLOCK, "refusing to block the test on a FIFO")
            return open_file(name, flags)

        with mock.patch.object(archive.os, "open", side_effect=guarded_open):
            with self.assertRaisesRegex(ValueError, "Input type/size/link mismatch"):
                archive.read_bytes(path, {"bytes": 0}, budget)
        self.assertEqual(budget.read_bytes, 1)

    def test_input_change_between_read_and_close_is_rejected(self):
        path = self.root / "raced"
        path.write_bytes(b"abc")
        row = {"bytes": 3, "sha256": sha(b"abc")}
        before = path.stat()
        budget = archive.Budget()
        with self.assertRaises(ValueError):
            with archive.reader(path, row, budget) as stream:
                self.assertEqual(stream.read(3), b"abc")
                path.write_bytes(b"abc")
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000000))
        self.assertEqual(budget.read_bytes, 4)


if __name__ == "__main__":
    unittest.main()
