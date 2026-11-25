"""\
Entry file for the benchmark.
Parse the config file, and continue from there on.

Check the documentation and help for more information.
"""

import argparse
import hashlib
import logging
import os
import sys
from pathlib import Path


def make_wide(formatter, w=120, h=36):
    """Return a wider HelpFormatter

    Args:
        formatter (HelpFormatter): Format class for Python Argparse
        w (int, optional): Width of Argparse output. Defaults to 120.
        h (int, optional): Max help positions for Argparse output. Defaults to 36.

    Returns:
        formatter: Format class for Python Argparse, possibly with updated output sizes
    """
    try:
        kwargs = {"width": w, "max_help_position": h}
        formatter(None, **kwargs)
        return lambda prog: formatter(prog, **kwargs)
    except TypeError:
        print("Argparse help formatter failed, falling back.")
        return formatter


def _report_pilot_result(result_path):
    from modules.benchmarks.result_bundle import load_result_bundle
    from input.configuration.runtime_receipt import read_json_object
    from modules.pilot_execution import PhaseLegCompletion

    if isinstance(result_path, PhaseLegCompletion):
        completion = result_path
        if completion.targets:
            return _report_fresh_phase_result(completion)
        if (
            completion.phase_completed not in ("infrastructure", "software")
            or completion.guests != "intentionally-retained" or completion.cleanup != "verified"
            or completion.primary_failure is not None or completion.cleanup_failures
            or completion.uncertain_resources
        ):
            return 1
        result_path = completion.directory / "retained_leg.json"
        document = read_json_object(result_path, "retained leg")
        expected = {
            "kind": "ContinuumRetainedLeg", "schema_version": 1,
            "run_id": completion.run_id, "lock_sha256": completion.lock_sha256,
            "phase_completed": completion.phase_completed, "guests": completion.guests,
            "temporary_resource_cleanup": completion.cleanup,
            "primary_failure_type": None, "cleanup_failures": [], "uncertain_resources": [],
        }
        if (
            type(document.get("schema_version")) is not int
            or any(document.get(key) != value for key, value in expected.items())
        ):
            return 1
        from input.configuration.resolved_lock import load_lock, prepare_lock
        from modules.pilot_execution import read_retained_phase_result

        experiment, _plan = load_lock(completion.directory / 'experiment_lock.json')
        read_retained_phase_result(completion.directory, prepare_lock(experiment),
                                   run_id=completion.run_id)
        print(result_path)
        return 0
    result = load_result_bundle(result_path.parent)
    print(result_path)
    return 0 if result["acceptance"]["passed"] else 1


def _report_fresh_phase_result(completion):
    """Check a saved phase-only result against its exact lock and confirmed state."""
    from input.configuration.resolved_lock import load_lock, prepare_lock
    from modules.pilot_execution import read_fresh_phase_result

    if (completion.targets not in (("infrastructure",), ("infrastructure", "software"))
        or completion.phase_completed != completion.targets[-1]
        or type(completion.delete_requested) is not bool
        or completion.cleanup != "verified" or completion.primary_failure is not None
        or completion.cleanup_failures or completion.uncertain_resources):
        return 1
    delete = completion.delete_requested
    teardown = "succeeded" if delete else "not_requested"
    if (completion.guests != ("deleted" if delete else "intentionally-retained")
        or completion.deployment_teardown != teardown):
        return 1
    try:
        experiment, _plan = load_lock(completion.directory/'experiment_lock.json')
        prepared = prepare_lock(experiment)
        if ('sha256:'+hashlib.sha256(prepared.serialized).hexdigest() != completion.lock_sha256
            or experiment.run.targets != completion.targets
            or experiment.provider.config['delete_on_exit'] is not delete):
            return 1
        read_fresh_phase_result(completion.directory, prepared, run_id=completion.run_id)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 1
    print(completion.directory/'phase_leg.json')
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
        formatter_class=make_wide(argparse.HelpFormatter, w=120, h=500)
    )
    parser_obj.add_argument("config", help="canonical experiment YAML")
    parser_obj.add_argument("--output-dir", help="separate private invocation output root")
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
    try:
        return _run_canonical(arguments.config, output_dir=arguments.output_dir,
                              verbose=arguments.verbose, handoff=handoff)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logging.error("Continuum failed: %s", exc, exc_info=arguments.verbose)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
