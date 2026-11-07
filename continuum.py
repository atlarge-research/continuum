"""\
Entry file for the benchmark.
Parse the config file, and continue from there on.

Check the documentation and help for more information.
"""

import argparse
import hashlib
import logging
import os
import os.path
import sys
import time
from pathlib import Path

from application import application
from infrastructure import (
    ansible,
    image_registry,
    infrastructure,
    machine as machine_utils,
    state as infra_state,
)

# pylint: disable-next=redefined-builtin
from input import input
from input.configuration import (
    config_access, run_schema_validation, runtime_phase_targets, yaml_parser,
)
from resource_manager import resource_manager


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


def set_logging(args):
    """Enable logging to both stdout and file (BENCHMARK_FOLDER/logs)
    If -v/--verbose is used, stdout will report logging.DEBUG, otherwise only logging.INFO
    The file will always use logging.DEBUG (which is the bigger scope)

    Args:
        args (Namespace): Argparse object

    Returns:
        (timestamp): Timestamp of the log file, used for all saved files
    """
    # Log to file parameters
    log_dir = config_access.runtime_logs_dir(args.config)
    if not os.path.exists(log_dir):
        os.makedirs(log_dir)

    t = time.strftime("%Y-%m-%d_%H:%M:%S", time.gmtime())

    orchestrator_name = "no-orchestrator"
    benchmark_stage_label = "no-application"
    if not config_access.infra_only(args.config):
        orchestrator_name = config_access.orchestrator_name(args.config)
    if config_access.runs_application(args.config):
        try:
            stage_ids = config_access.benchmark_stage_ids(args.config)
            benchmark_stage_label = stage_ids[0] if stage_ids else "benchmark-pipeline"
        except ValueError:
            benchmark_stage_label = "benchmark-pipeline"

    if config_access.infra_only(args.config):
        log_name = "%s_infra_only.log" % (t)
    elif not config_access.runs_application(args.config):
        log_name = "%s_%s_%s.log" % (
            t,
            args.config["mode"],
            orchestrator_name,
        )
    else:
        log_name = "%s_%s_%s_%s.log" % (
            t,
            args.config["mode"],
            orchestrator_name,
            benchmark_stage_label,
        )

    file_handler = logging.FileHandler(os.path.join(log_dir, log_name))
    file_handler.setLevel(logging.DEBUG)

    # Log to stdout parameters
    stdout_handler = logging.StreamHandler(sys.stdout)
    if args.verbose:
        stdout_handler.setLevel(logging.DEBUG)
    else:
        stdout_handler.setLevel(logging.INFO)

    # Set parameters
    logging.basicConfig(
        format="[%(asctime)s %(pathname)s:%(lineno)s - %(funcName)s() ] %(message)s",
        level=logging.DEBUG,
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[file_handler, stdout_handler],
    )

    logging.info("Logging has been enabled. Writing to stdout and file %s/%s", log_dir, log_name)
    return t


def _log_vm_access_hints(config, header="To access the VMs"):
    """Log SSH access hints for the current runtime config when available."""
    ssh_targets = config.get("cloud_ssh", []) + config.get("edge_ssh", []) + config.get(
        "endpoint_ssh", []
    )
    ssh_key = config.get("ssh_key")

    if ssh_targets and ssh_key:
        commands = ["ssh %s -i %s" % (ssh, ssh_key) for ssh in ssh_targets]
        logging.info("%s:\n\t%s\n", header, "\n\t".join(commands))

    if config.get("infrastructure", {}).get("provider") == "qemu":
        logging.info(
            "QEMU fallback inspection hint: use `virsh --connect qemu:///system list --all` "
            "to enumerate VMs "
            "when SSH hints are not yet available in the log."
        )


def main(args):
    """Main control function of the framework

    Args:
        args (Namespace): Argparse object
    """
    try:
        run_infrastructure, run_software, run_application = (
            runtime_phase_targets.resolve_runtime_targets(args.config)
        )
        run_schema_validation.validate_run_keys(
            args.config["domains"]["run"], "runtime configuration", "domains.run"
        )
    except ValueError as exc:
        logging.error("%s", exc)
        sys.exit(1)

    try:
        lock_path = yaml_parser.write_experiment_lock(args.config)
    except ValueError as exc:
        logging.error("Failed to write experiment lock: %s", exc)
        sys.exit(1)
    if lock_path:
        logging.info("Wrote resolved experiment lock to %s", lock_path)

    machines = []
    if run_infrastructure:
        machines = infrastructure.start(args.config)
        _log_vm_access_hints(args.config, header="VM access hints after infrastructure phase")
        state_path = infra_state.save_state(args.config, "infrastructure", machines)
        logging.info("Saved phase state: %s (phase=infrastructure)", state_path)
    else:
        required_phase = runtime_phase_targets.required_state_phase_for_targets(
            run_infrastructure, run_software, run_application
        )
        try:
            _state_payload, machines = infra_state.load_resume_state(args.config, required_phase)
        except FileNotFoundError:
            logging.error(
                "Cannot skip infrastructure: state file does not exist: %s",
                infra_state.state_file_path(args.config),
            )
            logging.error("Run once with run.targets including 'infrastructure' to create state")
            sys.exit(1)
        except (OSError, ValueError) as exc:
            logging.error("%s", exc)
            sys.exit(1)
        try:
            if args.config["infrastructure"].get("delete"):
                for owner in machines:
                    if owner.is_local:
                        continue
                    _, error = owner.process_on_owner(
                        args.config, ["true"], timeout_seconds=30,
                    )[0]
                    if error:
                        raise RuntimeError(
                            f"Physical worker {owner.name}: " + "\n".join(error)
                        )
            reachable_targets = machine_utils.validate_resume_ssh_reachability(
                args.config,
                machines,
            )
        except RuntimeError as exc:
            logging.error("Cannot resume retained deployment: %s", exc)
            sys.exit(1)
        logging.info(
            "Resume SSH preflight succeeded for %d managed guest(s)",
            len(reachable_targets),
        )
        logging.info("Skipping infrastructure phase based on run targets")
        _log_vm_access_hints(args.config, header="VM access hints from resumed state")
        image_registry.prepare_runtime_images(args.config, machines)

    if not machines:
        logging.error("No machines available for software/application phases")
        sys.exit(1)

    runner = ansible.AnsibleRunner(args.config, machines)

    if run_software:
        resource_manager.start(runner)
        state_path = infra_state.save_state(args.config, "software", machines)
        logging.info("Saved phase state: %s (phase=software)", state_path)
    else:
        logging.info("Skipping software phase based on run targets")

    if run_application:
        application.start(runner)
        state_path = infra_state.save_state(args.config, "application", machines)
        logging.info("Saved phase state: %s (phase=application)", state_path)

    if args.config["infrastructure"]["delete"]:
        infrastructure.delete_vms(args.config, machines)
        logging.info("Finished\n")
    else:
        _log_vm_access_hints(args.config)

        if config_access.has_addon(args.config, "observability"):
            logging.info(
                "To access Grafana: ssh -L 3000:%s:3000 %s -i %s",
                args.config["control_ips"][0],
                args.config["cloud_ssh"][0],
                args.config["ssh_key"],
            )
            logging.info(
                "To access Prometheus: ssh -L 9090:%s:9090 %s -i %s",
                args.config["control_ips"][0],
                args.config["cloud_ssh"][0],
                args.config["ssh_key"],
            )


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
        print(result_path)
        return 0
    result = load_result_bundle(result_path.parent)
    print(result_path)
    return 0 if result["acceptance"]["passed"] else 1


def _report_fresh_phase_result(completion):
    """Check a saved phase-only result against its exact lock and confirmed state."""
    from input.configuration.runtime_receipt import canonical_json, read_json_object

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
    path = completion.directory / "phase_leg.json"
    try:
        paths = (path, completion.directory / "experiment_lock.json",
                 completion.directory / "deployment_state.json")
        if any(item.is_symlink() or not item.is_file() for item in paths):
            return 1
        receipt = read_json_object(path, "phase leg")
        expected = {
            "kind": "ContinuumPhaseLeg", "schema_version": 1,
            "run_id": completion.run_id, "lock_sha256": completion.lock_sha256,
            "requested_targets": list(completion.targets),
            "phase_completed": completion.phase_completed, "guests": completion.guests,
            "temporary_resource_cleanup": "verified", "primary_failure_type": None,
            "cleanup_failures": [], "uncertain_resources": [],
            "deployment_teardown": {"requested": delete, "status": teardown},
        }
        if (type(receipt.get("schema_version")) is not int
            or type(receipt.get("deployment_teardown", {}).get("requested")) is not bool
            or any(receipt.get(key) != value for key, value in expected.items())):
            return 1
        lock = read_json_object(paths[1], "lock")
        payload = lock["payload"]
        settings = payload["settings"]
        state = read_json_object(paths[2], "state snapshot")
        raw_state = paths[2].read_bytes()
        if (receipt.get("deployment_state") != {
                "path": "deployment_state.json", "size": len(raw_state),
                "sha256": "sha256:" + hashlib.sha256(raw_state).hexdigest(),
            }
            or "sha256:" + hashlib.sha256(paths[1].read_bytes()).hexdigest()
            != completion.lock_sha256
            or lock["kind"] != "ContinuumExperimentLock" or lock["schema_version"] != 2
            or lock["payload_sha256"] != hashlib.sha256(canonical_json(payload)).hexdigest()
            or settings["run"]["targets"] != list(completion.targets)
            or settings["run"]["prepare_for_resume"] is not False
            or settings["run"]["required_prior_phase"] is not None
            or settings["provider"]["config"]["delete_on_exit"] is not delete
            or state["kind"] != "ContinuumState" or state["schema_version"] != 3
            or state["deployment_id"] != completion.run_id
            or state["phase_completed"] != completion.phase_completed
            or state["resume_fingerprint"] != payload["resume_fingerprint"]):
            return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 1
    print(path)
    return 0


def _run_admitted_pilot(source, admission_path, *, verbose):
    # The admitted path is staged before the coordinated legacy cutover.
    from modules.infrastructure.qemu.sshd_admission import attest_sshd
    from modules.pilot_execution import PhaseLegFailure, run_pilot

    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO)
    try:
        result_path = run_pilot(
            source, admission_path, repo_root=Path(__file__).resolve().parent,
            attest_sshd=attest_sshd,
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
    """Dispatch the positional experiment through the admitted pilot or existing runner."""
    parser_obj = argparse.ArgumentParser(
        formatter_class=make_wide(argparse.HelpFormatter, w=120, h=500)
    )

    admission_path = os.environ.get("CONTINUUM_PILOT_ADMISSION")
    if admission_path is None:
        parser_obj.add_argument(
            "config", type=lambda x: input.start(parser_obj, x), help="benchmark config file"
        )
    else:
        parser_obj.add_argument("config", help="benchmark config file")
    parser_obj.add_argument("-v", "--verbose", action="store_true", help="increase verbosity level")

    arguments = parser_obj.parse_args(argv)
    if admission_path is not None:
        try:
            if not admission_path:
                raise ValueError("CONTINUUM_PILOT_ADMISSION requires a private receipt path")
            return _run_admitted_pilot(arguments.config, admission_path, verbose=arguments.verbose)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.error("Continuum pilot failed: %s", exc, exc_info=arguments.verbose)
            return 1

    timestamp = set_logging(arguments)
    arguments.config["timestamp"] = timestamp

    input.print_input(arguments.config)

    main(arguments)
    return 0


if __name__ == "__main__":
    sys.exit(cli())
