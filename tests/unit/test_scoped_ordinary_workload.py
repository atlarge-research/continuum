"""Offline lifecycle checks for one exact finite endpoint container."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from infrastructure.pinned_image_registry import StagedImage
from modules.benchmarks.ordinary_workload import runtime
from modules.benchmarks.result_bundle import load_result_bundle
from modules.infrastructure.qemu.deployment_state import GuestBinding
from resource_manager.owned_plan import build_plan
from input.configuration.resolved_lock import prepare_lock
from tests.unit import test_ordinary_workload as ordinary_fixture


TOKEN = "a" * 32
CID = "c" * 64


class OrdinaryRuntimeTests(unittest.TestCase):
    """Simulate Docker responses through the authenticated SSH capture boundary."""

    def setUp(self):
        fixture = ordinary_fixture.OrdinaryWorkloadTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.experiment = fixture.resolve()
        self.plan = build_plan(self.experiment)
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.directory = self.root / TOKEN
        self.directory.mkdir(mode=0o700)
        (self.directory / "experiment_lock.json").write_bytes(b"lock")
        self.guests = tuple(GuestBinding(
            vm.vm_id, "local", "operator", f"endpoint_{vm.vm_id}",
            f"00000000-0000-0000-0000-{vm.vm_id:012d}", f"192.0.2.{vm.vm_id}",
            Path(f"/tmp/guest-{vm.vm_id}"), Path(f"/tmp/cloud-{vm.vm_id}"),
        ) for vm in self.experiment.infrastructure.resources)
        self.deployment = SimpleNamespace(
            bindings=self.guests, ssh_key=Path("/tmp/admitted-key"),
            known_hosts=Path("/tmp/admitted-known-hosts"),
        )
        self.declaration, = self.plan.phases[-1].images
        self.ref = f"127.0.0.1:15300/ordinary-workload@{self.declaration.source_digest}"
        identity = SimpleNamespace(
            manifest_digest=self.declaration.source_digest,
            config_digest=self.declaration.expected_config_digest, platform="linux/amd64",
        )
        self.staged = (StagedImage("ordinary-workload", self.ref, identity,
                                  ((self.declaration.owner, "workload"),)),)
        self.forwards = SimpleNamespace(
            guests=(self.guests[2],), registry=SimpleNamespace(
                guest_authority="127.0.0.1:15300", destination=lambda image: image.local_name),
            assert_live=mock.Mock(),
        )
        self.calls = []
        self.created = self.started = self.removed = False
        self.exit_code = 0
        self.volumes = None
        self.ambiguous_create = False
        self.cleanup_error = False
        self.finished_at = "2026-11-07T00:00:00.123456789Z"
        self.container_override = {}
        self.never_finishes = False
        self.capture = mock.patch.object(runtime, "_capture", side_effect=self.fake_capture)
        self.capture.start()
        self.addCleanup(self.capture.stop)

    def container(self):
        """Return a realistic container inspect response for the fixture's current state."""
        result = {
            "Id": CID, "Name": f"/ordinary-{TOKEN}-3",
            "Image": self.declaration.expected_config_digest,
            "Config": {
                "Image": self.ref,
                "Labels": {"continuum.io/run": TOKEN, "continuum.io/benchmark": "ordinary_workload",
                           "continuum.io/vm-id": "3"},
                "Entrypoint": list(self.experiment.benchmark.config["argv"][:1]),
                "Cmd": list(self.experiment.benchmark.config["argv"][1:]), "Tty": False,
            },
            "HostConfig": {
                "NetworkMode": "none", "RestartPolicy": {"Name": "no"},
                "Privileged": False, "Binds": None,
            },
            "Mounts": [],
            "State": {
                "Status": ("running" if self.never_finishes else "exited")
                          if self.started else "created", "Running": False,
                "ExitCode": self.exit_code, "OOMKilled": False, "Error": "",
                "StartedAt": "2026-11-07T00:00:00.000000001Z" if self.started else "",
                "FinishedAt": self.finished_at if self.started else "",
            },
        }
        result.update(deepcopy(self.container_override))
        return result

    def fake_capture(self, ssh, _payload, _timeout):
        """Decode the actual SSH command and simulate only exact local Docker actions."""
        remote = shlex.split(ssh[-1])
        self.assertEqual(remote[:2], ["/usr/bin/python3", "-c"])
        payload = json.loads(remote[3])
        args = payload["arguments"]
        self.calls.append(args)
        output, error = b"", b""
        if args[:2] == ["image", "inspect"]:
            output = json.dumps([{
                "Id": self.declaration.expected_config_digest, "Os": "linux",
                "Architecture": "amd64", "RepoDigests": [self.ref],
                "Config": {"Volumes": self.volumes},
            }]).encode()
        elif args[:2] == ["container", "create"]:
            suffix = [self.ref, *self.experiment.benchmark.config["argv"][1:]]
            self.assertEqual(args[-len(suffix):], suffix)
            if self.ambiguous_create:
                raise TimeoutError("ambiguous create")
            self.created = True
            output = CID.encode() + b"\n"
        elif args[:2] == ["container", "inspect"]:
            self.assertEqual(args[2], CID)
            output = json.dumps([self.container()]).encode()
        elif args[:2] == ["container", "start"]:
            self.started = True
            output = CID.encode()
        elif args[:2] == ["container", "logs"]:
            output, error = b"literal stdout\x00\n", b"stderr bytes\n"
        elif args[:2] == ["container", "ls"]:
            output = CID.encode() if self.created and not self.removed else b""
        elif args[:2] == ["container", "rm"]:
            if self.cleanup_error:
                return 1, b"", b"removal failed"
            self.removed = True
        return 0, output, error

    def run_workload(self):
        """Enter the public procedure with the fixture's admitted inputs."""
        return runtime.run_benchmark(
            self.experiment, self.plan, self.deployment, None, self.staged, self.forwards,
            self.directory,
        )

    def completion(self, evidence=None, primary=None):
        """Build the coordinator's post-teardown finalization input."""
        return SimpleNamespace(
            directory=self.directory, run_id=TOKEN, lock_sha256=hashlib.sha256(b"lock").hexdigest(),
            phase_completed="benchmark" if primary is None else "software",
            benchmark=evidence, primary_failure=primary, teardown_failure=None, cleanup="verified",
        )

    def test_complete_finite_workload_publishes_portable_raw_evidence(self):
        """An accepted record proves one exact observed image, placement and completion."""
        execution = self.run_workload()
        self.assertTrue(self.removed)
        self.assertEqual(execution.counts["workload.started"], 1)
        self.assertEqual(execution.counts["workload.completed"], 1)
        self.assertEqual(execution.counts["workload.stdout_bytes"], len(b"literal stdout\x00\n"))
        self.assertEqual(execution.images[0]["observed_image_id"],
                         self.declaration.expected_config_digest)
        self.assertEqual(execution.placements[0]["vm_id"], 3)
        create, = [args for args in self.calls if args[:2] == ["container", "create"]]
        for flag in ("--network=none", "--restart=no", "--entrypoint=/bin/echo", "--pull=never"):
            self.assertIn(flag, create)
        result = runtime.finalize_result(self.completion(execution))
        moved = self.root / "moved"
        shutil.move(self.directory, moved)
        receipt = load_result_bundle(moved)
        self.assertEqual(result.name, "result.json")
        self.assertTrue(receipt["acceptance"]["passed"])
        measurements = json.loads((moved / execution.artifacts["measurements.json"]).read_bytes())
        for name in ("readiness", "cpu", "memory"):
            self.assertEqual(measurements[name]["status"], "unavailable")
        self.assertEqual((moved / execution.artifacts["workload.stdout"]).read_bytes(),
                         b"literal stdout\x00\n")

    def test_pure_preflight_validates_same_plan_before_guest_calls(self):
        """Module admission rejects a changed owned target before guest runtime checks."""
        prepared = prepare_lock(self.experiment)
        self.assertIsNone(runtime.preflight(prepared))
        self.assertEqual(self.calls, [])
        phase = prepared.plan.phases[-1]
        entry, = phase.actions
        changed = replace(phase, actions=(replace(
            entry, action=replace(entry.action, vm_ids=(4,)),
        ),))
        plan = replace(prepared.plan, phases=(*prepared.plan.phases[:-1], changed))
        with self.assertRaisesRegex(ValueError, "assignment"):
            runtime.preflight(replace(prepared, plan=plan))
        self.assertEqual(self.calls, [])

    def test_image_volumes_reject_before_create(self):
        """Image-declared volumes must not allocate anonymous daemon storage."""
        self.volumes = {"/data": {}}
        with self.assertRaisesRegex(runtime.BenchmarkFailure, "volumes"):
            self.run_workload()
        self.assertFalse(self.created)

    def test_unconfirmed_create_absence_is_not_cleanup_success(self):
        """A remote create may complete after the controller loses SSH."""
        self.ambiguous_create = True
        with self.assertRaises(runtime.BenchmarkFailure) as raised:
            self.run_workload()
        evidence = raised.exception.evidence
        self.assertEqual(evidence.detail, "ambiguous create")
        self.assertEqual(evidence.cleanup, "failed")
        self.assertIn("unverified", evidence.cleanup_detail)
        runtime.finalize_result(self.completion(primary=raised.exception))
        self.assertFalse(load_result_bundle(self.directory)["acceptance"]["passed"])

    def test_execution_failure_preserves_raw_evidence_and_independent_cleanup_failure(self):
        """A failed removal cannot hide the primary exit status."""
        self.exit_code = 9
        self.cleanup_error = True
        with self.assertRaises(runtime.BenchmarkFailure) as raised:
            self.run_workload()
        evidence = raised.exception.evidence
        self.assertIn("exit", evidence.detail)
        self.assertEqual(evidence.cleanup, "failed")
        self.assertIn("workload.stdout", evidence.artifacts)

    def test_bad_container_identity_or_policy_prevents_start_and_foreign_cleanup(self):
        """Matching names never authorize a different ID, image, placement or policy."""
        for override in ({"Id": "d" * 64}, {"Mounts": [{"Source": "/host"}]},
                         {"HostConfig": {"NetworkMode": "host"}}):
            with self.subTest(override=override):
                self.container_override = override
                with self.assertRaises(runtime.BenchmarkFailure):
                    self.run_workload()
                self.assertFalse(self.started)
                self.assertFalse(self.removed)
                shutil.rmtree(self.directory / "benchmark")
                self.created = False

    def test_missing_completion_time_fails_required_measurements(self):
        """A successful exit cannot supply a fabricated duration."""
        self.finished_at = ""
        with self.assertRaises(runtime.BenchmarkFailure) as raised:
            self.run_workload()
        self.assertEqual(raised.exception.evidence.status, "missing_required_data")
        self.assertTrue(self.removed)

    def test_exit_zero_does_not_override_a_missing_raw_log_artifact(self):
        """Required evidence remains independent of container exit status."""
        # pylint: disable=protected-access
        original = runtime._Run.save

        def missing_stdout(run, role, contents):
            if role != "workload.stdout":
                original(run, role, contents)

        with mock.patch.object(runtime._Run, "save", new=missing_stdout):
            with self.assertRaisesRegex(runtime.BenchmarkFailure, "Missing required"):
                self.run_workload()
        self.assertTrue(self.started)
        self.assertTrue(self.removed)


    def test_hostile_arguments_round_trip_as_literal_oci_arguments(self):
        """The remote command has one shell-safe payload with literal arguments."""
        hostile = ["$(touch /tmp/x)", "quote'\" spaces; echo x"]
        self.experiment = replace(
            self.experiment, benchmark=replace(
                self.experiment.benchmark,
                config={**self.experiment.benchmark.config, "argv": ["/bin/echo", *hostile]},
            ),
        )
        self.plan = build_plan(self.experiment)
        self.run_workload()
        create, = [args for args in self.calls if args[:2] == ["container", "create"]]
        self.assertEqual(create[-2:], hostile)

    def test_scope_mismatch_fails_before_guest_command(self):
        """A forward for another admitted guest does not cover the selected target."""
        self.forwards.guests = (self.guests[3],)
        with self.assertRaises(runtime.BenchmarkFailure):
            self.run_workload()
        self.assertEqual(self.calls, [])

    def test_finite_timeout_collects_and_cleans_exact_container(self):
        """A running workload exceeding the deadline is a failure with partial evidence."""
        self.never_finishes = True
        self.experiment = replace(
            self.experiment, benchmark=replace(
                self.experiment.benchmark,
                config={**self.experiment.benchmark.config, "timeout_seconds": 1},
            ),
        )
        self.plan = build_plan(self.experiment)
        with self.assertRaisesRegex(runtime.BenchmarkFailure, "timed out") as raised:
            self.run_workload()
        self.assertTrue(self.removed)
        self.assertEqual(raised.exception.evidence.counts["workload.started"], 1)
        self.assertEqual(raised.exception.evidence.counts["workload.completed"], 0)
        self.assertIn("workload.stdout", raised.exception.evidence.artifacts)

    def test_early_failure_uses_ordinary_identity_and_required_artifacts(self):
        """The adapter never describes a pre-workload failure as classification evidence."""
        runtime.finalize_result(self.completion(primary=RuntimeError("preflight failed")))
        receipt = load_result_bundle(self.directory)
        self.assertEqual(receipt["procedure_id"], "ordinary_workload")
        self.assertFalse(receipt["acceptance"]["passed"])
        self.assertIn("artifact:workload.stdout", receipt["acceptance"]["missing_evidence"])
