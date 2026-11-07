"""Offline checks for the pinned first-slice image-classification procedure."""

import json
from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from modules.benchmarks import result_bundle
from modules.benchmarks import execution as shared_execution
from modules.benchmarks.image_classification import runtime
from input.configuration.resolved_lock import prepare_lock
from tests.unit import test_owned_plan as plan_fixture


LEAF = "sha256:" + "a" * 64
CONFIG = "sha256:" + "b" * 64
TOKEN = "a" * 32
UID = "a0000000-0000-0000-0000-000000000001"
REF = "127.0.0.1:15300/subscriber@" + LEAF


def _worker_logs():
    return [
        "2026-11-07T00:00:00.000001Z [ForkPoolWorker-1] Read image and apply ML",
        "2026-11-07T00:00:00.000002Z [ForkPoolWorker-1] Latency (ns): 1000",
        "2026-11-07T00:00:00.000003Z [ForkPoolWorker-1] Processing (ns): 2000",
        "2026-11-07T00:00:00.000004Z [ForkPoolWorker-1] Read image and apply ML",
        "2026-11-07T00:00:00.000005Z [ForkPoolWorker-1] Latency (ns): 1100",
        "2026-11-07T00:00:00.000006Z [ForkPoolWorker-1] Processing (ns): 2100",
        "2026-11-07T00:00:00.000007Z [ForkPoolWorker-1] Get item",
        "2026-11-07T00:00:00.000008Z [ForkPoolWorker-1] Get item",
        "2026-11-07T00:00:00.000009Z Finished, processed images: 2",
    ]


def _publisher_logs():
    return [
        "2026-11-07T00:00:00.000001Z Sending data (bytes): 100",
        "2026-11-07T00:00:00.000002Z Preparation and preprocessing (ns): 1000",
        "2026-11-07T00:00:00.000003Z Latency (ns): 1500Published data",
        "2026-11-07T00:00:00.000004Z Sending data (bytes): 120",
        "2026-11-07T00:00:00.000005Z Preparation and preprocessing (ns): 1100",
        "2026-11-07T00:00:00.000006Z Latency (ns): 1800",
        "2026-11-07T00:00:00.000007Z Finished, sent 2 images",
        "2026-11-07T00:00:00.000008Z All 2 images have been received back",
    ]


class WorkloadEvidenceTests(unittest.TestCase):
    """Exercise the exact metrics and ownership checks used during execution."""

    def test_shared_extraction_preserves_capture_patch_seam_and_result_type(self):
        """Classification callers keep the same callable and public typed evidence."""
        # pylint: disable=protected-access
        self.assertIs(runtime._capture, shared_execution.capture)
        self.assertIs(runtime.BenchmarkExecution, shared_execution.BenchmarkExecution)
        self.assertIs(runtime.BenchmarkFailure, shared_execution.BenchmarkFailure)

    def test_pure_preflight_checks_owned_roles_before_deployment(self):
        """A controller assignment cannot become a subscriber execution target."""
        fixture = plan_fixture.OwnedPlanTests()
        fixture.setUp()
        prepared = prepare_lock(fixture._pinned_experiment())
        self.assertIsNone(runtime.preflight(prepared))
        phase = prepared.plan.phases[-1]
        changed = replace(phase, images=tuple(
            replace(image, target_vm_ids=(1,)) if image.role == "subscriber" else image
            for image in phase.images
        ))
        plan = replace(prepared.plan, phases=(*prepared.plan.phases[:-1], changed))
        with self.assertRaisesRegex(ValueError, "exact Kubernetes worker"):
            runtime.preflight(replace(prepared, plan=plan))

    def test_actual_records_required_even_with_expected_summary(self):
        """Constant summaries cannot substitute for per-image sends, replies and processing."""
        # pylint: disable=protected-access
        worker = _worker_logs()
        publisher = _publisher_logs()
        counts, metrics = runtime._metrics(worker, {3: publisher}, 2)
        self.assertEqual(counts, {
            "subscriber.processed": 2, "publisher.3.sent": 2, "publisher.3.received": 2,
            "subscriber.one_way_valid": 2, "subscriber.one_way_clock_skew_excluded": 0,
            "publisher.3.preparation_samples": 2,
        })
        self.assertIn("publisher.3.latency_avg", metrics)
        self.assertIn("subscriber.proc_avg", metrics)
        with self.assertRaisesRegex(ValueError, "per-image"):
            runtime._metrics(worker, {3: publisher[:2] + publisher[3:]}, 2)
        with self.assertRaisesRegex(ValueError, "per-image"):
            runtime._metrics(worker[:2] + worker[3:], {3: publisher}, 2)

    def test_required_measurements_and_explicit_clock_skew_exclusion(self):
        # pylint: disable=protected-access
        worker, publisher = _worker_logs(), _publisher_logs()
        with self.assertRaisesRegex(ValueError, "preparation"):
            runtime._metrics(worker, {3: publisher[:1] + publisher[2:]}, 2)
        with self.assertRaisesRegex(ValueError, "one-way"):
            runtime._metrics(worker[:1] + worker[2:], {3: publisher}, 2)
        worker[1] = worker[1].replace("1000", "invalid")
        with self.assertRaisesRegex(ValueError, "one-way"):
            runtime._metrics(worker, {3: publisher}, 2)
        worker = _worker_logs()
        worker[1] = worker[1].replace("1000", "-1000")
        with mock.patch.object(runtime, "gather_worker_metrics",
                               return_value=[{"proc_avg": 1, "comm_delay_avg": 1}]):
            counts, _ = runtime._metrics(worker, {3: publisher}, 2)
        self.assertEqual(counts["subscriber.one_way_clock_skew_excluded"], 1)
        self.assertEqual(counts["subscriber.one_way_valid"], 1)

    def test_cri_stream_parser_preserves_payload_and_requires_complete_records(self):
        """Keep stdout/stderr separate while joining CRI partial fragments."""
        # pylint: disable=protected-access
        prefix = b"2026-11-07T00:00:00.000001Z "
        raw = (prefix + b"stdout P hel\n" + prefix + b"stderr F warning\n"
               + prefix + b"stdout F lo\n")
        streams, lines = runtime._cri_streams(raw)
        self.assertEqual(streams, {"stdout": b"hello\n", "stderr": b"warning\n"})
        self.assertEqual(lines, ["2026-11-07T00:00:00.000001Z hello"])
        with self.assertRaisesRegex(ValueError, "partial"):
            runtime._cri_streams(raw + prefix + b"stdout P unfinished\n")

    def test_job_uses_exact_worker_digest_and_no_retry(self):
        """The job inherits exact labels and cannot reschedule the subscriber."""
        # pylint: disable=protected-access
        job = runtime._job("classification-test", {"run": TOKEN}, "worker2", REF, {
            "application_worker_cpu": 0.5, "application_worker_memory": 1.0, "duration": 30,
        }, 2)
        self.assertEqual(job["metadata"]["labels"], {"run": TOKEN})
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        template = job["spec"]["template"]
        self.assertEqual(template["metadata"]["labels"], {"run": TOKEN})
        self.assertEqual(template["spec"]["nodeName"], "worker2")
        self.assertEqual(template["spec"]["containers"][0]["image"], REF)
        self.assertEqual(template["spec"]["restartPolicy"], "Never")
        self.assertEqual(runtime._delete_options(UID)["preconditions"], {"uid": UID})

    def test_wrong_pod_uid_and_collision_are_not_owned(self):
        """A matching label or name cannot replace the checked Job owner UID."""
        # pylint: disable=protected-access
        pod = {
            "metadata": {
                "name": "pod-a", "uid": UID, "labels": {"run": TOKEN},
                "ownerReferences": [{"kind": "Job", "uid": "foreign", "controller": True}],
            },
            "spec": {"nodeName": "worker2", "containers": [{"name": "subscriber", "image": REF}]},
        }
        with self.assertRaisesRegex(ValueError, "owned"):
            runtime._owned_pod(pod, UID, {"run": TOKEN}, "worker2", REF)


class ResultFinalizerTests(unittest.TestCase):
    """Exercise finalization after coordinator teardown and preserve failure evidence."""

    def test_early_failure_finalizes_without_fabricating_workload_evidence(self):
        workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workspace)
        (workspace / "experiment_lock.json").write_bytes(b"lock\n")
        failure = RuntimeError("software failed")
        completion = SimpleNamespace(
            run_id=TOKEN, directory=workspace, lock_sha256="c" * 64, phase_completed=None,
            benchmark=None, cleanup="failed", primary_failure=failure,
            teardown_failure=RuntimeError("domain still present"),
        )
        path = runtime.finalize_result(completion)
        self.assertEqual(path, workspace / "result.json")
        receipt = result_bundle.load_result_bundle(workspace)
        self.assertFalse(receipt["acceptance"]["passed"])
        self.assertEqual(receipt["outcome"]["detail"], "software failed")
        self.assertEqual(receipt["deployment_teardown"]["status"], "failed")
        self.assertEqual(receipt["placements"], [])

    def test_missing_artifact_cannot_pass_after_reported_success(self):
        workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workspace)
        (workspace / "experiment_lock.json").write_bytes(b"lock\n")
        execution = runtime.BenchmarkExecution(
            "image_classification", {}, ("worker.stdout",), {}, (), (), {}, {},
            "succeeded", None, "succeeded", None,
        )
        completion = SimpleNamespace(
            run_id=TOKEN, directory=workspace, lock_sha256="c" * 64, phase_completed="benchmark",
            benchmark=execution, cleanup="verified", primary_failure=None, teardown_failure=None,
        )
        with self.assertRaisesRegex(RuntimeError, "acceptance"):
            runtime.finalize_result(completion)
        receipt = json.loads((workspace / "result.json").read_bytes())
        self.assertIn("artifact:worker.stdout", receipt["acceptance"]["missing_evidence"])

    def test_unverified_cleanup_reports_uncertain_resources_without_masking_primary(self):
        workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workspace)
        completion = SimpleNamespace(
            run_id=TOKEN, directory=workspace, lock_sha256="c" * 64, phase_completed=None,
            benchmark=None, cleanup="unverified", primary_failure=RuntimeError("launch failed"),
            teardown_failure=None, uncertain_resources=("vm-1",),
            cleanup_failures=("could not reconcile VM",),
        )
        runtime.finalize_result(completion)
        receipt = result_bundle.load_result_bundle(workspace)
        self.assertEqual(receipt["outcome"]["detail"], "launch failed")
        teardown = receipt["deployment_teardown"]
        self.assertEqual(teardown["status"], "failed")
        self.assertIn("vm-1", teardown["detail"])
        self.assertIn("could not reconcile VM", teardown["detail"])


class WorkloadLifecycleTests(unittest.TestCase):
    """Exercise ordered actions and verified, reverse-order cleanup without remote commands."""

    def test_absence_after_unconfirmed_create_is_unverified(self):
        # pylint: disable=protected-access
        guest = SimpleNamespace(vm_id=3)
        publisher = runtime._Publisher(guest, "owned-publisher", attempted=True)
        run = runtime._Run(Path("."), None, None, None, TOKEN, publishers=(publisher,),
                           job_attempted=True)
        with mock.patch.object(run, "docker", return_value=b"") as docker, (
            mock.patch.object(run, "get_job", return_value=None)
        ), mock.patch.object(run, "kube") as kube:
            failures = run.cleanup()
        self.assertEqual(len(failures), 2)
        self.assertTrue(all("unverified" in failure for failure in failures))
        self.assertIn("owned-publisher", failures[0])
        self.assertIn(run.job_name, failures[1])
        self.assertEqual(docker.call_args.args[2], "ls")
        kube.assert_not_called()

    def test_readiness_precedes_launch_and_primary_survives_cleanup_failure(self):
        # pylint: disable=protected-access
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        invocation = root / TOKEN
        invocation.mkdir()
        endpoints = (SimpleNamespace(vm_id=3), SimpleNamespace(vm_id=4))
        scope = SimpleNamespace(endpoints=endpoints, options={})
        calls = []
        with mock.patch.object(runtime, "_scope", return_value=scope), (
            mock.patch.multiple(
                runtime._Run, prepare=mock.DEFAULT, create_publishers=mock.DEFAULT,
                ready=mock.DEFAULT, execute=mock.DEFAULT, collect=mock.DEFAULT,
                cleanup_publisher=mock.DEFAULT, cleanup_job=mock.DEFAULT,
            )
        ) as operations:
            for action in ("prepare", "create_publishers", "collect", "cleanup_job"):
                operations[action].side_effect = lambda action=action: calls.append(action)

            def not_ready():
                calls.append("ready")
                raise TimeoutError("model never ready")

            def cleanup(publisher):
                calls.append(publisher.guest.vm_id)
                if publisher.guest.vm_id == 4:
                    raise RuntimeError("publisher cleanup refused")

            operations["ready"].side_effect = not_ready
            operations["cleanup_publisher"].side_effect = cleanup
            with self.assertRaisesRegex(runtime.BenchmarkFailure, "model never ready") as raised:
                runtime.run_benchmark(None, None, None, None, (), None, invocation)
            operations["execute"].assert_not_called()
        self.assertEqual(calls, ["prepare", "create_publishers", "ready", "collect", 4, 3,
                                 "cleanup_job"])
        evidence = raised.exception.evidence
        self.assertEqual(evidence.status, "readiness_timeout")
        self.assertEqual(evidence.cleanup, "failed")
        self.assertEqual(evidence.cleanup_detail, "publisher cleanup refused")
