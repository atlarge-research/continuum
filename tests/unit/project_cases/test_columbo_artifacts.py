"""Portable packaging tests use tiny generated source and binary fixtures only."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from modules.software.kubecontrol import archive
from projects.columbo import artifacts
from tests.unit.node_artifact_fixtures import create_candidate, sha


class ColumboArtifactTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_load_candidate_requires_both_external_pins_and_matching_receipts(self):
        """Valid file hashes alone cannot establish that the reviewer accepted this audit."""
        _, candidate = create_candidate(self.root)
        audit, acceptance = self.root / "audit.json", self.root / "acceptance.json"
        with self.assertRaises(ValueError):
            artifacts.load_candidate(audit, "0" * 64, acceptance, sha(candidate.acceptance))
        with self.assertRaises(ValueError):
            artifacts.load_candidate(audit, sha(candidate.audit), acceptance, "0" * 64)

        altered = json.loads(candidate.acceptance)
        altered["actual_audit_sha256"] = "0" * 64
        raw = artifacts.canonical(altered)
        acceptance.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "Source acceptance mismatch"):
            artifacts.load_candidate(audit, sha(candidate.audit), acceptance, sha(raw))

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

    def test_canonical_long_pax_directory_roundtrips_production_archive(self):
        name = ("kubernetes/LICENSES/vendor/go.opentelemetry.io/contrib/instrumentation/"
                "github.com/emicklei/go-restful")
        self.assertEqual(len((name + "/").encode()), 102)
        entries = {name: {"kind": "directory", "mode": 0o775}}
        epoch = 1794147200
        path = self.root / "long-directory.tar.gz"
        result = artifacts._archive(path, entries, artifacts.MIB, epoch, artifacts.Budget())
        archive.verify_archive(path, entries, epoch, artifacts.Budget(), result["sha256"])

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


if __name__ == "__main__":
    unittest.main()
