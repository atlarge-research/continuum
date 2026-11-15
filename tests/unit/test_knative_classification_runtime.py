"""Admit the first finite Knative image slice before any runtime effect."""

from dataclasses import replace
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

# These tests exercise private lifecycle boundaries without executing guest commands.
# pylint: disable=protected-access

from modules.benchmarks.knative_image_classification import runtime
from modules.benchmarks.result_bundle import load_result_bundle
from modules.benchmarks.knative_image_classification.publishers import Publisher
from tests.unit.test_knative_classification_contract import prepared_case


class KnativeClassificationRuntimeTests(unittest.TestCase):
    """Reject unsupported first-slice scaling or altered action authority early."""

    def test_first_normal_slice_preflights_without_guest_or_registry_operations(self):
        """Real resolved YAML has one worker, one endpoint and fixed one-replica scaling."""
        prepared = prepared_case()
        self.assertIsNone(runtime.preflight(prepared))

    def test_endpoint_groups_are_bounded_before_any_runtime_operations(self):
        """The resolved complete assignment admits eight peers but no unbounded group."""
        for count in (2, 8):
            with self.subTest(count=count):
                self.assertIsNone(runtime.preflight(prepared_case(endpoints=count)))
        with self.assertRaisesRegex(ValueError, "1–8 endpoints"):
            runtime.preflight(prepared_case(endpoints=9))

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
        run.publishers[0].container_id = "b" * 64
        run.namespace_uid = "00000000-0000-0000-0000-000000000001"
        run.publishers[0].directory_created = True
        namespace = {"metadata": {"name": run.namespace, "uid": run.namespace_uid,
                                  "labels": runtime.contract.labels(run.token)}}
        with patch.object(Publisher, "inspect", side_effect=ValueError("foreign")), \
             patch.object(Publisher, "docker") as docker, \
             patch.object(runtime._Run, "get", return_value=namespace), \
             patch.object(runtime._Run, "kube") as kube, \
             patch.object(runtime._Run, "command") as command:
            errors = run.cleanup()
        self.assertEqual(errors, ["publisher-3: foreign"])
        docker.assert_not_called()
        self.assertEqual(kube.call_args.args[:3], ("delete", "namespace", run.namespace))
        self.assertEqual(command.call_args.args[1],
                         ("rmdir", "--", run.publishers[0].docker_directory))

    def test_uncertain_create_is_not_adopted_or_reported_clean(self):
        """A lost create reply stays explicitly uncertain until deployment teardown."""
        run = self.make_run(Path("/tmp") / ("a" * 32))
        run.publishers[0].create_attempted = True
        run.namespace_create_attempted = True
        with patch.object(Publisher, "docker") as docker, \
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
            run.publishers[0].container_id = "b" * 64
            with patch.object(Publisher, "inspect",
                              side_effect=ValueError("failed")), \
                 patch.object(runtime._Run, "command", return_value=(b"partial\n", b"error\n")):
                errors = run.collect()
            self.assertEqual(errors, ["publisher-3: failed"])
            self.assertEqual((directory / run.artifacts["publisher-3.stdout"]).read_bytes(),
                             b"partial\n")
            self.assertEqual((directory / run.artifacts["publisher-3.stderr"]).read_bytes(),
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

    def test_failed_runtime_finalizes_real_resolved_options_into_portable_bundle(self):
        """Immutable resolved configuration must remain serializable on the failure path."""
        prepared = prepared_case()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            directory.mkdir(mode=0o700)
            (directory / "experiment_lock.json").write_bytes(prepared.serialized)
            with patch.object(runtime, "_scope", side_effect=ValueError("pre-effect failure")), \
                 self.assertRaises(runtime.BenchmarkFailure) as caught:
                runtime.run_benchmark(prepared.experiment, prepared.plan, None,
                                      None, (), None, directory)
            completion = SimpleNamespace(directory=directory, run_id="run",
                lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
                phase_completed="software", benchmark=None, primary_failure=caught.exception,
                teardown_failure=None, cleanup="verified")
            runtime.finalize_result(completion)
            receipt = load_result_bundle(directory)
            self.assertFalse(receipt["acceptance"]["passed"])
            self.assertEqual(receipt["outcome"]["status"], "invalid_input")
            self.assertEqual(receipt["resolved_inputs"]["backend"], "knative")
            self.assertEqual(receipt["resolved_inputs"]["asset_manifest_sha256"],
                             runtime.protocol.MANIFEST_SHA256)
            self.assertEqual(receipt["resolved_inputs"]["count"], 150)

    def test_endpoint_probe_preserves_http_errors_and_rejects_wrong_health(self):
        """Readiness requires the real endpoint route, with raw HTTP evidence on failures."""
        responses = ((b"HTTP/1.1 200 OK\r\nServer: envoy\r\n\r\n{\"ready\":true}", True),
                     (b"HTTP/1.1 404 Not Found\r\n\r\n{\"error\":\"route\"}", False),
                     (b"HTTP/1.1 404 Not Found\r\n\r\nnot found", False),
                     (b"HTTP/1.1 200 OK\r\n\r\n{\"ready\":false}", False),
                     (b"HTTP/1.1 200 OK\r\n\r\n{\"ready\":1}", False))
        for response, accepted in responses:
            with self.subTest(response=response), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary) / ("a" * 32)
                (directory / "benchmark").mkdir(parents=True)
                run = self.make_run(directory)
                run.planned = SimpleNamespace(endpoint_ids=(3,), controller_id=1)
                run.guests[1] = SimpleNamespace(ip="192.0.2.1")
                run.host = "function.scope.continuum.test"
                with patch.object(runtime._Run, "command", return_value=response) as command:
                    if accepted:
                        run.publishers[0].probe_route()
                    else:
                        with self.assertRaises(ValueError):
                            run.publishers[0].probe_route()
                self.assertEqual((directory / run.artifacts["publisher-3.route.http"]).read_bytes(),
                                 response)
                arguments = command.call_args.args[1]
                self.assertIn("--noproxy", arguments)
                self.assertIn("Host: " + run.host, arguments)
                self.assertEqual(arguments[-1], "http://192.0.2.1:31080/healthz")
                self.assertEqual(command.call_args.kwargs["timeout"], 15)
