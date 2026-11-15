"""Endpoint groups retain independent identities, outcomes and cleanup authority."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

# Tests exercise private lifecycle boundaries with separate stateful guest transports.
# pylint: disable=protected-access

from modules.benchmarks.knative_image_classification.publishers import Publisher
from modules.benchmarks.knative_image_classification import contract, runtime
from modules.benchmarks.kernel_resources import ProcessDisappeared
from tests.unit.test_knative_classification_contract import prepared_case


class EndpointDocker:  # pylint: disable=too-few-public-methods
    """A separate stateful Docker daemon for every synthetic endpoint."""

    def __init__(self, image, failed_endpoint=None):
        self.image = image
        self.failed_endpoint = failed_endpoint
        self.records = {}
        self.events = []

    def command(self, guest, arguments, *, streams=False, **_kwargs):  # pylint: disable=too-many-return-statements
        """Answer real lifecycle commands and retain cross-endpoint operation ordering."""
        vm_id = guest.vm_id
        if arguments[0] in {"mkdir", "rmdir"}:
            self.events.append((arguments[0], vm_id))
            return b""
        operation = arguments[4]
        self.events.append((operation, vm_id))
        if operation == "pull":
            return b""
        if operation == "image":
            return json.dumps([{"RepoDigests": [self.image.immutable_ref], "Os": "linux",
                "Architecture": "amd64", "Id": self.image.identity.config_digest}]).encode()
        if operation == "create":
            cid = f"{vm_id:064x}"
            self.records[vm_id] = {"Id": cid,
                "Name": "/" + arguments[arguments.index("--name") + 1],
                "Image": self.image.identity.config_digest,
                "Config": {"Image": self.image.immutable_ref,
                    "Labels": dict(value.split("=", 1) for index, value in enumerate(arguments)
                                   if index and arguments[index - 1] == "--label")},
                "HostConfig": {"NetworkMode": "host", "Memory": 2**29,
                               "NanoCpus": 500000000, "CpuQuota": 0, "CpuPeriod": 0},
                "State": {"Running": False, "Status": "created", "ExitCode": 0,
                          "OOMKilled": False}}
            return cid.encode()
        if operation == "inspect":
            record = self.records[vm_id]
            if record["State"]["Running"]:
                record["State"].update(Running=False, Status="exited",
                                       ExitCode=1 if vm_id == self.failed_endpoint else 0)
            return json.dumps([record]).encode()
        if operation == "start":
            self.records[vm_id]["State"].update(Running=True, Status="running")
            return b"started"
        if operation == "logs":
            assert streams
            return f"actual-log-{vm_id}".encode(), f"actual-stderr-{vm_id}".encode()
        if operation == "rm":
            del self.records[vm_id]
            return b"removed"
        raise AssertionError(arguments)


class KnativePublisherTests(unittest.TestCase):
    """Exercise actual publisher lifecycle methods with bounded synthetic guest replies."""

    def make_publisher(self, vm_id=3):
        """Bind one synthetic endpoint and its admitted image to the real lifecycle."""
        image = SimpleNamespace(immutable_ref="127.0.0.1:55023/publisher@sha256:" + "a" * 64,
                                identity=SimpleNamespace(manifest_digest="sha256:" + "a" * 64,
                                                         config_digest="sha256:" + "b" * 64))
        run = SimpleNamespace(token="c" * 32, host="function.continuum.test",
                              procedure=contract.PROCEDURE,
                              route="http://192.0.2.1:31080/classify",
                              options={"count": 150, "frequency_hz": 5,
                                       "application_endpoint_cpu": .5,
                                       "application_endpoint_memory": .5,
                                       "application_worker_cpu": 1,
                                       "application_worker_memory": 1},
                              images={"publisher": (None, image)}, command=Mock(),
                              save=Mock(), observe=Mock(), forwards=Mock())
        publisher = Publisher(run, SimpleNamespace(vm_id=vm_id, name=f"endpoint{vm_id}"))
        return publisher, run

    def test_kernel_sample_binds_running_docker_pid_and_keeps_short_exit_unobserved(self):
        """A terminal publisher cannot receive a fabricated kernel-resource pass."""
        running = {"Running": True, "Status": "running", "Pid": 123,
                   "ExitCode": 0, "OOMKilled": False}
        exited = {**running, "Running": False, "Status": "exited", "Pid": 0}
        for before, after, fault, expected in (
                (running, running, None, "observed"),
                (exited, None, None, "unobserved"),
                (running, exited, None, "unobserved"),
                (running, exited, ProcessDisappeared("native process disappeared"), "unobserved"),
                (running, running, RuntimeError("native read failed"), "raise"),
                (running, exited, ValueError("policy differs"), "raise"),
                (running, {**running, "Pid": 124}, None, "raise")):
            with self.subTest(before=before, after=after, fault=fault):
                publisher, run = self.make_publisher()
                publisher.container_id = "d" * 64
                run.sample_kernel = Mock(return_value={"proof": {"status": "matches"}},
                                          side_effect=fault)
                replies = [{"State": before}] + ([{"State": after}] if after else [])
                with patch.object(Publisher, "inspect", side_effect=replies):
                    if expected == "raise":
                        with self.assertRaises((RuntimeError, ValueError)):
                            publisher.sample_kernel()
                    else:
                        publisher.sample_kernel()
                        self.assertEqual(publisher.kernel_samples[0]["status"], expected)
                if before["Running"]:
                    request = run.sample_kernel.call_args.args[1]
                    self.assertEqual(request, {"pid": 123, "container_id": "d" * 64,
                                               "runtime": "docker", "pod_uid": None})
                else:
                    run.sample_kernel.assert_not_called()

    def test_collector_validation_survives_transport_and_cannot_be_hidden_by_exit(self):
        """Actual collector failures cross the normal raw command boundary with their category."""
        from tests.unit.test_kernel_resources import KernelResourcesTests  # pylint: disable=import-outside-toplevel
        for fault in ("validation", "disappearance", "transport"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                fixture = KernelResourcesTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                directory = Path(temporary) / ("a" * 32)
                (directory / "benchmark").mkdir(parents=True)
                prepared = prepared_case()
                guest = SimpleNamespace(vm_id=3, name="endpoint3", ip="192.0.2.3")
                deployment = SimpleNamespace(known_hosts=Path("/tmp/test-known-hosts"),
                                               ssh_key=Path("/tmp/test-key"))
                run = runtime._Run(directory, prepared.experiment, prepared.plan, deployment,
                    None, SimpleNamespace(endpoint_ids=(3,)), {3: guest}, {})
                publisher = run.publishers[0]
                publisher.container_id = "d" * 64
                request = {"pid": 123, "container_id": publisher.container_id,
                           "runtime": "docker", "pod_uid": None}
                if fault == "disappearance":
                    (fixture.proc / "123/stat").unlink()
                # Validation case uses the real collector's wrong native cgroup identity error.
                raw = runtime.kernel_resources.invoke(request, proc_root=fixture.proc,
                                                       cgroup_root=fixture.cgroups)
                running = {"Running": True, "Status": "running", "Pid": 123,
                           "ExitCode": 0, "OOMKilled": False}
                exited = {**running, "Running": False, "Status": "exited", "Pid": 0}
                response = ((1, b"", b"collector transport failed") if fault == "transport" else
                            (0, json.dumps(raw).encode(), b""))
                with patch.object(Publisher, "inspect", side_effect=[{"State": running},
                        {"State": exited}]) as inspect, \
                     patch.object(runtime, "capture", return_value=response):
                    if fault == "disappearance":
                        publisher.sample_kernel()
                        self.assertEqual(publisher.kernel_samples[0]["status"], "unobserved")
                        self.assertEqual(inspect.call_count, 2)
                    else:
                        with self.assertRaises(ValueError):
                            publisher.sample_kernel()
                        self.assertEqual(inspect.call_count, 1)
                        self.assertEqual(publisher.kernel_samples, [])
                self.assertEqual((directory / "benchmark/query-0.stdout").read_bytes(), response[1])
                self.assertEqual((directory / "benchmark/query-0.stderr").read_bytes(), response[2])

    def test_failed_inspection_keeps_actual_partial_streams(self):
        """A damaged container observation cannot erase its independently available logs."""
        publisher, run = self.make_publisher()
        publisher.container_id = "d" * 64
        run.command.side_effect = [ValueError("foreign"), (b"partial\n", b"failure\n")]
        errors = publisher.collect()
        self.assertEqual(len(errors), 1)
        run.save.assert_any_call("publisher-3.stdout", b"partial\n")
        run.save.assert_any_call("publisher-3.stderr", b"failure\n")

    def test_lost_create_reply_is_uncertain_without_name_adoption(self):
        """A create attempt with no actual CID grants no removal authority."""
        publisher, run = self.make_publisher()
        publisher.create_attempted = True
        errors = publisher.cleanup()
        self.assertEqual(len(errors), 1)
        self.assertIn("uncertain", errors[0])
        run.command.assert_not_called()

    def test_changed_container_identity_refuses_removal_but_cleans_private_directory(self):
        """Only the independently created empty client directory may still be removed."""
        publisher, run = self.make_publisher()
        publisher.container_id = "d" * 64
        publisher.image_id = "sha256:" + "b" * 64
        publisher.directory_created = True
        run.command.side_effect = [json.dumps([{"Id": "e" * 64,
            "Name": "/different", "Config": {"Image": "foreign", "Labels": {}},
            "Image": "foreign"}]).encode(), b""]
        errors = publisher.cleanup()
        self.assertEqual(len(errors), 1)
        self.assertEqual(run.command.call_args.args[1],
                         ("rmdir", "--", publisher.docker_directory))
        self.assertFalse(any("rm" in call.args[1] for call in run.command.call_args_list))

    def test_route_probes_are_retained_per_endpoint(self):
        """Every endpoint needs its own successful actual ingress observation."""
        publisher, run = self.make_publisher(7)
        raw = b"HTTP/1.1 200 OK\r\n\r\n{\"ready\":true}"
        run.command.return_value = raw
        publisher.probe_route()
        run.save.assert_called_once_with("publisher-7.route.http", raw)
        self.assertEqual(run.command.call_args.args[0], publisher.guest)
        self.assertIn("--noproxy", run.command.call_args.args[1])

    def make_group(self, directory):
        """Use actual resolved endpoint assignments and real publisher lifecycle objects."""
        prepared = prepared_case(endpoints=2)
        planned = contract.planned_scope(prepared.experiment, prepared.plan)
        prototype, _ = self.make_publisher()
        image = prototype.run.images["publisher"][1]
        guests = {vm.vm_id: SimpleNamespace(vm_id=vm.vm_id, name=f"guest{vm.vm_id}",
                                           ip=f"192.0.2.{vm.vm_id}")
                  for vm in prepared.experiment.infrastructure.resources}
        images = {"publisher": (SimpleNamespace(source_ref=image.immutable_ref), image)}
        return runtime._Run(directory, prepared.experiment, prepared.plan, None,
                            Mock(spec=runtime.RegistryForwards), planned, guests, images)

    def test_all_endpoints_are_prepared_before_any_start_and_all_are_collected(self):
        """Actual per-guest Docker states exercise preparation, monitoring and group cleanup."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            (directory / "benchmark").mkdir(parents=True)
            run = self.make_group(directory)
            docker = EndpointDocker(run.images["publisher"][1])
            with patch.object(runtime._Run, "command", side_effect=docker.command), \
                 patch.object(runtime._Run, "native_snapshot", return_value=({}, None)):
                run.publisher()
                self.assertIsNone(run.command_deadline)
                self.assertGreater(run.publisher_elapsed_ns, 0)
                self.assertEqual(run.collect(), [])
                self.assertEqual(run.cleanup(), [])
            creates = [index for index, (kind, _) in enumerate(docker.events) if kind == "create"]
            starts = [index for index, (kind, _) in enumerate(docker.events) if kind == "start"]
            self.assertEqual(len(creates), 2)
            self.assertEqual(len(starts), 2)
            self.assertLess(max(creates), min(starts))
            self.assertFalse(docker.records)
            for publisher in run.publishers:
                self.assertEqual((directory / run.artifacts[publisher.artifact("stdout")])
                                 .read_bytes(), f"actual-log-{publisher.guest.vm_id}".encode())

    def test_one_failed_endpoint_preserves_both_logs_and_independent_owned_cleanup(self):
        """Failure on the second publisher must not strand or erase the first."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            (directory / "benchmark").mkdir(parents=True)
            run = self.make_group(directory)
            docker = EndpointDocker(run.images["publisher"][1],
                                    failed_endpoint=run.publishers[1].guest.vm_id)
            with patch.object(runtime._Run, "command", side_effect=docker.command), \
                 patch.object(runtime._Run, "native_snapshot", return_value=({}, None)):
                with self.assertRaisesRegex(RuntimeError, "publisher failed"):
                    run.publisher()
                self.assertIsNone(run.command_deadline)
                self.assertIsNone(run.publisher_elapsed_ns)
                self.assertEqual(run.collect(), [])
                self.assertEqual(run.cleanup(), [])
            self.assertFalse(docker.records)
            index = json.loads((directory / run.artifacts["publishers.json"]).read_bytes())
            self.assertEqual([row["vm_id"] for row in index["participants"]],
                             list(run.planned.endpoint_ids))
            for publisher in run.publishers:
                self.assertIn(publisher.artifact("stderr"), run.artifacts)
                self.assertIn(publisher.artifact("stdout"), run.expected_artifacts)

    def test_slow_first_start_cannot_reset_the_deadline_for_the_second_endpoint(self):
        """The same absolute allowance includes all sequential start RPCs."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            (directory / "benchmark").mkdir(parents=True)
            run = self.make_group(directory)
            docker = EndpointDocker(run.images["publisher"][1])
            clock = [0]
            start = Publisher.start

            def slow_start(publisher):
                start(publisher)
                clock[0] += run.options["timeout_seconds"] + 1

            with patch.object(runtime._Run, "command", side_effect=docker.command), \
                 patch.object(runtime.time, "monotonic", side_effect=lambda: clock[0]), \
                 patch.object(Publisher, "start", slow_start):
                with self.assertRaisesRegex(TimeoutError, "group deadline"):
                    run.publisher()
                self.assertIsNone(run.command_deadline)
                self.assertEqual(run.cleanup(), [])
            self.assertEqual(sum(kind == "start" for kind, _ in docker.events), 1)
            self.assertFalse(docker.records)

    def test_changed_peer_identity_cannot_stop_cleanup_of_other_endpoints(self):
        """A foreign replacement is preserved while the independently owned peer is removed."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            (directory / "benchmark").mkdir(parents=True)
            run = self.make_group(directory)
            docker = EndpointDocker(run.images["publisher"][1])
            with patch.object(runtime._Run, "command", side_effect=docker.command), \
                 patch.object(runtime._Run, "native_snapshot", return_value=({}, None)):
                run.publisher()
                other = run.publishers[1].guest.vm_id
                docker.records[other]["Id"] = "e" * 64
                errors = run.cleanup()
            self.assertEqual(len(errors), 1)
            self.assertIn("changed", errors[0])
            self.assertEqual(set(docker.records), {other})


if __name__ == "__main__":
    unittest.main()
