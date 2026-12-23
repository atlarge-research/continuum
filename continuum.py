"""Plan or run a composed Continuum experiment."""

import argparse
import logging
import os
import sys
from pathlib import Path


def _show_plan(source):
    """Show the resolved request without checking hosts or creating an invocation."""
    # Keep --help usable before the framework dependencies are installed.
    # pylint: disable=import-outside-toplevel
    from input.configuration.resolve_experiment import resolve_experiment
    from input.configuration.resolved_lock import prepare_lock

    prepared = prepare_lock(resolve_experiment(Path(source)))
    print("Planned phases", *prepared.plan.targets)
    print("VM Cluster vCPUs GiB Quota")
    for vm in prepared.experiment.infrastructure.resources:
        print(vm.vm_id, repr(vm.cluster_id), vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota)
    print("Resume fingerprint", prepared.resume_fingerprint)
    return 0


def _report_pilot_result(result_path):
    """Report the saved result and return its verified exit status."""
    # Load runtime modules only for execution, keeping --help and --plan independent.
    # pylint: disable=import-outside-toplevel
    from modules.benchmarks.result_bundle import load_result_bundle
    from modules.pilot_execution import PhaseLegCompletion

    if isinstance(result_path, PhaseLegCompletion):
        return _report_phase_result(result_path)
    result = load_result_bundle(result_path.parent)
    print(result_path)
    return 0 if result["acceptance"]["passed"] else 1


def _report_phase_result(completion):
    """Match the coordinator's completion to the saved phase, lock and state."""
    # pylint: disable=import-outside-toplevel
    from input.configuration.resolved_lock import load_lock, prepare_lock
    from modules.pilot_execution import read_fresh_phase_result, read_retained_phase_result

    if completion.failed or completion.cleanup != "verified":
        return 1
    directory = completion.directory
    try:
        experiment, _plan = load_lock(directory / "experiment_lock.json")
        prepared = prepare_lock(experiment)
        if completion.targets:
            receipt = read_fresh_phase_result(directory, prepared, run_id=completion.run_id)
            teardown = receipt["deployment_teardown"]
            if (tuple(receipt["requested_targets"]) != completion.targets
                    or teardown["requested"] is not completion.delete_requested
                    or teardown["status"] != completion.deployment_teardown):
                return 1
            path = directory / "phase_leg.json"
        else:
            receipt = read_retained_phase_result(directory, prepared, run_id=completion.run_id)
            path = directory / "retained_leg.json"
        if (receipt["run_id"] != completion.run_id
                or receipt["lock_sha256"] != completion.lock_sha256
                or receipt["phase_completed"] != completion.phase_completed
                or receipt["guests"] != completion.guests):
            return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logging.error("Cannot verify phase result in %s: %s", directory, exc)
        return 1
    print(path)
    return 0


def _run_canonical(source, *, output_dir=None, verbose=False, handoff=None):
    # The ordinary entry uses the installed canonical module contracts.
    from modules.infrastructure.qemu.sshd_admission import attest_sshd
    from modules.pilot_execution import PhaseLegFailure, run_pilot

    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO)
    try:
        result_path = run_pilot(
            source, output_dir=output_dir, repo_root=Path(__file__).resolve().parent,
            attest_sshd=attest_sshd,
            **(handoff or {}),
        )
    except PhaseLegFailure as exc:
        receipt = exc.completion.directory / (
            "phase_leg.json" if exc.completion.targets else "retained_leg.json"
        )
        if receipt.is_file():
            logging.error("%s leg evidence saved to %s",
                          "Phase" if exc.completion.targets else "Retained", receipt)
        raise
    return _report_pilot_result(result_path)


def cli(argv=None):
    """Run a canonical composed experiment through the installed coordinator."""
    parser_obj = argparse.ArgumentParser(
        description="Plan offline with --plan. By default run the experiment on its hosts.",
        allow_abbrev=False,
    )
    parser_obj.add_argument("config", help="canonical experiment YAML")
    mode = parser_obj.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="show phases and VMs without launching")
    mode.add_argument("--output-dir", help="separate private invocation output root")
    parser_obj.add_argument("-v", "--verbose", action="store_true")
    arguments = parser_obj.parse_args(argv)
    if "CONTINUUM_PILOT_ADMISSION" in os.environ:
        parser_obj.error("CONTINUUM_PILOT_ADMISSION is retired; use the environment profile")
    run_id = os.environ.get("CONTINUUM_PILOT_RUN_ID")
    expected_lock = os.environ.get("CONTINUUM_PILOT_EXPECTED_LOCK_SHA256")
    expected_state = os.environ.get("CONTINUUM_PILOT_EXPECTED_STATE_SHA256")
    if (run_id is None) != (expected_lock is None):
        parser_obj.error("runner run ID and expected lock must be supplied together")
    if expected_state is not None and run_id is None:
        parser_obj.error("predecessor state requires a paired runner handoff")
    handoff = {}
    if run_id is not None:
        handoff = {"run_id": run_id, "expected_lock_sha256": expected_lock}
        if expected_state is not None:
            handoff["expected_state_sha256"] = expected_state
    if arguments.plan and handoff:
        parser_obj.error("--plan cannot consume a runner handoff")
    try:
        if arguments.plan:
            return _show_plan(arguments.config)
        return _run_canonical(arguments.config, output_dir=arguments.output_dir,
                              verbose=arguments.verbose, handoff=handoff)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logging.error("Continuum failed: %s", exc, exc_info=arguments.verbose)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
