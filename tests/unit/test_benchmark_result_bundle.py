"""Offline tests for benchmark result receipts."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from modules.benchmarks import result_bundle as bundle


LEAF = "sha256:" + "a" * 64
CONFIG = "sha256:" + "b" * 64
LOCK = "sha256:" + "c" * 64


def _result():
    return {
        "run_id": "pilot-01", "procedure_id": "classify-images", "lock_sha256": LOCK,
        "resolved_inputs": {"frequency": 5, "duration": 30},
        "observed_images": [{
            "role": "publisher", "vm_id": 3, "source_ref": "docker.io/example/vision@" + LEAF,
            "staged_ref": "127.0.0.1:15300/publisher@" + LEAF,
            "manifest_digest": LEAF, "config_digest": CONFIG, "observed_image_id": CONFIG,
        }],
        "placements": [{
            "role": "publisher", "vm_id": 3, "guest_name": "endpoint0_user",
            "runtime_node": "endpoint0user",
        }],
        "counts": {"publisher.3.sent": 150, "publisher.3.received": 150},
        "metrics": {"publisher.3.latency_ms": 5.4},
        "outcome": {"status": "succeeded", "detail": None},
        "workload_cleanup": {"status": "succeeded", "detail": None},
        "deployment_teardown": {"requested": True, "status": "succeeded", "detail": None},
    }


class BenchmarkResultBundleTests(unittest.TestCase):
    """Validate real file durability, portable paths and evidence admission."""

    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workspace)
        self._invocation("invocation")

    def _invocation(self, name):
        self.root = self.workspace / name
        self.root.mkdir(mode=0o700)
        (self.root / "raw").mkdir()
        (self.root / "raw/publisher.stdout").write_bytes(b"example output\n")
        (self.root / "raw/publisher.stderr").write_bytes(b"")
        self.paths = {"publisher.stdout": "raw/publisher.stdout",
                      "publisher.stderr": "raw/publisher.stderr"}
        self.expected = ("publisher.stdout", "publisher.stderr")

    def _write(self, result=None, *, paths=None):
        return bundle.write_result_bundle(
            self.root, result=_result() if result is None else result,
            expected_artifact_roles=self.expected,
            artifact_paths=self.paths if paths is None else paths,
        )

    def test_moved_bundle_loads_offline_and_checks_exact_artifact_bytes(self):
        """Result remains self-contained after the original location disappears."""
        manifest = self._write()
        self.assertEqual(manifest, self.root / "result.json")
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        moved = self.workspace / "moved"
        self.root.rename(moved)
        result = bundle.load_result_bundle(moved)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["kind"], "ContinuumBenchmarkResult")
        self.assertEqual(result["acceptance"], {"passed": True, "missing_evidence": []})
        stdout = result["artifacts"]["publisher.stdout"]
        self.assertEqual(stdout["path"], "raw/publisher.stdout")
        self.assertEqual(stdout["size"], 15)
        digest = "sha256:" + hashlib.sha256(b"example output\n").hexdigest()
        self.assertEqual(stdout["sha256"], digest)
        (moved / stdout["path"]).write_bytes(b"other contents\n")
        with self.assertRaisesRegex(ValueError, "artifact.*publisher.stdout"):
            bundle.load_result_bundle(moved)

    def test_partial_failure_keeps_primary_outcome_and_missing_evidence(self):
        """Record available logs and missing fields without inventing success."""
        result = _result()
        result["outcome"] = {"status": "execution_failed", "detail": "publisher exited"}
        result["workload_cleanup"] = {"status": "failed", "detail": "container still present"}
        result["deployment_teardown"] = {"requested": True, "status": "failed", "detail": "VM"}
        result["metrics"] = {}
        (self.root / self.paths["publisher.stderr"]).unlink()
        self._write(result)
        observed = bundle.load_result_bundle(self.root)
        self.assertEqual(observed["outcome"], result["outcome"])
        self.assertEqual(observed["workload_cleanup"], result["workload_cleanup"])
        self.assertEqual(observed["deployment_teardown"], result["deployment_teardown"])
        self.assertEqual(observed["acceptance"], {
            "passed": False, "missing_evidence": ["artifact:publisher.stderr", "metrics"],
        })
        self.assertEqual(set(observed["artifacts"]), {"publisher.stdout"})

    def test_success_cannot_hide_missing_or_wrong_identity_and_failed_requested_cleanup(self):
        """Apply required evidence and cleanup rules even to a reported successful workload."""
        for kind in ("missing", "bad_identity", "workload_cleanup", "deployment_teardown"):
            with self.subTest(kind=kind):
                self._invocation(kind)
                result = _result()
                paths = self.paths
                if kind == "missing":
                    paths = {"publisher.stdout": self.paths["publisher.stdout"]}
                elif kind == "bad_identity":
                    result["observed_images"][0]["observed_image_id"] = LOCK
                else:
                    result[kind].update(status="failed", detail="cleanup error")
                self._write(result, paths=paths)
                receipt = bundle.load_result_bundle(self.root)
                self.assertEqual(receipt["outcome"]["status"], "succeeded")
                self.assertFalse(receipt["acceptance"]["passed"])

    def test_unsafe_artifact_paths_and_symlinks_are_refused(self):
        """Never follow absolute, traversal, symlink or non-regular artifact paths."""
        (self.root / "shortcut").symlink_to(self.root / "raw", target_is_directory=True)
        (self.root / "raw/link").symlink_to(self.root / "raw/publisher.stdout")
        os.mkfifo(self.root / "raw/fifo")
        for path in (
            "/tmp/foreign", "raw/../result.json", "raw//publisher.stdout",
            "shortcut/publisher.stdout",
            "raw/link", "raw/fifo", "result.json",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self._write(paths={"publisher.stdout": path})
        self.assertFalse((self.root / "result.json").exists())

    def test_reader_recomputes_acceptance_and_rejects_nonfinite_values(self):
        """An altered receipt cannot claim an outcome inconsistent with its evidence."""
        invalid = _result()
        invalid["metrics"]["publisher.3.latency_ms"] = float("inf")
        with self.assertRaisesRegex(ValueError, "finite"):
            self._write(invalid)

        manifest = self._write()
        document = json.loads(manifest.read_bytes())
        document["acceptance"]["passed"] = False
        manifest.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "acceptance"):
            bundle.load_result_bundle(self.root)

        document["metrics"]["publisher.3.latency_ms"] = float("nan")
        manifest.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "non-finite"):
            bundle.load_result_bundle(self.root)

    def test_artifacts_are_synced_before_atomic_manifest_publication(self):
        """Sync both artifact file bytes and parent metadata before publishing the receipt."""
        events = []
        sync = os.fsync
        publish = bundle.write_private_receipt

        def record_sync(fd):
            events.append("sync")
            sync(fd)

        def record_publish(*args):
            events.append("publish")
            publish(*args)

        with mock.patch.object(bundle.os, "fsync", side_effect=record_sync):
            with mock.patch.object(bundle, "write_private_receipt", side_effect=record_publish):
                self._write()
        self.assertGreaterEqual(events.index("publish"), 4)
        self.assertEqual(events[-1], "sync")

    def test_writer_refuses_nonprivate_and_already_published_invocations(self):
        """Only an owner-private directory can publish its first result."""
        self.root.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "owner-private"):
            self._write()
        self.root.chmod(0o700)
        manifest = self._write()
        first_bytes = manifest.read_bytes()
        with self.assertRaises(FileExistsError):
            self._write()
        self.assertEqual(manifest.read_bytes(), first_bytes)
        self.root.chmod(0o755)
        self.assertTrue(bundle.load_result_bundle(self.root)["acceptance"]["passed"])

    def test_concurrent_final_name_collision_cannot_replace_receipt(self):
        """A collision between preflight and publication leaves the other bytes intact."""
        link = os.link

        def collide(source, target, **options):
            (self.root / "result.json").write_bytes(b"other receipt")
            return link(source, target, **options)

        with mock.patch.object(bundle.os, "link", side_effect=collide):
            with self.assertRaises(FileExistsError):
                self._write()
        self.assertEqual((self.root / "result.json").read_bytes(), b"other receipt")

    def test_writer_staging_and_cleanup_follow_original_directory_after_rename(self):
        """The pending receipt and final link cannot touch a replacement directory."""
        publish = bundle.write_private_receipt
        moved = self.workspace / "original-writer"

        def rename_then_publish(pending, contents, label):
            self.root.rename(moved)
            self.root.mkdir(mode=0o700)
            self.assertTrue(pending.parent.parent.samefile(moved))
            publish(pending, contents, label)

        with mock.patch.object(bundle, "write_private_receipt", side_effect=rename_then_publish):
            self._write()
        self.assertTrue(bundle.load_result_bundle(moved)["acceptance"]["passed"])
        self.assertEqual(list(moved.glob(".result-*")), [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_reader_refuses_manifest_symlink(self):
        """Opening the result by an fd-relative no-follow check protects the reader."""
        manifest = self._write()
        unrelated = self.workspace / "unrelated.json"
        manifest.rename(unrelated)
        manifest.symlink_to(unrelated)
        with self.assertRaisesRegex(ValueError, "manifest"):
            bundle.load_result_bundle(self.root)

    def test_reader_keeps_manifest_and_artifacts_on_one_directory_identity(self):
        """A renamed root cannot switch subsequent artifact reads to its replacement."""
        self._write()
        read = bundle.read_json_object
        moved = self.workspace / "original"

        def replace_root(*args):
            receipt = read(*args)
            self.root.rename(moved)
            self.root.mkdir(mode=0o700)
            (self.root / "raw").mkdir()
            (self.root / "raw/publisher.stdout").write_bytes(b"replacement")
            (self.root / "raw/publisher.stderr").write_bytes(b"")
            return receipt

        with mock.patch.object(bundle, "read_json_object", side_effect=replace_root):
            result = bundle.load_result_bundle(self.root)
        self.assertTrue(result["acceptance"]["passed"])
        self.assertEqual(result["artifacts"]["publisher.stdout"]["size"], 15)

    def test_source_pin_must_match_the_exact_platform_leaf(self):
        """Reject an index or another source digest until a verified index binding exists."""
        result = _result()
        result["observed_images"][0]["source_ref"] = "docker.io/example/vision@" + LOCK
        with self.assertRaisesRegex(ValueError, "image identity"):
            self._write(result)
