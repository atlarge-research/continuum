"""Admit the first finite Knative image slice before any runtime effect."""

from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

# These tests exercise private lifecycle boundaries without executing guest commands.
# pylint: disable=protected-access

from modules.benchmarks.knative_image_classification import runtime
from tests.unit.test_knative_classification_contract import prepared_case


class KnativeClassificationRuntimeTests(unittest.TestCase):
    """Reject unsupported first-slice scaling or altered action authority early."""

    def test_first_normal_slice_preflights_without_guest_or_registry_operations(self):
        """Real resolved YAML has one worker, one endpoint and fixed one-replica scaling."""
        prepared = prepared_case()
        self.assertIsNone(runtime.preflight(prepared))

    def test_unqualified_scaling_fails_before_runtime_operations(self):
        """The first implementation does not silently accept a broader scaling experiment."""
        prepared = prepared_case()
        benchmark = replace(prepared.experiment.benchmark, config={
            **prepared.experiment.benchmark.config, "max_scale": 2})
        with self.assertRaises(ValueError):
            runtime.preflight(replace(prepared, experiment=replace(
                prepared.experiment, benchmark=benchmark)))

    def make_run(self, directory):
        """Bind a transport-free run for cleanup and partial-output regression tests."""
        prepared = prepared_case()
        guest = SimpleNamespace(vm_id=3, name="endpoint1")
        return runtime._Run(  # pylint: disable=protected-access
            directory, prepared.experiment, prepared.plan, None, None,
            SimpleNamespace(endpoint_ids=(3,)), {3: guest}, {})

    def test_publisher_identity_failure_does_not_skip_namespace_cleanup(self):
        """Refuse a changed container and still remove the independently owned namespace."""
        run = self.make_run(Path("/tmp") / ("a" * 32))
        run.publisher_id = "b" * 64
        run.namespace_uid = "00000000-0000-0000-0000-000000000001"
        run.docker_directory_created = True
        namespace = {"metadata": {"name": run.namespace, "uid": run.namespace_uid,
                                  "labels": runtime.contract.labels(run.token)}}
        with patch.object(runtime._Run, "inspect_publisher", side_effect=ValueError("foreign")), \
             patch.object(runtime._Run, "docker") as docker, \
             patch.object(runtime._Run, "get", return_value=namespace), \
             patch.object(runtime._Run, "kube") as kube, \
             patch.object(runtime._Run, "command") as command:
            errors = run.cleanup()
        self.assertEqual(errors, ["publisher: foreign"])
        docker.assert_not_called()
        self.assertEqual(kube.call_args.args[:3], ("delete", "namespace", run.namespace))
        self.assertEqual(command.call_args.args[1], ("rmdir", "--", run.docker_directory))

    def test_uncertain_create_is_not_adopted_or_reported_clean(self):
        """A lost create reply stays explicitly uncertain until deployment teardown."""
        run = self.make_run(Path("/tmp") / ("a" * 32))
        run.publisher_create_attempted = True
        run.namespace_create_attempted = True
        with patch.object(runtime._Run, "docker") as docker, \
             patch.object(runtime._Run, "kube") as kube:
            errors = run.cleanup()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("uncertain" in error for error in errors))
        docker.assert_not_called()
        kube.assert_not_called()

    def test_partial_publisher_streams_survive_inspect_failure(self):
        """Collect stdout and stderr separately even when final container inspection fails."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            (directory / "benchmark").mkdir(parents=True)
            run = self.make_run(directory)
            run.publisher_id = "b" * 64
            with patch.object(runtime._Run, "inspect_publisher",
                              side_effect=ValueError("failed")), \
                 patch.object(runtime._Run, "command", return_value=(b"partial\n", b"error\n")):
                errors = run.collect()
            self.assertEqual(errors, ["failed"])
            self.assertEqual((directory / run.artifacts["publisher.stdout"]).read_bytes(),
                             b"partial\n")
            self.assertEqual((directory / run.artifacts["publisher.stderr"]).read_bytes(),
                             b"error\n")

    def test_command_preserves_timeout_bytes_without_requiring_live_registry(self):
        """Pinned SSH remains usable for evidence and cleanup after registry failure."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            (directory / "benchmark").mkdir(parents=True)
            run = self.make_run(directory)
            run.deployment = SimpleNamespace(known_hosts=Path("/tmp/public-known-hosts"),
                                             ssh_key=Path("/tmp/private-test-key"))
            run.forwards = Mock(spec=runtime.RegistryForwards)
            run.forwards.assert_live.side_effect = RuntimeError("registry lost")
            failure = runtime.CaptureFailure(TimeoutError("deadline"), b"partial", b"error")
            with patch.object(runtime, "capture", side_effect=failure), \
                 self.assertRaises(runtime.CaptureFailure):
                run.command(SimpleNamespace(vm_id=3, name="endpoint1", ip="192.0.2.3"),
                            ("/usr/bin/docker", "logs", "b" * 64))
            run.forwards.assert_live.assert_not_called()
            self.assertEqual((directory / "benchmark/query-0.stdout").read_bytes(), b"partial")
            self.assertEqual((directory / "benchmark/query-0.stderr").read_bytes(), b"error")
