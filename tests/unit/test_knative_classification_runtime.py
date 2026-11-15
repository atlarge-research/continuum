"""Admit the first finite Knative image slice before any runtime effect."""

from dataclasses import replace
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import shlex
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

# These tests exercise private lifecycle boundaries without executing guest commands.
# pylint: disable=protected-access

from modules.benchmarks.knative_image_classification import runtime
from modules.benchmarks.result_bundle import load_result_bundle
from modules.benchmarks.knative_image_classification.publishers import Publisher
from tests.unit.test_knative_classification_contract import prepared_case
from tests.unit.test_knative_classification_observations import (
    scaling_snapshot, snapshot, verify_scaling,
)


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

    def test_scaling_admits_only_selected_min_one_max_five_and_two_workers(self):
        """Admit the selected research range without accepting arbitrary scaling shapes."""
        for workers, minimum, maximum, accepted in (
                (1, 1, 5, True), (2, 1, 5, True), (3, 1, 5, False),
                (1, 2, 5, False), (1, 1, 6, False)):
            prepared = prepared_case(workers=workers)
            benchmark = replace(prepared.experiment.benchmark, config={
                **prepared.experiment.benchmark.config,
                "min_scale": minimum, "max_scale": maximum})
            selected = replace(prepared, experiment=replace(prepared.experiment,
                                                          benchmark=benchmark))
            with self.subTest(workers=workers, minimum=minimum, maximum=maximum):
                if accepted:
                    self.assertIsNone(runtime.preflight(selected))
                else:
                    with self.assertRaises(ValueError):
                        runtime.preflight(selected)

    def make_run(self, directory):
        """Bind a transport-free run for cleanup and partial-output regression tests."""
        prepared = prepared_case()
        guest = SimpleNamespace(vm_id=3, name="endpoint1")
        return runtime._Run(  # pylint: disable=protected-access
            directory, prepared.experiment, prepared.plan, None, None,
            SimpleNamespace(endpoint_ids=(3,)), {3: guest}, {})

    def scaling_run(self, directory):
        """Bind two actual worker identities without invoking external transports."""
        run = self.make_run(directory)
        selected = replace(run.experiment.benchmark,
            config={**run.options, "max_scale": 5})
        run.experiment = replace(run.experiment, benchmark=selected)
        run.planned = SimpleNamespace(endpoint_ids=(3,), worker_ids=(1, 2))
        run.guests.update({1: SimpleNamespace(vm_id=1, name="worker", ip="192.0.2.1"),
                           2: SimpleNamespace(vm_id=2, name="other-worker", ip="192.0.2.2")})
        return run

    def test_each_ready_replica_binds_actual_cri_on_its_assigned_worker(self):
        """Real container/image/pause validators reject a foreign peer's native identity."""
        # The capture callback runs synchronously inside each subtest, never after its loop.
        # pylint: disable=cell-var-from-loop
        for wrong in (False, True, "missing-sandbox", "changed-pid"):
            with self.subTest(wrong=wrong), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary) / ("a" * 32)
                (directory / "benchmark").mkdir(parents=True)
                run = self.scaling_run(directory)
                proof = verify_scaling(scaling_snapshot())
                bindings = {row["container_id"]: (pod, row)
                    for pod in proof["pods"] if pod["ready"] for row in pod["containers"]}
                for index, (role, reference) in enumerate((
                        ("function", "127.0.0.1:55023/function@sha256:" + "b" * 64),
                        ("queue-proxy", "queue-ref"), ("pause", "pause-ref"))):
                    image = SimpleNamespace(immutable_ref=reference, local_name=role,
                        identity=SimpleNamespace(config_digest="sha256:" + str(index + 1) * 64,
                                                  manifest_digest="sha256:" + "e" * 64))
                    run.images[role] = (SimpleNamespace(source_ref=reference), image)
                run.deployment = SimpleNamespace(known_hosts=Path("/tmp/unused-known-hosts"),
                                                 ssh_key=Path("/tmp/unused-test-key"))
                targets = []
                inspections = {}

                def capture(argv, _payload, _timeout):
                    args = shlex.split(argv[-1])
                    node = "other-worker" if "192.0.2.2" in argv[-2] else "worker"
                    targets.append(node)
                    operation = args[3]
                    if operation == "inspect":
                        pod, observed = bindings[args[-1]]
                        self.assertEqual(node, pod["node"])
                        role = observed["role"]
                        cid = observed["container_id"]
                        inspections[cid] = inspections.get(cid, 0) + 1
                        pid = 100 + int(cid[-4:], 16)
                        if wrong == "changed-pid" and inspections[cid] == 2:
                            pid += 1
                        payload = {"status": {"id": observed["container_id"],
                            "state": "CONTAINER_RUNNING",
                            "imageRef": observed["container"]["image"],
                            "imageId": run.images[role][1].identity.config_digest,
                            "labels": {"io.kubernetes.pod.uid": "foreign" if wrong is True
                                and node == "other-worker" else pod["pod_uid"],
                                "io.kubernetes.pod.name": pod["pod"],
                                "io.kubernetes.pod.namespace": run.namespace,
                                "io.kubernetes.container.name": observed["container"]["name"]}},
                            "info": {"pid": pid, "runtimeType": "io.containerd.runc.v2",
                                "runtimeSpec": {
                                "linux": {"resources": {"cpu": {"quota": 100000, "period": 100000},
                                    "memory": {"limit": 2**30 if role == "function"
                                               else 256*2**20}}}}}}
                    elif operation == "inspecti":
                        image = next(image for _, image in run.images.values()
                                     if image.immutable_ref == args[-1])
                        payload = {"status": {"id": image.identity.config_digest,
                                               "repoDigests": [image.immutable_ref]}}
                    elif operation == "pods":
                        uid = args[args.index("--label") + 1].split("=", 1)[1]
                        payload = {"items": [{"id": "f" * 64, "metadata": {
                            "uid": uid, "namespace": run.namespace}}]}
                        if wrong == "missing-sandbox":
                            payload = {"items": []}
                    else:
                        self.assertEqual(operation, "inspectp")
                        payload = {"status": {"id": "f" * 64}, "info": {"image": "pause-ref"}}
                    return 0, json.dumps(payload).encode(), b""

                with patch.object(runtime, "capture", side_effect=capture), \
                     patch.object(runtime._Run, "sample_kernel", return_value={
                         "query": "explicit-fake-kernel-query", "proof": {"status": "matches"}}):
                    if wrong == "missing-sandbox":
                        with self.assertRaises(runtime._PodReadRace) as caught:
                            run.bind_ready_pods(proof)
                        self.assertEqual(caught.exception.identity,
                                         runtime._pod_identity(proof["pods"][0]))
                        self.assertIn("disappeared", str(caught.exception))
                    elif wrong == "changed-pid":
                        with self.assertRaisesRegex(ValueError, "process changed"):
                            run.bind_ready_pods(proof)
                    elif wrong:
                        with self.assertRaisesRegex(ValueError, "native container identity"):
                            run.bind_ready_pods(proof)
                    else:
                        run.bind_ready_pods(proof)
                        self.assertEqual(targets, ["worker"] * 9 + ["other-worker"] * 9)
                        self.assertEqual(len(run.native_pods), 2)
                        self.assertEqual({vm_id for _role, vm_id in run.placements}, {1, 2})
                        self.assertTrue(all(len(rows[0]["queries"]) == 9
                                            for rows in run.native_pods.values()))
                        run.bind_ready_pods(proof)
                        self.assertEqual(len(targets), 18)
                        run.bind_ready_pods(proof, force=True)
                        self.assertEqual(len(targets), 36)
                        self.assertTrue(all(len(rows) == 2 for rows in run.native_pods.values()))

    def test_kernel_query_keeps_native_request_and_rejects_restricted_policy_or_oom(self):
        """The shared transport uses the fixed collector, then independently verifies raw bytes."""
        from tests.unit.test_kernel_resources import KernelResourcesTests  # pylint: disable=import-outside-toplevel
        fixture = KernelResourcesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = fixture.collect()
        run = self.make_run(Path("/tmp") / ("a" * 32))
        for fault in (None, "ancestor", "oom"):
            with self.subTest(fault=fault):
                raw = deepcopy(original)
                if fault == "ancestor":
                    for when in ("before", "after"):
                        raw[when]["limits"][1]["cpu_max"] = "50000 100000"
                if fault == "oom":
                    raw["usage"]["memory_events"] = "oom_kill 1\n"
                with patch.object(runtime._Run, "command",
                                  return_value=json.dumps(raw).encode()) as command:
                    if fault:
                        with self.assertRaisesRegex(ValueError, "restricted or reports OOM"):
                            run.sample_kernel(run.publishers[0].guest, fixture.request,
                                              fixture.allocation)
                    else:
                        sample = run.sample_kernel(run.publishers[0].guest, fixture.request,
                                                   fixture.allocation)
                        self.assertEqual(sample["proof"]["status"], "matches")
                        arguments = command.call_args.args[1]
                        self.assertEqual(arguments[:6],
                                         ("sudo", "-n", "/usr/bin/python3", "-I", "-B", "-c"))
                        self.assertEqual(json.loads(arguments[-1]), fixture.request)

    def test_native_read_race_has_only_one_refresh_and_never_hides_policy_failure(self):
        """Changed replica reads can be rebound once, without renewing the absolute deadline."""
        run = self.scaling_run(Path("/tmp") / ("a" * 32))
        proof = verify_scaling(scaling_snapshot())
        changed = deepcopy(proof)
        changed["pods"][0]["pod_uid"] = "replacement"
        run.command_deadline = 1234
        gone = runtime._PodReadRace(proof["pods"][0], RuntimeError("gone"))
        for failure, expected_calls in ((gone, 2),
                                         (ValueError("wrong image"), 1)):
            with self.subTest(failure=failure), \
                 patch.object(runtime._Run, "snapshot",
                              side_effect=[({}, proof), ({}, changed)]) as snap, \
                 patch.object(runtime._Run, "bind_ready_pods", side_effect=[failure, None]) as bind:
                if isinstance(failure, ValueError):
                    with self.assertRaises(ValueError):
                        run.native_snapshot()
                else:
                    self.assertEqual(run.native_snapshot(), ({}, changed))
                self.assertEqual(snap.call_count, expected_calls)
                self.assertEqual(bind.call_count, expected_calls)
                self.assertEqual(run.command_deadline, 1234)
        with patch.object(runtime._Run, "snapshot",
                          side_effect=[({}, proof), ({}, changed)]) as snap, \
             patch.object(runtime._Run, "bind_ready_pods", side_effect=
                 runtime._PodReadRace(proof["pods"][0], RuntimeError("still gone"))):
            with self.assertRaisesRegex(RuntimeError, "still gone"):
                run.native_snapshot()
            self.assertEqual(snap.call_count, 2)
        unrelated = deepcopy(proof)
        unrelated["pods"][2]["phase"] = "Running"
        with patch.object(runtime._Run, "snapshot", side_effect=[({}, proof), ({}, unrelated)]), \
             patch.object(runtime._Run, "bind_ready_pods", side_effect=gone) as bind:
            with self.assertRaises(runtime._PodReadRace):
                run.native_snapshot()
            self.assertEqual(bind.call_count, 1)

    def test_fixed_scale_rejects_replacement_while_autoscaling_preserves_ancestry(self):
        """Only changing replicas may differ; replacing the selected ancestor is always fatal."""
        # Each synchronous get callback is discarded before the next subtest.
        # pylint: disable=cell-var-from-loop
        for scaling in (False, True):
            with self.subTest(scaling=scaling), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary) / ("a" * 32)
                (directory / "benchmark").mkdir(parents=True)
                run = self.scaling_run(directory)
                value = scaling_snapshot() if scaling else snapshot()
                if not scaling:
                    selected = replace(run.experiment.benchmark,
                        config={**run.options, "max_scale": 1})
                    run.experiment = replace(run.experiment, benchmark=selected)
                    run.planned = SimpleNamespace(worker_ids=(1,))
                run.service_uid = value["service"]["metadata"]["uid"]
                value["service"]["metadata"]["labels"] = runtime.contract.labels(run.token)
                run.images = {role: (None, SimpleNamespace(immutable_ref=reference))
                    for role, reference in (("function", "127.0.0.1:55023/function@sha256:"
                        + "b" * 64), ("queue-proxy", "queue-ref"))}

                def get(resource, *_args):
                    key = resource.partition(".")[0]
                    return value["service"] if key == "services" else value[key]

                with patch.object(runtime._Run, "get", side_effect=get):
                    _, run.initial_proof = run.snapshot()
                    value["pods"]["items"][0]["status"]["containerStatuses"][0][
                        "containerID"] = "containerd://" + "c" * 64
                    if scaling:
                        run.snapshot()
                    else:
                        with self.assertRaisesRegex(ValueError, "fixed replica changed"):
                            run.snapshot()
                        continue
                    value["replicasets"]["items"][0]["metadata"]["uid"] = "replacement-rs"
                    for pod in value["pods"]["items"]:
                        pod["metadata"]["ownerReferences"][0]["uid"] = "replacement-rs"
                    with self.assertRaisesRegex(ValueError, "ancestry"):
                        run.snapshot()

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
