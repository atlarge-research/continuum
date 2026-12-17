"""Portable packaging tests use tiny generated source and binary fixtures only."""
import hashlib
import gzip
import json
import os
from pathlib import Path
import tempfile
import tarfile
import unittest
from unittest import mock
import zlib

from modules.software.kubecontrol import archive
from projects.columbo import artifacts


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def create_candidate(root):
    """Build the same pinned fixture for the packager and node admission."""
    source = root / "work"
    source.mkdir(mode=0o700)
    fork = source / "source/fork"
    fork.mkdir(parents=True)
    rows = {}
    for name, raw in (("LICENSE", b"source license\n"), (".hidden", b"hidden\n"),
                      ("long/" + "x" * 110, b"long path\n")):
        path = fork / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o644)
        rows[name] = {"kind": "file", "mode": 0o644, "bytes": len(raw), "sha256": sha(raw)}
    rows["long"] = {"kind": "directory", "mode": 0o755}
    (fork / "long").chmod(0o755)
    (fork / "link").symlink_to(".hidden")
    rows["link"] = {"kind": "link", "link": ".hidden"}
    (fork / "docs/LICENSES").mkdir(parents=True)
    for name in ("docs", "docs/LICENSES"):
        (fork / name).chmod(0o755)
        rows[name] = {"kind": "directory", "mode": 0o755}
    go_license = source / "go/LICENSE"
    go_license.parent.mkdir()
    go_license.write_bytes(b"Go license\n")
    go_license.chmod(0o644)
    go_row = {"kind": "file", "mode": 0o644, "bytes": 11, "sha256": sha(b"Go license\n")}
    licenses = {"source": {"LICENSE": rows["LICENSE"], "docs/LICENSES": rows["docs/LICENSES"]},
                "go": {"go/LICENSE": go_row}}
    metadata = {}
    for name, value in (("source-patched.json", rows), ("source-after.json", rows),
                        ("licenses.json", licenses),
                        ("toolchain-manifest.json", {"go/LICENSE": go_row})):
        raw = (json.dumps(value, sort_keys=True) + "\n").encode()
        (source / name).write_bytes(raw)
        metadata[str(source / name)] = {"bytes": len(raw), "sha256": sha(raw)}
    binaries = []
    for role in artifacts.BINARY_ROLES:
        path = fork / "_output/dockerized/bin/linux/amd64" / role
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = (role + " fixture\n").encode()
        path.write_bytes(raw)
        path.chmod(0o755)
        binaries.append({"path": str(path), "bytes": len(raw), "sha256": sha(raw),
            "identity": list(artifacts.identity(path.stat())),
            "CGO_ENABLED": "1" if role == "kubelet" else "0",
            "ELF_needed_lines": ["fixture dynamic requirement"] if role == "kubelet" else []})
    audit = {"verdict": "CLEAR_SOURCE_BUILD_FUNCTIONAL_CANDIDATE_ONLY", "root": str(source),
        "source": {"commit": "1" * 40, "patch_sha256": "2" * 64,
                   "epoch": "1794147200", "version": "fixture dirty derivative",
                   "patched_equal_after": True, "source_notices": 2, "Go_notices": 1},
        "metadata_descriptors": metadata,
        "remaining_packaging_handoff": {"binary_receipt_projection": binaries}}
    acceptance = {"source_functional_candidate_accepted": True,
                  "actual_audit_sha256": sha(artifacts.canonical(audit)),
                  "source_patch_sha256": "2" * 64}
    (root / "audit.json").write_bytes(artifacts.canonical(audit))
    (root / "acceptance.json").write_bytes(artifacts.canonical(acceptance))
    candidate = artifacts.load_candidate(root / "audit.json", sha(artifacts.canonical(audit)),
        root / "acceptance.json", sha(artifacts.canonical(acceptance)))
    return source, candidate


class ColumboArtifactTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_node_archive_exact_layout_source_notices_and_deterministic_repeat(self):
        source, candidate = create_candidate(self.root)
        first = artifacts.prepare_node_archive(candidate, source, self.root / "one")
        second = artifacts.prepare_node_archive(candidate, source, self.root / "two")
        self.assertEqual(first["node_archive"]["sha256"], second["node_archive"]["sha256"])
        self.assertEqual(first["source_archive"]["sha256"], second["source_archive"]["sha256"])
        members = first["node_members"]
        self.assertEqual({name.rsplit("/", 1)[-1] for name in members
                          if name.startswith("kubernetes/node/bin/")}, set(artifacts.NODE_ROLES))
        self.assertIn("kubernetes/kubernetes-src.tar.gz", members)
        self.assertIn("kubernetes/LICENSES/source/LICENSE", members)
        self.assertIn("kubernetes/LICENSES/toolchain/go/LICENSE", members)
        self.assertIn("kubernetes/.hidden", first["source_members"])
        self.assertFalse(first["qualification"]["native_runtime"])
        self.assertEqual(first["native_requirements"]["kubelet"]["CGO_ENABLED"], "1")
        self.assertEqual(first["status"], "offline_prepared")
        archive.verify_archive(self.root / "one/node.tar.gz", members, first["epoch"],
                               artifacts.Budget())

    def test_corrupt_role_and_existing_output_fail_without_repair(self):
        source, candidate = create_candidate(self.root)
        path = source / "source/fork" / "_output/dockerized/bin/linux/amd64/kubelet"
        path.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            artifacts.prepare_node_archive(candidate, source, self.root / "bad")
        self.assertTrue((self.root / "bad/failure.json").is_file())
        with self.assertRaises(FileExistsError):
            artifacts.prepare_node_archive(candidate, source, self.root / "bad")

    def test_four_contexts_require_explicit_all_stage_pins(self):
        source, candidate = create_candidate(self.root)
        with self.assertRaises(ValueError):
            artifacts.prepare_image_contexts(candidate, source, {}, self.root / "absent")
        self.assertFalse((self.root / "absent").exists())
        bases = {role: {"source_ref": artifacts.BASE_REPOSITORIES[role] + "@sha256:" + str(i) * 64,
                       "config_digest": "sha256:" + "a" * 64, "platform": "linux/amd64",
                       "proof_sha256": "b" * 64}
                 for i, role in enumerate(artifacts.BASE_ROLES, 1)}
        result = artifacts.prepare_image_contexts(candidate, source, bases, self.root / "contexts")
        self.assertEqual(set(result["contexts"]), set(artifacts.IMAGE_ROLES))
        self.assertFalse(result["qualification"]["images"])
        recipe = (self.root / "contexts/kube-apiserver/Dockerfile").read_text()
        self.assertIn("cap_net_bind_service=+ep", recipe)
        self.assertIn(bases["setcap"]["source_ref"], recipe)
        for role in artifacts.IMAGE_ROLES:
            self.assertTrue((self.root / "contexts" / role / "notices.tar.gz").is_file())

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
        archive.verify_archive(valid, {info.name: row}, epoch, artifacts.Budget())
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
                archive.verify_archive(path, {info.name: row}, epoch, artifacts.Budget())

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

    def test_canonical_long_pax_directory_roundtrips_production_archive(self):
        name = ("kubernetes/LICENSES/vendor/go.opentelemetry.io/contrib/instrumentation/"
                "github.com/emicklei/go-restful")
        self.assertEqual(len((name + "/").encode()), 102)
        entries = {name: {"kind": "directory", "mode": 0o775}}
        epoch = 1794147200
        path = self.root / "long-directory.tar.gz"
        result = artifacts._archive(path, entries, artifacts.MIB, epoch, artifacts.Budget())
        archive.verify_archive(path, entries, epoch, artifacts.Budget(), result["sha256"])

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
                archive.verify_archive(path, expected, epoch, artifacts.Budget())
        # A canonical directory header cannot satisfy a file or link manifest row.
        path = self.root / "kind-mismatch.tar.gz"
        path.write_bytes(gzip.compress(canonical + bytes(1024), mtime=epoch))
        for wrong in ({"kind": "file", "mode": 0o775, "bytes": 0, "sha256": sha(b"")},
                      {"kind": "link", "link": "target"}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                archive.verify_archive(path, {name: wrong}, epoch, artifacts.Budget())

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

    def test_failed_read_and_all_resource_reservations_never_reset(self):
        source, candidate = create_candidate(self.root)
        budget = artifacts.Budget(read_cap=1)
        with self.assertRaises(ValueError):
            artifacts.prepare_node_archive(candidate, source, self.root / "limited", budget)
        self.assertGreater(budget.read_bytes, 1)
        receipt = json.loads((self.root / "limited/failure.json").read_bytes())
        self.assertEqual(receipt["budget"]["read_bytes"], budget.read_bytes)
        for kind, maximum in (("read", 4 * artifacts.GIB), ("decoded", 2 * artifacts.GIB),
                              ("write", 2 * artifacts.GIB), ("proof", 64 * artifacts.MIB)):
            budget = artifacts.Budget()
            budget.charge(kind, maximum)
            with self.assertRaises(ValueError):
                budget.charge(kind, 1)
            self.assertEqual(getattr(budget, kind + "_bytes"), maximum + 1)

    def test_member_hash_mode_and_notice_closure_reject_tampering(self):
        source, candidate = create_candidate(self.root)
        (source / "source/fork" / "LICENSE").write_bytes(b"foreign license")
        with self.assertRaises(ValueError):
            artifacts.prepare_node_archive(candidate, source, self.root / "bad-notice")
        self.assertTrue((self.root / "bad-notice/failure.json").is_file())

    def test_archive_finalizers_preserve_exact_cancellation(self):
        path = self.root / "input"
        path.write_bytes(b"abc")
        path.chmod(0o644)
        original = KeyboardInterrupt("tar member")
        stream, compressed = mock.Mock(), mock.Mock()
        stream.addfile.side_effect = original
        stream.close.side_effect = OSError("tar close")
        compressed.close.side_effect = OSError("gzip close")
        entries = {"input": {"kind": "file", "mode": 0o644, "bytes": 3,
                              "sha256": sha(b"abc"), "path": path}}
        with mock.patch.object(artifacts.tarfile, "open", return_value=stream), \
                mock.patch.object(artifacts.gzip, "GzipFile", return_value=compressed), \
                mock.patch.object(artifacts.os, "fsync", side_effect=OSError("file fsync")) as sync:
            with self.assertRaises(KeyboardInterrupt) as caught:
                artifacts._archive(self.root / "partial.gz", entries, 10000, 1, artifacts.Budget())
        self.assertIs(caught.exception, original)
        stream.close.assert_called_once()
        compressed.close.assert_called_once()
        sync.assert_called_once()
        self.assertTrue((self.root / "partial.gz").exists())
        for label in ("Pinned input", "tar close", "gzip close", "archive fsync"):
            self.assertTrue(any(label in note for note in getattr(original, "__notes__")))

    def test_raw_write_finalizers_and_cleanup_only_errors_are_not_success(self):
        original = SystemExit(7)
        real_close = os.close
        def close(fd):
            real_close(fd)
            raise OSError("close secondary")
        with mock.patch.object(artifacts.os, "write", side_effect=original), \
                mock.patch.object(artifacts.os, "fsync", side_effect=OSError("sync secondary")), \
                mock.patch.object(artifacts.os, "close", side_effect=close):
            with self.assertRaises(SystemExit) as caught:
                artifacts._save(self.root / "partial", b"data", artifacts.Budget())
        self.assertIs(caught.exception, original)
        self.assertTrue((self.root / "partial").exists())
        self.assertEqual(len(getattr(original, "__notes__")), 2)
        with mock.patch.object(artifacts.os, "fsync", side_effect=OSError("sync only")):
            with self.assertRaisesRegex(OSError, "sync only"):
                artifacts._save(self.root / "sync-only", b"data", artifacts.Budget())

    def test_foreign_platform_base_and_source_acceptance_are_held(self):
        source, candidate = create_candidate(self.root)
        for value in ({}, {"runner": {}}, {role: {"source_ref": "foreign"}
                                          for role in artifacts.BASE_ROLES}):
            with self.assertRaises((ValueError, KeyError)):
                artifacts.prepare_image_contexts(candidate, source, value, self.root / "no-base")
        bases = {role: {"source_ref": artifacts.BASE_REPOSITORIES[role] + "@sha256:" + str(i) * 64,
                       "config_digest": "sha256:" + "a" * 64, "platform": "linux/amd64",
                       "proof_sha256": "b" * 64}
                 for i, role in enumerate(artifacts.BASE_ROLES, 1)}
        for key, value in (("platform", "linux/arm64"), ("proof_sha256", "0" * 64),
                           ("config_digest", "sha256:" + "0" * 64),
                           ("source_ref", "foreign.invalid/base@sha256:" + "c" * 64)):
            malformed = {role: dict(row) for role, row in bases.items()}
            malformed["runner"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                artifacts.prepare_image_contexts(candidate, source, malformed,
                                                  self.root / "no-base")
        self.assertFalse((self.root / "no-base").exists())
        audit = json.loads(candidate.audit)
        with self.assertRaises(ValueError):
            artifacts.SourceCandidate(bytearray(candidate.audit), candidate.acceptance)
        audit["verdict"] = "unreviewed"
        with self.assertRaises(ValueError):
            artifacts.SourceCandidate(artifacts.canonical(audit), candidate.acceptance)

    def test_terminal_persistence_cannot_return_a_late_success(self):
        budget = artifacts.Budget()
        original = TimeoutError("late terminal fixture")
        def check(terminal=False):
            if terminal:
                raise original
        with mock.patch.object(budget, "check", side_effect=check):
            with self.assertRaises(TimeoutError) as caught:
                artifacts._operate(self.root / "late", budget, lambda _root: {"qualified": False})
        self.assertIs(caught.exception, original)
        self.assertTrue((self.root / "late/expected.json").is_file())
        self.assertTrue(any("Preserve partial" in note for note in getattr(original, "__notes__")))

    def test_input_change_between_read_and_close_is_rejected(self):
        path = self.root / "raced"
        path.write_bytes(b"abc")
        row = {"bytes": 3, "sha256": sha(b"abc")}
        before = path.stat()
        budget = artifacts.Budget()
        with self.assertRaises(ValueError):
            with archive.reader(path, row, budget) as stream:
                self.assertEqual(stream.read(3), b"abc")
                path.write_bytes(b"abc")
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000000))
        self.assertEqual(budget.read_bytes, 4)


if __name__ == "__main__":
    unittest.main()
