"""Offline checks for the pinned first-slice image-classification procedure."""

import json
from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from modules.benchmarks import result_bundle
from modules.benchmarks import execution as shared_execution
from modules.benchmarks.image_classification import runtime
from input.configuration.resolved_lock import _intent, prepare_lock
from input.configuration.resolve_experiment import resolve_experiment
from tests.unit.scoped_software_fixtures import software_case
from tests.unit.workload_fixtures import pinned_classification
from tests.unit.test_classification_resources import options as resource_options, cri_record
from tests.unit.test_benchmark_result_bundle import _result as bundle_result


LEAF = "sha256:" + "a" * 64
CONFIG = "sha256:" + "b" * 64
TOKEN = "a" * 32
UID = "a0000000-0000-0000-0000-000000000001"
REF = "127.0.0.1:15300/subscriber@" + LEAF


# pylint: disable-next=protected-access
def completion_deadline_run(root, run_type=runtime._Run):
    """Exercise actual single-worker preparation with inert native probes and create replies."""
    worker = SimpleNamespace(vm_id=2, name='worker', ip='192.0.2.2')
    controller = SimpleNamespace(vm_id=1, name='controller', ip='192.0.2.1')
    endpoint = SimpleNamespace(vm_id=3, name='endpoint', ip='192.0.2.3')
    scope = SimpleNamespace(controller=controller, worker=worker, endpoints=(endpoint,),
        options={**resource_options(), 'duration': 300, 'frequency': 1},
        images={'subscriber': (None, SimpleNamespace(immutable_ref=REF))})
    run = run_type(root, scope, None, SimpleNamespace(assert_live=mock.Mock()), TOKEN)
    (root/'benchmark').mkdir()
    submitted = []
    clock = [10]
    def kube(*arguments, payload=None):
        if arguments[:2] == ('get', 'nodes'):
            clock[0] = 50
            return json.dumps({'items': [{'metadata': {'name': guest.name}, 'status': {
                'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
                'conditions': [{'type': 'Ready', 'status': 'True'}]}}
                for guest in (controller, worker)]}).encode()
        if arguments[0] == 'create':
            submitted.append(json.loads(payload))
            clock[0] = 120
            return json.dumps({**submitted[-1], 'metadata': {
                **submitted[-1]['metadata'], 'uid': UID}}).encode()
        raise AssertionError(arguments)
    def probe(*_arguments):
        clock[0] = 100
    with mock.patch.object(run, 'runtime_versions'), \
            mock.patch.object(run, 'command', side_effect=probe), \
            mock.patch.object(run, 'kube', side_effect=kube), \
            mock.patch.object(runtime.time, 'monotonic', side_effect=lambda: clock[0]):
        run.prepare()
    return run, submitted[0]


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

    def test_single_worker_deadline_uses_submitted_job_and_keeps_elapsed_preparation(self):
        """Keep the creation anchor through later launch, refusing expired or absent budgets."""
        with tempfile.TemporaryDirectory() as temporary:
            run, submitted = completion_deadline_run(Path(temporary))
            self.assertEqual(submitted['spec']['activeDeadlineSeconds'], 780)
            self.assertEqual(run.completion_deadline, 880)
            with mock.patch.object(runtime.time, 'monotonic', return_value=250), \
                    mock.patch.object(run, 'start_publishers') as start, \
                    mock.patch.object(run, 'wait_complete') as wait:
                run.execute()
            start.assert_called_once_with()
            wait.assert_called_once_with(880)
            with mock.patch.object(runtime.time, 'monotonic', return_value=880), \
                    mock.patch.object(run, 'start_publishers') as start, \
                    mock.patch.object(run, 'wait_complete') as wait, \
                    self.assertRaises(TimeoutError):
                run.execute()
            start.assert_not_called()
            wait.assert_not_called()
            run.completion_deadline = None
            with mock.patch.object(run, 'start_publishers') as start, \
                    self.assertRaises(ValueError):
                run.execute()
            start.assert_not_called()

    def test_single_worker_wait_can_complete_after_the_old_window_without_extending_deadline(self):
        """An active owned Job may finish inside its native budget after the old owner cutoff."""
        with tempfile.TemporaryDirectory() as temporary:
            run, _submitted = completion_deadline_run(Path(temporary))
            run.cri_id = 'c'*64
            clock = [250]
            complete = {'status': {'succeeded': 1,
                'conditions': [{'type': 'Complete', 'status': 'True'}]}}
            pod = {'status': {'containerStatuses': [{'containerID': 'containerd://'+'c'*64,
                                                   'state': {'terminated': {'exitCode': 0}}}]}}
            def advance(_seconds):
                clock[0] = 800
            with mock.patch.object(runtime.time, 'monotonic', side_effect=lambda: clock[0]), \
                    mock.patch.object(runtime.time, 'sleep', side_effect=advance), \
                    mock.patch.object(run, 'start_publishers'), \
                    mock.patch.object(run, 'get_job', side_effect=[{'status': {}}, complete]), \
                    mock.patch.object(run, 'check_job_resources'), \
                    mock.patch.object(run, 'current_pod', return_value=pod):
                run.execute()
            self.assertEqual(run.completion_deadline, 880)

    def test_single_worker_scaling_uses_exact_resolved_participants_and_native_requirements(self):
        """Changing endpoint count must propagate through the real YAML/plan boundary."""
        settings = json.loads(prepare_lock(pinned_classification()).serialized)[
            'payload']['settings']
        experiment, environment, software = _intent(settings)
        for document, kind in ((experiment, 'Experiment'), (environment, 'Environment'),
                               (software, 'Software')):
            document.update(schema_version=1, kind='Continuum' + kind)
        experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
        endpoint = next(row for row in experiment['infrastructure']['clusters']
                        if row['tier'] == 'endpoint')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for count in (1, 2, 4, 8, 9):
                endpoint['resources']['vms']['count'] = count
                for name, value in (('experiment', experiment), ('environment', environment),
                                    ('software', software)):
                    (root / (name + '.yaml')).write_text(yaml.safe_dump(value))
                prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                if count == 9:
                    with self.assertRaisesRegex(ValueError, 'eight endpoints'):
                        runtime.preflight(prepared)
                    continue
                with self.subTest(endpoints=count):
                    runtime.preflight(prepared)
                    _owner, _controller, worker, ids, _images, options = runtime._planned_scope(
                        prepared.experiment, prepared.plan)
                    expected = tuple(vm.vm_id for vm in prepared.experiment.infrastructure.resources
                                     if vm.tier == 'endpoint')
                    self.assertEqual(ids, expected)
                    job = runtime._job('classification', {}, str(worker), REF, options, count)
                    container, = job['spec']['template']['spec']['containers']
                    self.assertIn({'name': 'ENDPOINT_CONNECTED', 'value': str(count)},
                                  container['env'])
                    guests = tuple(SimpleNamespace(vm_id=vm_id) for vm_id in ids)
                    required = runtime._expected_roles(guests)
                    self.assertEqual(len(required), 18 + 7 * count)
                    for vm_id in ids:
                        self.assertIn(f'publisher.{vm_id}.inspect.json', required)
                        self.assertIn(f'publisher.{vm_id}.stdout', required)
                    lines = _worker_logs()[:-1] * count + [
                        f'2026-11-07T00:00:00.000009Z Finished, processed images: {2 * count}']
                    counts, _metrics = runtime._metrics(
                        lines, {vm_id: _publisher_logs() for vm_id in ids}, 2)
                    self.assertEqual(counts['subscriber.processed'], 2 * count)
                    self.assertTrue(all(counts[f'publisher.{vm_id}.received'] == 2 for vm_id in ids))
                    if count > 1:
                        phase = prepared.plan.phases[-1]
                        changed = replace(phase, images=tuple(
                            replace(image, target_vm_ids=ids[:-1])
                            if image.role == 'publisher' else image for image in phase.images))
                        changed_plan = replace(prepared.plan, phases=(
                            *prepared.plan.phases[:-1], changed))
                        with self.assertRaisesRegex(ValueError, 'all endpoint participants'):
                            runtime.preflight(replace(prepared, plan=changed_plan))

    def test_retained_forwarding_covers_consumers_and_full_software_superset(self):
        fixture = software_case(self)
        experiment = replace(fixture.experiment, run=replace(
            fixture.experiment.run, targets=("benchmark",), required_prior_phase="software",
        ))
        plan = prepare_lock(experiment).plan
        deployment = SimpleNamespace(bindings=fixture.guests)
        consumers = tuple(g for g in fixture.guests if g.vm_id != 1)
        forwards = replace(fixture.forwards, guests=consumers)
        staged = tuple(image for image in fixture.staged
                       if any(owner.startswith("benchmark.stage:") for owner, _role in image.bindings))
        scope = runtime._scope(experiment, plan, deployment, staged, forwards)
        self.assertEqual(scope.controller, fixture.guests[0])
        with self.assertRaises(ValueError):
            runtime._scope(experiment, plan, deployment, staged, fixture.forwards)
        runtime._scope(fixture.experiment, fixture.plan, deployment, fixture.staged, fixture.forwards)
        with self.assertRaisesRegex(ValueError, "guest identities"):
            runtime._scope(experiment, plan, SimpleNamespace(bindings=consumers),
                           fixture.staged, forwards)

    def test_forwarding_rejects_missing_wrong_duplicate_or_foreign_guests(self):
        fixture = software_case(self)
        deployment = SimpleNamespace(bindings=fixture.guests)
        variants = (fixture.guests[:-1],
                    (*fixture.guests[:-1], replace(fixture.guests[-1], ip="192.0.2.99")),
                    (*fixture.guests, fixture.guests[-1]),
                    (*fixture.guests, replace(fixture.guests[-1], vm_id=99)))
        for guests in variants:
            with self.subTest(ids=[g.vm_id for g in guests]), self.assertRaises(ValueError):
                runtime._scope(fixture.experiment, fixture.plan, deployment, fixture.staged,
                               replace(fixture.forwards, guests=guests))

    def test_shared_extraction_preserves_capture_patch_seam_and_result_type(self):
        """Classification callers keep the same callable and public typed evidence."""
        # pylint: disable=protected-access
        self.assertIs(runtime._capture, shared_execution.capture)
        self.assertIs(runtime.BenchmarkExecution, shared_execution.BenchmarkExecution)
        self.assertIs(runtime.BenchmarkFailure, shared_execution.BenchmarkFailure)

    def test_pure_preflight_checks_owned_roles_before_deployment(self):
        """A controller assignment cannot become a subscriber execution target."""
        prepared = prepare_lock(pinned_classification())
        self.assertIsNone(runtime.preflight(prepared))
        phase = prepared.plan.phases[-1]
        changed = replace(phase, images=tuple(
            replace(image, target_vm_ids=(1,)) if image.role == "subscriber" else image
            for image in phase.images
        ))
        plan = replace(prepared.plan, phases=(*prepared.plan.phases[:-1], changed))
        with self.assertRaisesRegex(ValueError, "exact Kubernetes worker"):
            runtime.preflight(replace(prepared, plan=plan))

    def test_first_slice_shape_software_and_images_remain_module_owned(self):
        prepared = prepare_lock(pinned_classification())
        experiment = prepared.experiment
        worker = next(vm for vm in experiment.infrastructure.resources
                      if vm.tags.get("role") == "worker")
        extra = replace(worker, vm_id=99, index_in_cluster=2)
        variants = (
            replace(experiment, infrastructure=replace(
                experiment.infrastructure, resources=tuple(
                    replace(vm, tier='edge') if vm.vm_id == worker.vm_id else vm
                    for vm in experiment.infrastructure.resources))),
            replace(experiment, infrastructure=replace(
                experiment.infrastructure,
                resources=(*experiment.infrastructure.resources, extra),
            )),
            replace(experiment, software=experiment.software[:1]),
            replace(experiment, software=(
                replace(experiment.software[0], assigned_vm_ids=(1,)),
                experiment.software[1],
            )),
        )
        for changed in variants:
            with self.subTest(changed=changed), self.assertRaisesRegex(
                ValueError, "First classification slice",
            ):
                runtime.preflight(replace(prepared, experiment=changed))
        phases = tuple(replace(phase, images=phase.images[:-1])
                       if phase.phase == "software" else phase for phase in prepared.plan.phases)
        with self.assertRaisesRegex(ValueError, "stock and Flannel image pins"):
            runtime.preflight(replace(prepared, plan=replace(prepared.plan, phases=phases)))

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
        self.assertIn("subscriber.comm_delay_avg", metrics)
        self.assertIn("subscriber.comm_delay_stdev", metrics)
        with self.assertRaisesRegex(ValueError, "per-image"):
            runtime._metrics(worker, {3: publisher[:2] + publisher[3:]}, 2)
        with self.assertRaisesRegex(ValueError, "per-image"):
            runtime._metrics(worker[:2] + worker[3:], {3: publisher}, 2)
        for original, invalid in (("Latency (ns): 1800", "Latency (seconds): 1800"),
                                  ("Latency (ns): 1800", "Latency (ns): -1"),
                                  ("Sending data (bytes): 120", "Sending data (bytes): -1")):
            damaged = [line.replace(original, invalid) for line in publisher]
            with self.subTest(bad=invalid), self.assertRaisesRegex(ValueError, "send or return"):
                runtime._metrics(worker, {3: damaged}, 2)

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
        for samples in ((-1000, -1100), (0, -1100), (1000, -1100), (-1000, 1100)):
            with self.subTest(samples=samples):
                worker = _worker_logs()
                worker[1] = worker[1].replace("1000", str(samples[0]))
                worker[4] = worker[4].replace("1100", str(samples[1]))
                counts, metrics = runtime._metrics(worker, {3: publisher}, 2)
                valid = sum(value >= 0 for value in samples)
                self.assertEqual(counts["subscriber.one_way_valid"], valid)
                self.assertEqual(counts["subscriber.one_way_clock_skew_excluded"], 2-valid)
                self.assertNotIn("subscriber.comm_delay_avg", metrics)
                self.assertNotIn("subscriber.comm_delay_stdev", metrics)
                self.assertIn("subscriber.proc_avg", metrics)
                self.assertIn("publisher.3.latency_avg", metrics)

    def test_native_mqtt_timing_and_merged_callbacks(self):
        """Keep the original trim, timing markers, rounding and callback boundaries."""
        # pylint: disable=protected-access
        worker, publisher = _worker_logs(), _publisher_logs()
        worker[1] = worker[1].replace("1000", "2675000")
        worker[4] = worker[4].replace("1100", "3000000")
        worker[2] = worker[2].replace("2000", "2675000")
        worker[5] = worker[5].replace("2100", "3000000")
        worker[7] = worker[7].replace("00.000008Z", "01.231567899Z")
        worker.insert(0, worker[6])
        publisher[0] = publisher[0].replace(".000001Z", ".000001999Z")
        publisher[1] += "[ 16 ] Received PUBLISH (20 bytes)"
        publisher[2:4] = [publisher[2] + "Sending data (bytes): 120"]
        _, metrics = runtime._metrics(worker, {3: publisher}, 2)
        self.assertEqual(metrics["subscriber.proc_avg"], 2.68)
        self.assertEqual(metrics["subscriber.comm_delay_avg"], 2.68)
        self.assertEqual(metrics["subscriber.comm_delay_stdev"], 0)
        self.assertEqual(metrics["subscriber.total_time"], 1.23)
        self.assertEqual(metrics["publisher.3.data_avg"], .11)
        self.assertEqual(metrics["publisher.3.total_time"], .000007)
        publisher[2] = publisher[2].replace("Published data", "Processing (ns): 1")
        with self.assertRaisesRegex(ValueError, "send or return"):
            runtime._metrics(worker, {3: publisher}, 2)

    def test_missing_worker_interval_rejected(self):
        """Per-image samples alone cannot supply worker elapsed time."""
        # pylint: disable=protected-access
        for marker in ("Get item", "Read image and apply ML"):
            worker = [line for line in _worker_logs() if marker not in line]
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                runtime._metrics(worker, {3: _publisher_logs()}, 2)

    def test_empty_one_way_trim_keeps_unrelated_finite_validation(self):
        """Unavailable one-way statistics cannot mask another invalid metric."""
        # pylint: disable=protected-access
        worker = _worker_logs()
        worker[1] = worker[1].replace("1000", "-1000")
        for metric in ("proc_avg", "total_time"):
            with self.subTest(metric=metric), mock.patch.object(
                    runtime, "_worker_metrics",
                    return_value={f"subscriber.{metric}": float("nan")}), \
                    self.assertRaises(ValueError):
                runtime._metrics(worker, {3: _publisher_logs()}, 2)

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
            "application_endpoint_cpu": 0.5, "application_endpoint_memory": 0.5,
        }, 2)
        self.assertEqual(job["metadata"]["labels"], {"run": TOKEN})
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        template = job["spec"]["template"]
        self.assertEqual(template["metadata"]["labels"], {"run": TOKEN})
        self.assertEqual(template["spec"]["nodeName"], "worker2")
        self.assertEqual(template["spec"]["containers"][0]["image"], REF)
        self.assertEqual(template["spec"]["restartPolicy"], "Never")
        allocation = template["spec"]["containers"][0]["resources"]
        self.assertEqual(allocation["requests"], {"cpu": "500m", "memory": "1073741824"})
        self.assertEqual(allocation["limits"], allocation["requests"])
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


def measurement_run(owner, *, queue=False, missing_processing=False, fail=False,
                    worker_name="cloud2", procedure=None, options=None,
                    worker_lines=None, publisher_lines=None):
    """Collect offline worker and publisher logs through the selected benchmark procedure."""
    procedure = runtime if procedure is None else procedure
    # pylint: disable-next=consider-using-with
    root = Path(owner.enterContext(tempfile.TemporaryDirectory()))
    directory = root / TOKEN
    directory.mkdir(mode=0o700)
    worker = SimpleNamespace(vm_id=2, name=worker_name, ip="192.0.2.2")
    endpoint = SimpleNamespace(vm_id=3, name="endpoint3", ip="192.0.2.3")
    image = SimpleNamespace(immutable_ref=REF, identity=SimpleNamespace(
        manifest_digest=LEAF, config_digest=CONFIG,
    ))
    scope = SimpleNamespace(worker=worker, endpoints=(endpoint,),
        options={**resource_options(), "duration": 1, "frequency": 2, **(options or {})},
        images={role: (SimpleNamespace(source_ref=REF), image)
                for role in ("subscriber", "publisher")})
    worker_lines = _worker_logs() if worker_lines is None else list(worker_lines)
    publisher_lines = _publisher_logs() if publisher_lines is None else list(publisher_lines)
    if queue:
        with_queue = []
        queue_count = 0
        for line in worker_lines:
            with_queue.append(line)
            if "Processing (ns)" in line:
                queue_count += 1
                stamp = line.partition(" ")[0][:-1] + "500Z"
                with_queue.append(
                    f"{stamp} [ForkPoolWorker-1] Queue wait (ns): {queue_count * 100}")
        worker_lines = with_queue
    if missing_processing:
        worker_lines.pop(2)
    native = b"".join((line.partition(" ")[0] + " stdout F "
                        + line.partition(" ")[2] + "\n").encode() for line in worker_lines)
    observed_runs = []
    def prepare(run):
        observed_runs.append(run)
        run.cri_id = "c" * 64
        run.observe("subscriber", worker, CONFIG)
        publisher, = run.publishers
        publisher.container_id = "d" * 64
        publisher.verified = True
        run.observe("publisher", endpoint, CONFIG)
    def collect(run):
        run.save("subscriber.cri", native)
        run.save("publisher.3.stdout", ("\n".join(publisher_lines) + "\n").encode())
        roles = getattr(procedure, 'expected_roles', runtime._expected_roles)(scope.endpoints)
        for role in roles:
            if role not in {*run.artifacts, "metrics.json", "samples.csv", "measurement.json",
                            "outputs.json"}:
                run.save(role, b"offline bound fixture\n")
        return []
    with (
        mock.patch.object(procedure, "_scope", return_value=scope),
        mock.patch.object(procedure._Run, "prepare", prepare),
        mock.patch.object(procedure._Run, "create_publishers"),
        mock.patch.object(procedure._Run, "ready"),
        mock.patch.object(procedure._Run, "execute",
                          side_effect=RuntimeError("original failure") if fail else None),
        mock.patch.object(procedure._Run, "collect", collect),
        mock.patch.object(procedure._Run, "cleanup", return_value=[]),
    ):
        try:
            evidence = procedure.run_benchmark(None, None, None, None, (), None, directory)
        except runtime.BenchmarkFailure as exc:
            return directory, exc.evidence, observed_runs[0], exc
    return directory, evidence, observed_runs[0], None


class MeasurementArtifactTests(unittest.TestCase):
    """Use real measurement/summary extraction inside the normal procedure boundary."""

    def test_old_and_new_images_preserve_original_summaries_and_functional_counts(self):
        expected_counts, expected_metrics = runtime._metrics(_worker_logs(), {3: _publisher_logs()}, 2)
        for queue in (False, True):
            with self.subTest(queue=queue):
                directory, evidence, _run, failure = measurement_run(self, queue=queue)
                self.assertIsNone(failure)
                self.assertEqual(evidence.status, "succeeded")
                self.assertEqual(evidence.counts, expected_counts)
                for key, value in expected_metrics.items():
                    self.assertEqual(evidence.metrics[key], value)
                self.assertEqual("subscriber.queue_wait_avg_ms" in evidence.metrics, queue)
                metadata = json.loads((directory / evidence.artifacts["measurement.json"]).read_bytes())
                self.assertEqual(metadata["direct_queue_complete"], queue)
                self.assertFalse(metadata["study_data_complete"])
                self.assertEqual(metadata["components"]["subscriber"]["container_id"], "c" * 64)
                self.assertEqual(metadata["components"]["publisher.3"]["image"]["config_digest"], CONFIG)

    def test_partial_measurements_survive_count_failure_and_original_execution_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                directory, evidence, _run, failure = measurement_run(
                    self, missing_processing=True, fail=fail)
                self.assertIsNotNone(failure)
                self.assertEqual(evidence.status, "execution_failed" if fail else "missing_required_data")
                self.assertIn("original failure" if fail else "processed count", evidence.detail)
                metadata = json.loads((directory / evidence.artifacts["measurement.json"]).read_bytes())
                self.assertFalse(metadata["marginal_records_complete"])
                self.assertTrue((directory / evidence.artifacts["samples.csv"]).is_file())

    def test_moved_bundle_verifies_native_and_measurement_artifact_hashes(self):
        directory, evidence, _run, failure = measurement_run(self, queue=True)
        self.assertIsNone(failure)
        result = bundle_result()
        result.update({"procedure_id": "image_classification", "observed_images": list(evidence.images),
                       "placements": list(evidence.placements), "counts": evidence.counts,
                       "metrics": evidence.metrics, "resolved_inputs": evidence.resolved_inputs})
        result_bundle.write_result_bundle(directory, result=result,
            expected_artifact_roles=evidence.expected_artifact_roles, artifact_paths=evidence.artifacts)
        moved = directory.with_name("moved")
        directory.rename(moved)
        loaded = result_bundle.load_result_bundle(moved)
        self.assertTrue(loaded["acceptance"]["passed"])
        metadata = json.loads((moved / loaded["artifacts"]["measurement.json"]["path"]).read_bytes())
        native = metadata["components"]["subscriber"]
        self.assertEqual(loaded["artifacts"]["subscriber.cri"]["sha256"],
                         "sha256:" + native["native_sha256"])
        (moved / loaded["artifacts"]["samples.csv"]["path"]).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "samples.csv"):
            result_bundle.load_result_bundle(moved)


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
        """Launch only after a live subscription and keep failure evidence during cleanup."""
        for observation in ("Running", "Succeeded", "Failed", "completed Job"):
            with self.subTest(observation=observation), tempfile.TemporaryDirectory() as root:
                self._check_unready(observation, Path(root) / TOKEN)

    def _check_unready(self, observation, invocation):
        # pylint: disable=protected-access
        invocation.mkdir()
        endpoints = (SimpleNamespace(vm_id=3), SimpleNamespace(vm_id=4))
        scope = SimpleNamespace(endpoints=endpoints, options={**resource_options(), "duration": 30})
        job = runtime._job("test", {}, "worker", REF, scope.options, 2)
        pod = {"spec": job["spec"]["template"]["spec"], "status": {
            "phase": observation, "containerStatuses": [{"ready": False}]}}
        if observation == "completed Job":
            job["status"] = {"succeeded": 1}
            pod = None
        calls = []

        def cleanup(publisher):
            calls.append(publisher.guest.vm_id)
            if publisher.guest.vm_id == 4:
                raise RuntimeError("publisher cleanup refused")

        with (
            mock.patch.object(runtime, "_scope", return_value=scope),
            mock.patch.object(runtime.time, "monotonic", side_effect=[0, 0, runtime._READINESS]),
            mock.patch.object(runtime.time, "sleep") as pause,
            mock.patch.object(runtime._Run, "current_pod", return_value=pod),
            mock.patch.object(runtime._Run, "get_job", return_value=job),
            mock.patch.multiple(
                runtime._Run, prepare=mock.DEFAULT, create_publishers=mock.DEFAULT,
                execute=mock.DEFAULT, collect=mock.DEFAULT, measurements=mock.DEFAULT,
                cleanup_publisher=mock.DEFAULT, cleanup_job=mock.DEFAULT,
            ) as operations,
        ):
            for action in ("prepare", "create_publishers", "collect", "cleanup_job"):
                operations[action].side_effect = lambda action=action: calls.append(action)
            operations["cleanup_publisher"].side_effect = cleanup
            forwards = mock.Mock(spec=["assert_live"])
            error = "timed out" if observation == "Running" else "before readiness"
            with self.assertRaisesRegex(runtime.BenchmarkFailure, error) as raised:
                runtime.run_benchmark(None, None, None, None, (), forwards, invocation)
            operations["execute"].assert_not_called()
        self.assertEqual(pause.call_count, int(observation == "Running"))
        self.assertEqual(calls, ["prepare", "create_publishers", "collect", 4, 3, "cleanup_job"])
        evidence = raised.exception.evidence
        expected = "readiness_timeout" if observation == "Running" else "execution_failed"
        self.assertEqual(evidence.status, expected)
        self.assertEqual(evidence.cleanup, "failed")
        self.assertEqual(evidence.cleanup_detail, "publisher cleanup refused")


def resource_run(owner):
    """Build a native resource run whose bundle can move inside the test directory."""
    # pylint: disable-next=consider-using-with
    root = Path(owner.enterContext(tempfile.TemporaryDirectory())) / "bundle"
    root.mkdir(mode=0o700)
    (root / "benchmark").mkdir()
    guest = SimpleNamespace(vm_id=3, name="endpoint3", ip="192.0.2.3", uuid=UID)
    image = SimpleNamespace(immutable_ref=REF, identity=SimpleNamespace(
        config_digest=CONFIG, manifest_digest=LEAF))
    declaration = SimpleNamespace(source_ref=REF)
    scope = SimpleNamespace(
        options={**resource_options(), "duration": 30, "frequency": 2},
        worker=guest, endpoints=(guest,),
        images={"publisher": (declaration, image), "subscriber": (declaration, image)},
    )
    publisher = runtime._Publisher(guest, "owned-publisher", CONFIG, "c" * 64, attempted=True)
    return runtime._Run(root, scope, None, None, TOKEN, publishers=(publisher,), job_uid=UID)


class ResourceLifecycleTests(unittest.TestCase):
    """Bind native allocation records without adding resource policy to cleanup admission."""

    def setUp(self):
        self.run = resource_run(self)
        self.root = self.run.directory
        self.scope = self.run.scope
        self.guest = self.scope.worker
        self.image = self.scope.images["publisher"][1]
        self.publisher = self.run.publishers[0]
        self.record = {
            "Id": "c" * 64, "Name": "/owned-publisher", "Image": CONFIG,
            "Config": {"Image": REF, "Labels": self.run.publisher_labels(self.publisher)},
            "HostConfig": {"Memory": 536870912, "NanoCpus": 500000000,
                           "CpuQuota": 0, "CpuPeriod": 0},
        }

    def test_policy_mismatch_preserves_native_record_and_owned_cleanup_still_removes(self):
        self.record["HostConfig"]["Memory"] = 0
        raw = json.dumps([self.record]).encode()
        with mock.patch.object(self.run, "docker", return_value=raw):
            with self.assertRaisesRegex(ValueError, "resources"):
                self.run.inspect_publisher(self.publisher, policy=True)
        self.assertTrue(self.publisher.verified)
        observed = json.loads((self.root / "benchmark/publisher.3.resources.json").read_bytes())
        self.assertFalse(observed["runtime_configuration_verified"])
        self.assertEqual(observed["kernel_cgroup_limits"], "not_observed")
        self.assertEqual(json.loads((self.root / "benchmark/publisher.3.resources.inspect.json")
                                   .read_bytes())["HostConfig"]["Memory"], 0)
        with mock.patch.object(self.run, "docker", side_effect=[
            b"c" * 64 + b"\n", raw, b"", b"",
        ]) as docker:
            self.run.cleanup_publisher(self.publisher)
        self.assertIn(mock.call(self.publisher, "container", "rm", "-f", "c" * 64),
                      docker.call_args_list)

    def test_policy_success_binds_exact_vm_container_and_image(self):
        with mock.patch.object(self.run, "docker", return_value=json.dumps([self.record]).encode()):
            self.run.inspect_publisher(self.publisher, policy=True)
        receipt = json.loads((self.root / "benchmark/publisher.3.resources.json").read_bytes())
        self.assertTrue(receipt["runtime_configuration_verified"])
        self.assertEqual(receipt["binding"]["container_id"], "c" * 64)
        self.assertEqual(receipt["binding"]["vm_id"], 3)
        self.assertEqual(receipt["binding"]["image"], REF)
        self.assertEqual(receipt["observed"]["memory_limit_bytes"], 536870912)

    def test_grouped_publisher_destination_requires_exact_native_environment(self):
        """A matching owned image cannot silently send to a different worker."""
        self.run.artifact_prefix = 'worker.3'
        (self.root / 'benchmark/worker.3').mkdir()
        self.record['Config']['Labels'] = self.run.publisher_labels(self.publisher)
        expected = self.run.publisher_environment(self.publisher)
        self.record['Config']['Env'] = [f'{key}={value}' for key, value in expected.items()]
        with mock.patch.object(self.run, 'docker', return_value=json.dumps([self.record]).encode()):
            self.run.inspect_publisher(self.publisher, policy=True)
        self.record['Config']['Env'].append('MQTT_REMOTE_IP=192.0.2.99')
        with mock.patch.object(self.run, 'docker', return_value=json.dumps([self.record]).encode()):
            with self.assertRaisesRegex(ValueError, 'exact worker group'):
                self.run.inspect_publisher(self.publisher, policy=True)
            # Policy failure does not revoke exact owned-container cleanup authority.
            self.run.inspect_publisher(self.publisher)
        role = 'publisher.3.environment.failed.inspect.json'
        self.assertEqual(json.loads((self.root / self.run.artifacts[role]).read_bytes()),
                         [self.record])

    def test_foreign_publisher_cannot_complete_or_supply_resource_observations(self):
        """A successful exit belongs to the publisher with the exact ID and name."""
        job = self.run.job
        job["status"] = {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}
        self.record["State"] = {"Status": "exited", "ExitCode": 0}
        self.run.forwards = mock.Mock(spec=["assert_live"])
        for change in ({"Id": "d" * 64}, {"Name": self.record["Name"] + "0"}):
            raw = json.dumps([{**self.record, **change}]).encode()
            with (
                self.subTest(change=change),
                mock.patch.object(self.run, "docker", return_value=raw),
                mock.patch.object(self.run, "get_job", return_value=job),
                mock.patch.object(self.run, "current_pod") as pod,
                mock.patch.object(runtime.time, "monotonic", side_effect=[0, 1]),
            ):
                with self.assertRaisesRegex(ValueError, "ownership"):
                    self.run.wait_complete(1)
                pod.assert_not_called()
                self.assertEqual(self.run.artifacts, {})

    def test_subscriber_policy_requires_matching_pod_and_cri_identity(self):
        self.run.pod = {"metadata": {"name": "pod-a", "uid": UID}}
        allocation = runtime.resource_policy.allocations(self.scope.options)["subscriber"]
        record = cri_record(allocation)
        record["status"] = {
            "id": "d" * 64, "metadata": {"name": "subscriber"},
            "labels": {"io.kubernetes.pod.uid": UID}, "imageRef": REF,
            "logPath": f"/var/log/pods/default_pod-a_{UID}/subscriber/0.log",
        }
        status = {"name": "subscriber", "containerID": "containerd://" + "c" * 64,
                  "restartCount": 0}
        with mock.patch.object(self.run, "command", return_value=json.dumps(record).encode()):
            with self.assertRaisesRegex(ValueError, "identity"):
                self.run.check_subscriber(status)
        self.assertNotIn("subscriber.resources.json", self.run.artifacts)

    def test_subscriber_resource_mismatch_retains_bound_id_and_partial_native_evidence(self):
        self.run.pod = {"metadata": {"name": "pod-a", "uid": UID}}
        allocation = runtime.resource_policy.allocations(self.scope.options)["subscriber"]
        record = cri_record(allocation)
        record["info"]["runtimeSpec"]["linux"]["resources"]["memory"]["limit"] = 0
        record["status"] = {
            "id": "c" * 64, "metadata": {"name": "subscriber"},
            "labels": {"io.kubernetes.pod.uid": UID}, "imageRef": REF,
            "logPath": f"/var/log/pods/default_pod-a_{UID}/subscriber/0.log",
        }
        status = {"name": "subscriber", "containerID": "containerd://" + "c" * 64,
                  "restartCount": 0}
        with mock.patch.object(self.run, "command", return_value=json.dumps(record).encode()):
            with self.assertRaisesRegex(ValueError, "memory"):
                self.run.check_subscriber(status)
        receipt = json.loads((self.root / "benchmark/subscriber.resources.json").read_bytes())
        self.assertEqual(receipt["binding"]["pod_uid"], UID)
        self.assertEqual(receipt["binding"]["job_uid"], UID)
        self.assertFalse(receipt["runtime_configuration_verified"])
        self.assertEqual(self.run.cri_id, "c" * 64)
        self.assertIn("subscriber.inspect.json", self.run.artifacts)

    def test_job_policy_mismatch_does_not_block_uid_preconditioned_cleanup(self):
        self.run.job_attempted = True
        job = self.run.job
        job["metadata"]["uid"] = UID
        job["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"] = {}
        with self.assertRaisesRegex(ValueError, "resources"):
            self.run.check_job_resources(job)
        with mock.patch.object(self.run, "kube", side_effect=[
            json.dumps(job).encode(), b"", b"", b'{"items": []}',
        ]) as kube:
            self.run.cleanup_job()
        delete = next(call for call in kube.call_args_list if call.args[0] == "delete")
        self.assertEqual(json.loads(delete.kwargs["payload"])["preconditions"], {"uid": UID})

    def test_native_version_responses_and_resource_receipts_survive_bundle_move(self):
        native_version = (b"Version:  0.1.0\nRuntimeName:  containerd\n"
                          b"RuntimeVersion:  1.7.24\nRuntimeApiVersion:  v1\n")
        with mock.patch.object(self.run, "command", side_effect=[
            native_version, b"crictl version v1.27.1\n",
        ]), (
            mock.patch.object(self.run, "docker", return_value=b'{"Server":{"Version":"27.3.1"}}')
        ):
            self.run.runtime_versions()
        versions = json.loads((self.root / "benchmark/resources.runtime.json").read_bytes())
        self.assertEqual(versions["versions"][0]["version"]["RuntimeVersion"], "1.7.24")
        self.run.save("resources.requested.json", runtime.canonical_json(
            runtime.resource_policy.requested_record(self.scope.options)))
        with mock.patch.object(self.run, "docker", return_value=json.dumps([self.record]).encode()):
            self.run.inspect_publisher(self.publisher, policy=True)
        expected = runtime._expected_roles(self.scope.endpoints)
        for role in expected:
            if role not in self.run.artifacts:
                self.run.save(role, b"offline native fixture\n")
        result = bundle_result()
        result["procedure_id"] = "image_classification"
        result["resolved_inputs"] = self.scope.options
        result_bundle.write_result_bundle(self.root, result=result,
                                         expected_artifact_roles=expected,
                                         artifact_paths=self.run.artifacts)
        moved = self.root.with_name(self.root.name + "-moved")
        self.root.rename(moved)
        receipt = result_bundle.load_result_bundle(moved)
        self.assertTrue(receipt["acceptance"]["passed"])
        path = receipt["artifacts"]["publisher.3.resources.json"]["path"]
        self.assertEqual(json.loads((moved / path).read_bytes())["binding"]["container_id"],
                         "c" * 64)
        (moved / path).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "publisher.3.resources.json"):
            result_bundle.load_result_bundle(moved)

    def test_unknown_native_runtime_version_shape_preserves_raw_response_and_stops(self):
        with mock.patch.object(self.run, "command", return_value=b"RuntimeVersion: 1.7\n"):
            with self.assertRaisesRegex(ValueError, "runtime version"):
                self.run.runtime_versions()
        self.assertEqual((self.root / "benchmark/subscriber.runtime-version.txt").read_bytes(),
                         b"RuntimeVersion: 1.7\n")
        self.assertNotIn("resources.runtime.json", self.run.artifacts)

    def test_publisher_launch_uses_normalized_cpu_and_gib_bytes(self):
        self.run.forwards = SimpleNamespace(assert_live=lambda: None)
        image = {"RepoDigests": [REF], "Os": "linux", "Architecture": "amd64", "Id": CONFIG}
        with mock.patch.object(self.run, "docker", side_effect=[
            b"", json.dumps([image]).encode(), b"c" * 64 + b"\n",
            json.dumps([self.record]).encode(),
        ]) as docker:
            self.run.create_publishers()
        create = next(call for call in docker.call_args_list if call.args[1:3]
                      == ("container", "create"))
        self.assertIn("--memory=536870912", create.args)
        self.assertIn("--cpus=0.500", create.args)
        self.assertIn("publisher.3.resources.json", self.run.artifacts)
