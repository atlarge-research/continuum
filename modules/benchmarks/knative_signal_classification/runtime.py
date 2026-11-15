"""Bind the frozen R06 fixture to the existing normal Knative workload lifecycle."""

from pathlib import Path

from modules.benchmarks.knative_image_classification import contract, runtime as shared
from modules.benchmarks.knative_signal_classification import measurements
from modules.runtime_dispatch import BenchmarkRuntime

REFERENCE_SHA256 = "94a5c7b0c46fc103e8f72870ecacf38b59bf5c6112da424c2ad09b7d56c52555"


def references():
    """Verify the exact accepted textual reference without loading tensors or weights."""
    return measurements.load_references(Path(__file__).resolve().parents[3]
        / "applications/signal_classification/references/tomato-v1.json", REFERENCE_SHA256)


def preflight(prepared):
    """Keep the initial signal pilot to its single worker, endpoint and replica."""
    planned = contract.planned_scope(prepared.experiment, prepared.plan,
                                     procedure=contract.SIGNAL_PROCEDURE)
    options = prepared.experiment.benchmark.config
    if (len(planned.worker_ids) != 1 or len(planned.endpoint_ids) != 1
        or options["min_scale"] != 1 or options["max_scale"] != 1):
        raise ValueError("Signal pilot requires one worker, one endpoint and fixed scale one")
    references()


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Use shared native ownership, collection and cleanup after verifying reference bytes."""
    # The normal module dispatch supplies the same independently admitted lifecycle inputs.
    # pylint: disable=too-many-positional-arguments
    admitted = references()
    return shared.run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory,
        procedure=contract.SIGNAL_PROCEDURE, signal_references=admitted)


def finalize_result(completion):
    """Publish the signal procedure identity after the coordinator's deployment teardown."""
    return shared.finalize_result(completion, procedure=contract.SIGNAL_PROCEDURE)


RUNTIME = BenchmarkRuntime(contract.SIGNAL_PROCEDURE, preflight, run_benchmark, finalize_result)
