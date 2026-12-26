"""Shared benchmark evidence and bounded byte-capture regression checks."""

from pathlib import Path
import hashlib
import json
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from modules.benchmarks import execution
from modules.benchmarks.ordinary_workload import runtime as ordinary
from modules.benchmarks.result_bundle import load_result_bundle


class SharedExecutionTests(unittest.TestCase):
    """Check shared contracts without performing SSH or Docker actions."""

    def test_explicit_retention_and_artifact_roles_preserve_failure_acceptance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o700)
            (root / "experiment_lock.json").write_bytes(b"lock")
            (root / "predecessor.json").write_bytes(b"safe retained provenance")
            completion = SimpleNamespace(
                directory=root, run_id="run", lock_sha256=hashlib.sha256(b"lock").hexdigest(),
                phase_completed="software", benchmark=None, primary_failure=ValueError("input"),
                teardown_failure=None, cleanup="verified", delete_requested=False,
                deployment_teardown="not_requested",
                retained_artifacts=(("retained.predecessor", "predecessor.json"),),
            )
            ordinary.finalize_result(completion)
            receipt = load_result_bundle(root)
            self.assertEqual(receipt["deployment_teardown"]["status"], "not_requested")
            self.assertFalse(receipt["deployment_teardown"]["requested"])
            self.assertIn("retained.predecessor", receipt["expected_artifact_roles"])
            self.assertFalse(receipt["acceptance"]["passed"])
            completion.retained_artifacts = (("experiment.lock", "predecessor.json"),)
            with self.assertRaisesRegex(ValueError, "collision"):
                ordinary.finalize_result(completion)
            completion.retained_artifacts = (("retained.a", "predecessor.json"),) * 2
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                ordinary.finalize_result(completion)

    def test_finalizer_rejects_other_procedure_and_preserves_selected_fallback(self):
        """Common execution types do not authorize another procedure's successful evidence."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "experiment_lock.json").write_bytes(b"lock")
        (root / "foreign.stdout").write_bytes(b"classification output")
        leaf, config = "sha256:" + "a" * 64, "sha256:" + "b" * 64
        image = {
            "role": "publisher", "vm_id": 3, "source_ref": f"example.org/publisher@{leaf}",
            "staged_ref": f"127.0.0.1:15300/publisher@{leaf}",
            "manifest_digest": leaf, "config_digest": config, "observed_image_id": config,
        }
        placement = {
            "role": "publisher", "vm_id": 3, "guest_name": "guest3", "runtime_node": "guest3",
        }
        foreign = execution.BenchmarkExecution(
            "image_classification", {"foreign": "inputs"}, ("foreign.stdout",),
            {"foreign.stdout": "foreign.stdout"}, (image,), (placement,),
            {"foreign": 1}, {"foreign": 1.0}, "succeeded", None, "succeeded", None,
        )
        completion = SimpleNamespace(
            directory=root, run_id="run", lock_sha256=hashlib.sha256(b"lock").hexdigest(),
            phase_completed="benchmark", benchmark=foreign, primary_failure=None,
            teardown_failure=None, cleanup="verified",
        )
        with self.assertRaisesRegex(RuntimeError, "acceptance"):
            ordinary.finalize_result(completion)
        receipt = load_result_bundle(root)
        self.assertEqual(receipt["procedure_id"], "ordinary_workload")
        self.assertEqual(receipt["outcome"]["status"], "execution_failed")
        self.assertIn("image_classification", receipt["outcome"]["detail"])
        self.assertEqual(receipt["resolved_inputs"], {})
        self.assertIn("workload.stdout", receipt["expected_artifact_roles"])
        self.assertNotIn("foreign.stdout", receipt["expected_artifact_roles"])
        self.assertEqual(receipt["workload_cleanup"]["status"], "not_started")

    def test_capture_keeps_raw_streams_and_exit_status(self):
        """Shared capture preserves arbitrary bytes from each child stream."""
        status, output, error = execution.capture(
            [sys.executable, "-c",
             "import sys; sys.stdout.buffer.write(b'a\\x00'); "
             "sys.stderr.buffer.write(b'b'); sys.exit(7)"], None, 5,
        )
        self.assertEqual((status, output, error), (7, b"a\x00", b"b"))

    def test_scoped_transport_retains_only_the_configured_output_bound(self):
        """Retain exact available bytes up to the caller's smaller transport limit."""
        with self.assertRaises(execution.CaptureFailure) as raised:
            execution.capture((sys.executable, '-I', '-c', 'print("x"*65536)'), None, 5,
                              stream_limit=4096)
        self.assertEqual(raised.exception.stdout, b'x'*4096)
        self.assertEqual(raised.exception.stderr, b'')

    def test_capture_timeout_preserves_partial_streams_and_original_cause(self):
        """A child that writes both streams before hanging retains actual failure evidence."""
        with self.assertRaises(execution.CaptureFailure) as caught:
            execution.capture([sys.executable, "-c",
                "import os,time; os.write(1,b'partial-out'); os.write(2,b'partial-err'); "
                "time.sleep(10)"], None, 1)
        self.assertEqual(caught.exception.stdout, b"partial-out")
        self.assertEqual(caught.exception.stderr, b"partial-err")
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)

    def test_remote_docker_uses_empty_private_config_and_exact_unix_socket(self):
        """Ambient Docker contexts, credentials and socket selection cannot enter the call."""
        payload = {"arguments": ["image", "inspect", "immutable"], "timeout": 15}

        def observed(argv, **kwargs):
            self.assertEqual(argv[:2], ["/usr/bin/docker", "--host=unix:///var/run/docker.sock"])
            config = Path(argv[3])
            self.assertEqual(argv[2], "--config")
            self.assertEqual(list(config.iterdir()), [])
            self.assertEqual(config.stat().st_mode & 0o777, 0o700)
            self.assertEqual(kwargs["env"], {
                "PATH": "/usr/bin:/bin", "HOME": str(config), "DOCKER_CONFIG": str(config),
            })
            return SimpleNamespace(returncode=0)

        with mock.patch("sys.argv", ["python", json.dumps(payload)]), (
            mock.patch("subprocess.run", side_effect=observed)
        ), self.assertRaises(SystemExit) as exited:
            # pylint: disable=exec-used,protected-access
            exec(ordinary._DOCKER_HELPER, {"__name__": "__main__"})
        self.assertEqual(exited.exception.code, 0)
