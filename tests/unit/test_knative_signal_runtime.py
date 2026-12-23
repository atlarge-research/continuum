"""Exercise the signal adapter through real plans and the shared Knative lifecycle."""
# Private lifecycle hooks exercise adapter accounting without guest effects.
# pylint: disable=protected-access

from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import importlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from applications.signal_classification.src import protocol
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.benchmarks.knative_image_classification import contract, observations, runtime
from modules.benchmarks.result_bundle import load_result_bundle
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.test_knative_classification_contract import options, prepared_case
from tests.unit.test_knative_classification_observations import snapshot

PROCEDURE = "knative_signal_classification"


def signal_case(**kwargs):
    """Resolve installed module descriptors with their real capability and image bindings."""
    config = options()
    config.pop("threads")
    config["count"] = 32
    return prepared_case(procedure=PROCEDURE, config=config, **kwargs)


class KnativeSignalRuntimeTests(unittest.TestCase):
    """Signal policy cannot weaken image, provider or cleanup ownership checks."""

    def setUp(self):
        self.adapter = importlib.import_module(
            "modules.benchmarks.knative_signal_classification.runtime")

    def test_tomato_template_plans_one_fixture_pass_with_knative(self):
        """Check the operator copy with the shipped software and an offline QEMU profile."""
        root = Path(__file__).resolve().parents[2]
        template = root / "projects/edgeless-signal/r06-tomato-knative.yaml"
        environment = root / "configs/profiles/environment/local-qemu-22.04.yaml"
        with tempfile.TemporaryDirectory() as temporary:
            experiment = Path(temporary) / template.name
            experiment.write_bytes(template.read_bytes())
            profile = yaml.safe_load(environment.read_bytes())
            profile["provider"]["config"].update(netperf=True, delete_on_exit=True)
            (experiment.parent / "r06-local.yaml").write_text(yaml.safe_dump(profile),
                                                            encoding="utf-8")
            prepared = prepare_lock(resolve_experiment(experiment))
        adapter = load_benchmark_runtime(prepared, repo_root=root)
        self.assertEqual(adapter.procedure_id, PROCEDURE)
        config = prepared.experiment.benchmark.config
        self.assertEqual((config["count"], config["frequency_hz"]), (32, 5))
        network = prepared.experiment.infrastructure.network
        self.assertEqual((network.emulation, network.wireless_preset), (True, "4g"))

    def test_real_resolved_module_dispatch_and_image_closure(self):
        """The selected installed runtime owns both pinned workload roles and bound providers."""
        prepared = signal_case()
        adapter = load_benchmark_runtime(prepared, repo_root=Path(__file__).resolve().parents[2])
        self.assertEqual(adapter.procedure_id, PROCEDURE)
        planned = contract.planned_scope(prepared.experiment, prepared.plan, procedure=PROCEDURE)
        self.assertEqual((planned.controller_id, planned.worker_ids, planned.endpoint_ids),
                         (1, (2,), (3,)))
        phase, = (phase for phase in prepared.plan.phases if phase.phase == "benchmark")
        self.assertEqual([image.role for image in phase.images], ["function", "publisher"])
        self.assertTrue(all(image.local_name.startswith("knative-signal-")
                            for image in phase.images))

    def test_fixed_initial_shape_rejects_expansion_and_wrong_procedure(self):
        """The first signal pilot accepts no unqualified scaling or image-workload substitution."""
        for selected in (signal_case(workers=2), signal_case(endpoints=2), prepared_case()):
            with self.subTest(selected=selected.experiment.benchmark.descriptor.name), \
                 self.assertRaises(ValueError):
                self.adapter.preflight(selected)
        prepared = signal_case()
        benchmark = replace(prepared.experiment.benchmark,
                            config={**prepared.experiment.benchmark.config, "max_scale": 2})
        with self.assertRaises(ValueError):
            self.adapter.preflight(replace(prepared, experiment=replace(prepared.experiment,
                                                                       benchmark=benchmark)))

    def test_options_default_to_32_and_reject_meaningless_threads(self):
        """Signal preserves its baked persistent CPU function command."""
        descriptor = importlib.import_module(
            "modules.benchmarks.knative_signal_classification.descriptor").DESCRIPTOR
        config = options()
        config.pop("threads")
        config.pop("count")
        resolved = descriptor.resolve_options(config, Path("case.yaml"), "benchmark.config")
        self.assertEqual(resolved["count"], 32)
        self.assertNotIn("threads", resolved)
        with self.assertRaises(ValueError):
            descriptor.resolve_options({**config, "threads": 1}, Path("case.yaml"),
                                       "benchmark.config")

    def test_service_and_observed_pod_preserve_baked_command(self):
        """Both manifest and actual descendants must keep signal args/command absent."""
        config = signal_case().experiment.benchmark.config
        reference = "127.0.0.1:55023/function@sha256:" + "b" * 64
        manifest = contract.service_manifest("continuum-" + "a" * 32, "a" * 32,
            ("worker",), reference, config, procedure=PROCEDURE)
        function, = manifest["spec"]["template"]["spec"]["containers"]
        self.assertNotIn("args", function)
        self.assertNotIn("command", function)
        self.assertEqual(manifest["metadata"]["name"], "signal-classification")
        self.assertEqual(manifest["metadata"]["labels"]["continuum.io/benchmark"], PROCEDURE)
        value = snapshot()
        value["service"]["metadata"]["name"] = "signal-classification"
        value["configurations"]["items"][0]["metadata"]["ownerReferences"][0]["name"] = (
            "signal-classification")
        value["service"]["spec"] = deepcopy(manifest["spec"])
        value["revisions"]["items"][0]["spec"] = deepcopy(manifest["spec"]["template"]["spec"])
        value["pods"]["items"][0]["spec"]["containers"][0].pop("args")
        def verify():
            return observations.verify(value, namespace="continuum-" + "a" * 32,
                service_uid=value["service"]["metadata"]["uid"], workers=("worker",),
                references={"function": reference, "queue-proxy": "queue-ref"},
                options=config, procedure=PROCEDURE)
        self.assertEqual(verify()["ready_replicas"], 1)
        value["pods"]["items"][0]["spec"]["containers"][0]["args"] = ["--threads", "1"]
        with self.assertRaisesRegex(ValueError, "arguments"):
            verify()

    def test_signal_failure_finalizes_its_own_procedure_and_input_identities(self):
        """Failure publication must not become an image benchmark or lose model provenance."""
        prepared = signal_case()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            directory.mkdir(mode=0o700)
            (directory / "experiment_lock.json").write_bytes(prepared.serialized)
            with patch.object(runtime, "_scope", side_effect=ValueError("pre-effect failure")), \
                 self.assertRaises(runtime.BenchmarkFailure) as caught:
                self.adapter.run_benchmark(prepared.experiment, prepared.plan, None,
                                           None, (), None, directory)
            self.assertEqual(caught.exception.evidence.procedure_id, PROCEDURE)
            completion = SimpleNamespace(directory=directory, run_id="run",
                lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
                phase_completed="software", benchmark=None, primary_failure=caught.exception,
                teardown_failure=None, cleanup="verified")
            self.adapter.finalize_result(completion)
            result = load_result_bundle(directory)
            self.assertFalse(result["acceptance"]["passed"])
            self.assertEqual(result["resolved_inputs"]["reference_sha256"],
                "94a5c7b0c46fc103e8f72870ecacf38b59bf5c6112da424c2ad09b7d56c52555")
            self.assertEqual(result["resolved_inputs"]["model_sha256"],
                "a0b55ad8becec36fa195fa55bcf393fe52bbaf6cde8b6a7b7d5b2146a56b303f")

    def test_signal_reference_is_checked_before_scope_or_guest_effects(self):
        """A changed tracked reference file fails closed before workload authority is used."""
        prepared = signal_case()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            directory.mkdir()
            with patch.object(self.adapter, "references", side_effect=ValueError("hash drift")), \
                 patch.object(runtime, "_scope") as scope, self.assertRaises(ValueError):
                self.adapter.run_benchmark(prepared.experiment, prepared.plan, None,
                                           None, (), None, directory)
            scope.assert_not_called()

    def test_shared_lifecycle_extracts_signal_and_retains_exact_reference_bytes(self):
        """Explicit fake native phases exercise the real adapter, extractor and portable writer."""
        prepared = signal_case()
        admitted = self.adapter.references()
        planned = contract.planned_scope(prepared.experiment, prepared.plan, procedure=PROCEDURE)
        guests = {vm.vm_id: SimpleNamespace(vm_id=vm.vm_id, name=f"guest{vm.vm_id}",
                    ip=f"192.0.2.{vm.vm_id}")
                  for vm in prepared.experiment.infrastructure.resources}
        calls = []

        def phase(name):
            def invoke(run):
                calls.append((name, run.procedure))
                run.host = "signal.continuum.test"
                run.publisher_elapsed_ns = 7000000000
                if name == "verify_native":
                    # These are explicit fake observations, not a native runtime claim.
                    for role, vm_id in (("function", 2), ("publisher", 3)):
                        pin = run.options["image_pins"][role]
                        digest = "sha256:" + pin["source_ref"].split("@sha256:")[1]
                        run.observed[role, vm_id] = {"role": role, "vm_id": vm_id,
                            "source_ref": pin["source_ref"], "staged_ref": pin["source_ref"],
                            "manifest_digest": digest, "config_digest": pin["config_digest"],
                            "observed_image_id": pin["config_digest"]}
                        run.placements[role, vm_id] = {"role": role, "vm_id": vm_id,
                            "guest_name": guests[vm_id].name, "runtime_node": guests[vm_id].name}
                return [] if name in ("collect", "cleanup") else None
            return invoke

        def collect(run):
            calls.append(("collect", run.procedure))
            scope = {"run_id": run.token, "publisher_id": run.publishers[0].guest.name,
                     "reference_sha256": admitted.fixture.reference_sha256}
            rows = [{"schema_version": 1, "kind": "start", **scope,
                "input_set": "r06-tomato-v1", "model_sha256": admitted.fixture.model_sha256,
                "requested": 32, "frequency_hz": 5.0, "started_ns": 1000, "wall_start_ns": 1000,
                "route": run.route, "host_header": run.host, "request_deadline_seconds": 30,
                "connection_policy":
                    "one fresh HTTP connection and one in-flight request per invocation"}]
            correct = 0
            for sequence, reference in enumerate(admitted.rows):
                identity = protocol.Identity(f"{run.token}:{scope['publisher_id']}:{sequence}",
                    reference["sample_id"], admitted.fixture.model_sha256,
                    reference["tensor_sha256"])
                scheduled = 1000 + sequence * 200000000
                shared = {"schema_version": 1, **scope, **asdict(identity),
                          "sequence": sequence, "scheduled_start_ns": scheduled}
                rows.append({**shared, "kind": "attempt", "admitted_ns": scheduled})
                response = json.loads(protocol.encode_response(
                    protocol.prediction(identity, reference["probability"], 7)))
                agrees = reference["predicted_label"] == reference["dataset_label"]
                correct += agrees
                rows.append({**shared, **response, "kind": "completion",
                    "actual_start_ns": scheduled, "completed_ns": scheduled + 10,
                    "round_trip_ns": 10, "schedule_lag_ns": 0, "reference_agrees": True,
                    "dataset_label_correct": agrees})
            rows.append({"schema_version": 1, "kind": "summary", **scope,
                "requested": 32, "attempted": 32, "matched": 32, "reference_agreement": 32,
                "dataset_label_correct": correct, "invocation_dataset_label_accuracy": correct / 32,
                "elapsed_ns": 6300000000, "achieved_rate_hz": 32e9 / 6300000000})
            run.save(run.publishers[0].artifact("stdout"),
                     ("\n".join(json.dumps(row) for row in rows) + "\n").encode())
            for role in run.expected_artifacts:
                if role not in run.artifacts and role != "measurements.json":
                    run.save(role, {})
            return []

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ("a" * 32)
            directory.mkdir(mode=0o700)
            (directory / "experiment_lock.json").write_bytes(prepared.serialized)
            with patch.object(runtime, "_scope", return_value=(planned, guests, {})) as scope, \
                 patch.object(runtime._Run, "launch", phase("launch")), \
                 patch.object(runtime._Run, "ready", phase("ready")), \
                 patch.object(runtime._Run, "publisher", phase("publisher")), \
                 patch.object(runtime._Run, "verify_native", phase("verify_native")), \
                 patch.object(runtime._Run, "collect", collect), \
                 patch.object(runtime._Run, "cleanup", phase("cleanup")):
                evidence = self.adapter.run_benchmark(prepared.experiment, prepared.plan, None,
                                                       None, (), None, directory)
            self.assertEqual(scope.call_args.kwargs["procedure"], PROCEDURE)
            self.assertEqual(calls, [(name, PROCEDURE) for name in
                ("launch", "ready", "publisher", "verify_native", "collect", "cleanup")])
            self.assertEqual((evidence.status, evidence.cleanup), ("succeeded", "succeeded"))
            self.assertEqual(evidence.counts["reference_agreement"], 32)
            self.assertEqual(evidence.counts["dataset_label_correct"], 24)
            self.assertEqual(evidence.metrics["invocation_dataset_label_accuracy"], .75)
            self.assertEqual(hashlib.sha256((directory / evidence.artifacts[
                "references.json"]).read_bytes()).hexdigest(), self.adapter.REFERENCE_SHA256)
            completion = SimpleNamespace(directory=directory, run_id="run",
                lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
                phase_completed="benchmark", benchmark=evidence, primary_failure=None,
                teardown_failure=None, cleanup="verified")
            self.adapter.finalize_result(completion)
            result = load_result_bundle(directory)
            self.assertTrue(result["acceptance"]["passed"])
            self.assertEqual(result["procedure_id"], PROCEDURE)


if __name__ == "__main__":
    unittest.main()
