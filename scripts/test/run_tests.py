#!/usr/bin/env python3
"""\
Main test runner for Continuum end-to-end testing framework.
Discovers and executes test configurations, tracks results, and generates reports.
"""

import argparse
import errno
import json
import os
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional
from uuid import uuid4

# Add project root to path to import test_utils
script_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(os.path.dirname(script_dir))
sys.path.insert(0, project_root)

# Import e2e utilities from scripts.test.support.  The runner itself stays at
# scripts/test/run_tests.py as the stable operator entrypoint.
import importlib.util

test_utils_path = os.path.join(os.path.dirname(__file__), "support", "e2e_utils.py")
spec = importlib.util.spec_from_file_location("test_utils", test_utils_path)
test_utils = importlib.util.module_from_spec(spec)
spec.loader.exec_module(test_utils)


_PROCESS_GROUP_CLEANUP_GRACE_SECONDS = 5.0


class _RunnerInfrastructureError(RuntimeError):
    """The runner cannot safely manage its owned child process."""


class _RunnerSignalCoordinator:
    def __init__(self):
        self.previous_handlers = None
        self.cancellation = None
        self.process = None
        self.group_absent = True
        self.installed = 0
    def _record_cancellation(self, signum, _frame):
        self.cancellation = self.cancellation or signum
    def __enter__(self):
        self.previous_handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        try:
            signal.signal(signal.SIGINT, self._record_cancellation)
            self.installed = 1
            signal.signal(signal.SIGTERM, self._record_cancellation)
            self.installed = 2
        except BaseException as exc:
            if self.installed:
                try:
                    signal.signal(signal.SIGINT, self.previous_handlers[0])
                except BaseException as restore_exc:
                    raise _RunnerInfrastructureError("Failed to restore SIGINT") from restore_exc
            self.installed = 0
            raise _RunnerInfrastructureError("Failed to install runner signal handlers") from exc
        return self

    def claim(self, process):
        if self.process is not None:
            raise _RunnerInfrastructureError("Runner already owns a child process group")
        self.process = process
        self.group_absent = False
    def release(self):
        if not self.group_absent or self.process is None or self.process.returncode is None:
            raise _RunnerInfrastructureError("Child group is absent but leader is not reaped")
        self.process = None
    def cancellation_exception(self):
        exceptions = {signal.SIGINT: KeyboardInterrupt, signal.SIGTERM: lambda: SystemExit(143)}
        factory = exceptions.get(self.cancellation)
        return factory() if factory else None
    def raise_if_cancelled(self):
        cancellation = self.cancellation_exception()
        if cancellation is not None:
            raise cancellation

    def __exit__(self, _exc_type, pending, _traceback):
        if not self.group_absent or self.process is not None:
            if pending is None:
                raise _RunnerInfrastructureError("Owned child cleanup remains incomplete")
            return False
        restoration_error = None
        for installed, sig, previous in (
            (2, signal.SIGTERM, self.previous_handlers[1]),
            (1, signal.SIGINT, self.previous_handlers[0]),
        ):
            if self.installed < installed:
                continue
            try:
                signal.signal(sig, previous)
            except BaseException as exc:
                restoration_error = restoration_error or exc
        self.installed = 0
        cancellation = self.cancellation_exception()
        if isinstance(pending, _RunnerInfrastructureError):
            return False
        if restoration_error:
            message = "Failed to restore signal handlers: %s" % restoration_error
            raise _RunnerInfrastructureError(message) from (cancellation or pending)
        if isinstance(pending, (KeyboardInterrupt, SystemExit)):
            return False
        if cancellation is not None:
            raise cancellation from pending
        return False


def _probe_owned_group_absence(coordinator):
    if coordinator.group_absent:
        return True
    try:
        os.killpg(coordinator.process.pid, 0)
    except OSError as exc:
        if isinstance(exc, ProcessLookupError) or exc.errno == errno.ESRCH:
            coordinator.group_absent = True
            return True
        raise _RunnerInfrastructureError("Failed to probe child process group") from exc
    return False
def _cleanup_owned_process(coordinator):
    process = coordinator.process
    try:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if coordinator.group_absent:
                break
            try:
                os.killpg(process.pid, sig)
            except OSError as exc:
                if isinstance(exc, ProcessLookupError) or exc.errno == errno.ESRCH:
                    coordinator.group_absent = True
                    break
                raise
            deadline = time.monotonic() + _PROCESS_GROUP_CLEANUP_GRACE_SECONDS
            while not coordinator.group_absent:
                process.poll()
                if _probe_owned_group_absence(coordinator):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.05, remaining))
        if not coordinator.group_absent:
            raise _RunnerInfrastructureError("Child group %s survived SIGKILL" % process.pid)
        return process.communicate()
    except BaseException as exc:
        message = "Failed to clean up child group %s: %s" % (process.pid, exc)
        raise _RunnerInfrastructureError(message) from exc
def _communicate_owned_process(coordinator, timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    while True:
        if coordinator.cancellation:
            return None
        remaining = max(0.0, deadline - time.monotonic())
        try:
            output = coordinator.process.communicate(timeout=min(0.1, remaining))
            return None if coordinator.cancellation is not None else output
        except subprocess.TimeoutExpired:
            if coordinator.cancellation:
                return None
            if time.monotonic() >= deadline:
                raise


class Colors:
    """ANSI color codes for terminal output."""

    GREEN = "\033[92m"
    RED = "\033[91m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    RESET = "\033[0m"
    BOLD = "\033[1m"


def print_colored(message: str, color: str = Colors.RESET):
    """Print colored message to console.

    Args:
        message: Text to print.
        color: ANSI color code. Defaults to reset.
    """
    print(f"{color}{message}{Colors.RESET}")


def merge_success_detection_config(test_config: Dict, suite_config: Optional[Dict]) -> Dict:
    """Return test config with suite-level success detection overrides applied."""
    if not suite_config or "success_detection" not in suite_config:
        return test_config

    suite_success = suite_config.get("success_detection")
    if not isinstance(suite_success, dict):
        raise ValueError("Suite success_detection must be a mapping")

    merged_config = dict(test_config)
    merged_success = dict(test_config.get("success_detection", {}))
    merged_success.update(suite_success)
    merged_config["success_detection"] = merged_success
    return merged_config


def load_test_config(config_path: str) -> Dict:
    """Load test configuration from JSON file.

    Args:
        config_path: Path to test_config.json

    Returns:
        Configuration dictionary
    """
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)
    retired = {"base_image_rebuild_frequency", "use_cache", "rebuild_base_images"}
    locations = [("root", config)] + [
        ("suite %s" % name, suite) for name, suite in config.get("test_suites", {}).items()
    ]
    for location, values in locations:
        obsolete = retired.intersection(values)
        if obsolete:
            raise ValueError("%s: retired cache option(s) %s; QEMU owns authoritative "
                             "host-local cache validation and rebuild decisions" %
                             (location, ", ".join(sorted(obsolete))))
    return config


def validate_suite_prerequisites(suite_name: str, suite_config: Dict) -> List[str]:
    """Return missing host commands required by a suite preflight."""
    prerequisites = suite_config.get("prerequisites", {})
    if not prerequisites:
        return []
    if not isinstance(prerequisites, dict):
        raise ValueError("Suite '%s' prerequisites must be a mapping" % (suite_name))

    commands = prerequisites.get("commands", [])
    if not isinstance(commands, list) or any(
        not isinstance(command, str) or not command.strip() for command in commands
    ):
        raise ValueError("Suite '%s' prerequisites.commands must be a list of strings" % (suite_name))

    missing = []
    for command in commands:
        if shutil.which(command) is None:
            missing.append(command)
    return missing


def validate_suite_prerequisite_checks(suite_name: str, suite_config: Dict) -> List[str]:
    """Run active suite prerequisite checks and return human-readable failures."""
    prerequisites = suite_config.get("prerequisites", {})
    if not prerequisites:
        return []
    if not isinstance(prerequisites, dict):
        raise ValueError("Suite '%s' prerequisites must be a mapping" % (suite_name))

    checks = prerequisites.get("checks", [])
    if checks is None:
        checks = []
    if not isinstance(checks, list):
        raise ValueError("Suite '%s' prerequisites.checks must be a list" % (suite_name))

    failures = []
    for index, check in enumerate(checks):
        prefix = "Suite '%s' prerequisites.checks[%s]" % (suite_name, index)
        if not isinstance(check, dict):
            raise ValueError("%s must be a mapping" % (prefix,))

        name = check.get("name")
        command = check.get("command")
        skip_when_env = check.get("skip_when_env")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("%s.name must be a non-empty string" % (prefix,))
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(part, str) or not part.strip() for part in command)
        ):
            raise ValueError("%s.command must be a non-empty list of strings" % (prefix,))
        if skip_when_env is not None and (
            not isinstance(skip_when_env, list)
            or any(not isinstance(name, str) or not name.strip() for name in skip_when_env)
        ):
            raise ValueError("%s.skip_when_env must be a list of non-empty strings" % (prefix,))
        if skip_when_env and any(os.environ.get(name) for name in skip_when_env):
            continue

        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures.append("%s: %s" % (name.strip(), exc))
            continue

        if result.returncode != 0:
            reason = _prerequisite_check_failure_reason(result)
            failures.append("%s: %s" % (name.strip(), reason))

    return failures


def _prerequisite_check_failure_reason(result: subprocess.CompletedProcess) -> str:
    """Return the most actionable one-line reason from a failed prerequisite check."""
    stdout_lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    stderr_lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]

    for line in stdout_lines + stderr_lines:
        if line.startswith(("MISSING ", "ERROR ", "FAILED ", "FAIL ")):
            return line

    detail = stderr_lines or stdout_lines
    if detail:
        return detail[0]
    return "exit code %s" % (result.returncode,)


def suite_prerequisite_summary(suite_name: str, suite_config: Dict) -> Optional[str]:
    """Return a short human-facing suite prerequisite summary when configured."""
    prerequisites = suite_config.get("prerequisites", {})
    if not isinstance(prerequisites, dict):
        return None

    summary = prerequisites.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    if prerequisites.get("commands"):
        return "Requires host commands: %s" % (", ".join(prerequisites["commands"]))
    return None


def print_suite_catalog(test_config: Dict):
    """Print configured suites and their declared prerequisites."""
    suites = test_config.get("test_suites", {})
    print_colored("Configured test suites:", Colors.BOLD)
    for suite_name in sorted(suites.keys()):
        suite_config = suites[suite_name]
        directories = suite_config.get("directories", [])
        summary = suite_prerequisite_summary(suite_name, suite_config)
        print_colored("- %s" % (suite_name), Colors.BLUE)
        print("  directories: %s" % (", ".join(directories) if directories else "<none>"))
        if summary:
            print("  prerequisites: %s" % (summary))


def check_suite_prerequisites(selected_suites: Dict[str, Dict]) -> int:
    """Validate suite prerequisites and print a short report.

    Returns:
        int: process exit code (0 when all selected suites are runnable).
    """
    overall_ok = True
    for suite_name in sorted(selected_suites.keys()):
        suite_config = selected_suites[suite_name]
        summary = suite_prerequisite_summary(suite_name, suite_config)
        if summary:
            print_colored("Suite '%s': %s" % (suite_name, summary), Colors.BLUE)
        try:
            missing_commands = validate_suite_prerequisites(suite_name, suite_config)
            failed_checks = validate_suite_prerequisite_checks(suite_name, suite_config)
        except ValueError as exc:
            print_colored("Error: %s" % (exc), Colors.RED)
            overall_ok = False
            continue

        if missing_commands:
            print_colored(
                "Missing required host command(s): %s" % (", ".join(missing_commands)),
                Colors.RED,
            )
            overall_ok = False
        if failed_checks:
            print_colored(
                "Failed prerequisite check(s): %s" % ("; ".join(failed_checks),),
                Colors.RED,
            )
            overall_ok = False
        if not missing_commands and not failed_checks:
            print_colored("Prerequisites satisfied", Colors.GREEN)

    return 0 if overall_ok else 1


def resolve_results_dir(base_path_override: Optional[str] = None) -> str:
    """Resolve the directory used for saved test-result summaries and artifacts."""
    env_override = os.environ.get("CONTINUUM_TEST_RESULTS_DIR")
    if env_override:
        return os.path.expanduser(env_override)
    if base_path_override:
        return os.path.join(os.path.expanduser(base_path_override), ".continuum", "test_results")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(os.path.dirname(script_dir))
    return os.path.join(project_root, "logs", "test_results")


def run_single_test(*args, **kwargs) -> Dict:
    """Run one test with a coordinator scoped to this direct invocation."""
    with _RunnerSignalCoordinator() as coordinator:
        return _run_single_test(*args, coordinator=coordinator, **kwargs)


def _run_single_test(
    config_path: str,
    test_config: Dict,
    base_path_override: Optional[str] = None,
    middle_ip_override: Optional[int] = None,
    middle_ip_base_override: Optional[int] = None,
    external_physical_machines_override: Optional[str] = None,
    delete_on_exit: bool = False,
    timeout_minutes: int = 30,
    coordinator=None,
    manifest=None,
    predecessor_state_sha256=None,
) -> Dict:
    """Run one test using the runner's active signal coordinator.

    Args:
        config_path: Path to test config file
        test_config: Test configuration dictionary
        base_path_override: Optional base_path override
        middle_ip_override: Optional middleIP override
        middle_ip_base_override: Optional middleIP_base override
        external_physical_machines_override: Optional external_physical_machines override
        timeout_minutes: Test timeout in minutes

    Returns:
        Test result dictionary
    """
    start_time = time.time()
    result = {
        "config_path": config_path,
        "start_time": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(start_time)),
        "success": False,
        "error": None,
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "execution_time": 0,
        "base_images_rebuilt": [],
        "parameter_overrides": {},
        "timed_out": False,
    }
    canonical = None
    admission_path = os.environ.get('CONTINUUM_PILOT_ADMISSION')
    execution_path = config_path

    # Parse config to get base images
    try:
        if any(name in os.environ for name in (
            'CONTINUUM_PILOT_RUN_ID', 'CONTINUUM_PILOT_EXPECTED_LOCK_SHA256',
            'CONTINUUM_PILOT_EXPECTED_STATE_SHA256',
        )):
            raise ValueError('runner owns its child invocation handoff; remove inherited sidebands')
        mapping = test_utils.canonical_case_mapping(config_path, manifest)
        if test_utils.is_operational_case(config_path) and mapping is None:
            raise ValueError('operational public cases require explicit --manifest admissions')
        if mapping is not None:
            if admission_path is not None:
                raise ValueError('use per-entry manifest admission or environment admission, not both')
            execution_path, admission_path = mapping['experiment'], mapping['admission']
            result['case_binding'] = mapping
        if admission_path is not None:
            legacy_checks = ('require_network_validation_results', 'required_stdout_markers',
                             'required_stdout_metric_tables', 'required_benchmark_metric_artifacts')
            if any(test_config.get('success_detection', {}).get(key) for key in legacy_checks):
                raise ValueError('canonical runner requires migrated evidence criteria')
            canonical = test_utils.prepare_canonical_case(
                execution_path, admission_path, uuid4().hex, base_path=base_path_override,
                middle_ip=middle_ip_override, middle_ip_base=middle_ip_base_override,
                external_physical_machines=external_physical_machines_override,
                delete_on_exit=delete_on_exit)
            if (canonical['prepared'].experiment.run.required_prior_phase is not None
                and predecessor_state_sha256 is not None):
                if canonical.get('expected_state_sha256') != predecessor_state_sha256:
                    raise ValueError('live retained state differs from preceding immutable leg')
            canonical['success_detection'] = test_config.get('success_detection', {})
            if canonical['prepared'].plan.targets == ('infrastructure',):
                criteria = test_config.get('success_detection', {}).get('infra_only_override', {})
                if not isinstance(criteria, dict) or any(criteria.get(key) for key in legacy_checks):
                    raise ValueError('canonical infra-only runner requires migrated evidence criteria')
            config = {}
            result.update(execution_contract='canonical-v2', run_id=canonical['run_id'],
                          lock_sha256=canonical['lock_sha256'],
                          invocation_directory=str(canonical['admission'].evidence_root
                                                   /canonical['run_id']))
        else:
            config = test_utils.parse_config_simple(config_path, validate_run_keys=True)
        result["parameter_overrides"] = {
            "base_path": base_path_override,
            "middleIP": middle_ip_override,
            "middleIP_base": middle_ip_base_override,
            "external_physical_machines": external_physical_machines_override,
        }
        if delete_on_exit:
            result["parameter_overrides"]["delete_on_exit"] = True
    except Exception as e:
        result["error"] = f"Failed to parse config: {e}"
        result["execution_time"] = time.time() - start_time
        result["failure_class"] = test_utils.classify_test_failure(result)
        return result

    # Create temporary config with overrides if needed
    temp_config_path = execution_path
    temp_file_created = False
    if canonical is None and (
        base_path_override
        or middle_ip_override is not None
        or middle_ip_base_override is not None
        or external_physical_machines_override is not None
        or delete_on_exit
    ):
        try:
            temp_config_path = test_utils.override_config_parameters(
                config_path,
                base_path=base_path_override,
                middle_ip=middle_ip_override,
                middle_ip_base=middle_ip_base_override,
                external_physical_machines=external_physical_machines_override,
                delete_on_exit=delete_on_exit,
            )
            temp_file_created = True
        except Exception as e:
            result["error"] = f"Failed to create temp config: {e}"
            result["execution_time"] = time.time() - start_time
            result["failure_class"] = test_utils.classify_test_failure(result)
            return result

    # Run continuum.py
    try:
        if temp_file_created:
            try:
                config = test_utils.parse_config_simple(
                    temp_config_path, validate_run_keys=True
                )
            except Exception as e:
                result["error"] = f"Failed to parse overridden config: {e}"
                result["execution_time"] = time.time() - start_time
                result["failure_class"] = test_utils.classify_test_failure(result)
                return result

        # Get the continuum.py path (assume we're in project root)
        # Go up from scripts/test/run_tests.py to project root
        script_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.dirname(os.path.dirname(script_dir))
        continuum_script = os.path.join(project_root, "continuum.py")

        cmd = [sys.executable, continuum_script, temp_config_path]
        child_environment = {}
        if canonical is not None:
            child_environment['env'] = {
                **os.environ, 'CONTINUUM_PILOT_ADMISSION': admission_path,
                'CONTINUUM_PILOT_RUN_ID': canonical['run_id'],
                'CONTINUUM_PILOT_EXPECTED_LOCK_SHA256': canonical['lock_sha256'],
            }
            if (canonical['prepared'].experiment.run.required_prior_phase is not None
                and 'expected_state_sha256' in canonical):
                child_environment['env']['CONTINUUM_PILOT_EXPECTED_STATE_SHA256'] = (
                    canonical['expected_state_sha256'])
                result['predecessor_state_sha256'] = canonical['expected_state_sha256']
        coordinator.raise_if_cancelled()
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=project_root,
                start_new_session=True,
                **child_environment,
            )
        except BaseException as exc:
            if coordinator.cancellation:
                raise coordinator.cancellation_exception() from exc
            raise

        coordinator.claim(process)
        timed_out = False
        try:
            output = _communicate_owned_process(coordinator, timeout_minutes * 60)
        except subprocess.TimeoutExpired:
            timed_out = True
            output = _cleanup_owned_process(coordinator)
        except BaseException as exc:
            try:
                _cleanup_owned_process(coordinator)
                coordinator.release()
            except _RunnerInfrastructureError as cleanup_error:
                raise cleanup_error from exc
            raise

        if output is None:
            output = _cleanup_owned_process(coordinator)
        elif not _probe_owned_group_absence(coordinator):
            _cleanup_owned_process(coordinator)

        coordinator.release()
        coordinator.raise_if_cancelled()

        stdout, stderr = output
        if timed_out:
            result["exit_code"] = -1
            result["stdout"] = stdout.decode("utf-8", errors="replace") if stdout else ""
            result["stderr"] = stderr.decode("utf-8", errors="replace") if stderr else ""
            result["timed_out"] = True
            result["error"] = f"Test timed out after {timeout_minutes} minutes"
        else:
            result["exit_code"] = process.returncode
            result["stdout"] = stdout.decode("utf-8", errors="replace")
            result["stderr"] = stderr.decode("utf-8", errors="replace")

    except (_RunnerInfrastructureError, KeyboardInterrupt, SystemExit):
        raise
    except Exception as e:
        result["error"] = f"Failed to execute test: {e}"
        result["execution_time"] = time.time() - start_time
        result["failure_class"] = test_utils.classify_test_failure(result)
        return result
    finally:
        # Clean up temporary config file
        if temp_file_created and os.path.exists(temp_config_path):
            try:
                os.remove(temp_config_path)
            except Exception:
                pass

    if result.get("timed_out"):
        result["success"] = False
        result["success_reason"] = result["error"]
        result["execution_time"] = time.time() - start_time
        result["failure_class"] = test_utils.classify_test_failure(result)
        return result

    # Detect success
    if canonical is not None:
        success, reason, binding = test_utils.detect_canonical_success(
            result['stdout'], result['stderr'], result['exit_code'], canonical)
        result.update(binding)
    else:
        success_config = test_config.get("success_detection", {})
        success, reason = test_utils.detect_success(
            result["stdout"], result["stderr"], result["exit_code"], config, success_config,
        )

    result["success"] = success
    result["success_reason"] = reason
    result["execution_time"] = time.time() - start_time
    result["failure_class"] = test_utils.classify_test_failure(result)

    return result


def run_tests(*args, **kwargs) -> List[Dict]:
    """Run all selected tests under one runner-scoped signal coordinator."""
    with _RunnerSignalCoordinator() as coordinator:
        return _run_tests(*args, coordinator=coordinator, **kwargs)


def _run_tests(
    config_files: List[str],
    test_config: Dict,
    base_path_override: Optional[str] = None,
    middle_ip_override: Optional[int] = None,
    middle_ip_base_override: Optional[int] = None,
    external_physical_machines_override: Optional[str] = None,
    delete_on_exit: bool = False,
    stop_on_failure: bool = False,
    coordinator=None,
    manifest=None,
) -> List[Dict]:
    """Run multiple test configurations.

    Args:
        config_files: List of config file paths to test
        test_config: Test configuration dictionary
        base_path_override: Optional base_path override
        middle_ip_override: Optional middleIP override
        middle_ip_base_override: Optional middleIP_base override
        external_physical_machines_override: Optional external_physical_machines override
        stop_on_failure: Stop on first failure

    Returns:
        List of test result dictionaries
    """
    results = []
    canonical = ('CONTINUUM_PILOT_ADMISSION' in os.environ
                 or bool(manifest and manifest.get('admissions')))
    if 'CONTINUUM_PILOT_ADMISSION' in os.environ and len(config_files) != 1:
        raise ValueError('multiple cases require explicit per-entry manifest admissions')
    timeout_minutes = test_config.get("test_timeout_minutes", 30)
    if manifest and manifest.get('admissions'):
        # Check every selection/copy before the first child can retain guests.
        test_utils.validate_canonical_admissions(config_files, manifest)
    predecessor_state_sha256 = None

    print_colored(f"\n{'='*80}", Colors.BOLD)
    print_colored(f"Running {len(config_files)} test(s)", Colors.BOLD)
    print_colored(f"{'='*80}\n", Colors.BOLD)

    for i, config_path in enumerate(config_files, 1):
        coordinator.raise_if_cancelled()
        print_colored(f"[{i}/{len(config_files)}] Testing: {config_path}", Colors.BLUE)

        # Parse only for host selection. QEMU owns validation of each host/profile cache.
        config = {}
        if not canonical:
            try:
                config = test_utils.parse_config_simple(config_path)
            except Exception as e:
                print_colored(f"  Warning: Could not parse config: {e}", Colors.YELLOW)

        # Determine if external physical machine is needed
        external_machines_override = external_physical_machines_override
        if external_machines_override is None and not canonical:
            # Check if config already has external_physical_machines set
            existing_external = config.get("infrastructure", {}).get("external_physical_machines")
            # Only auto-detect if not already set (or set to empty/None)
            if not existing_external:
                # Auto-detect if external machine is needed
                try:
                    physical_machine_cores = test_config.get("physical_machine_cores", 20)
                    if test_utils.should_use_external_machine(config, physical_machine_cores):
                        external_machine = test_config.get(
                            "external_physical_machine", "matthijs@node3"
                        )
                        external_machines_override = external_machine
                        total_cores = test_utils.calculate_total_cores(config)
                        print_colored(
                            f"  Auto-detected need for external machine: {total_cores} cores > {physical_machine_cores} cores",
                            Colors.YELLOW,
                        )
                except Exception as e:
                    print_colored(
                        f"  Warning: Could not determine external machine need: {e}", Colors.YELLOW
                    )

        # Run the test
        result = _run_single_test(
            config_path,
            test_config,
            base_path_override=base_path_override,
            middle_ip_override=middle_ip_override,
            middle_ip_base_override=middle_ip_base_override,
            external_physical_machines_override=external_machines_override,
            delete_on_exit=delete_on_exit,
            timeout_minutes=timeout_minutes,
            coordinator=coordinator,
            manifest=manifest,
            predecessor_state_sha256=predecessor_state_sha256,
        )

        # Historical artifact field: the runner no longer deletes or rebuilds cache files.
        result["base_images_rebuilt"] = []
        if result.get('success') and result.get('deployment_state'):
            predecessor_state_sha256 = result['deployment_state']['sha256']
        results.append(result)

        # Print result
        if result["success"]:
            print_colored(
                f"  ✓ PASSED ({result['execution_time']:.1f}s) - {result['success_reason']}",
                Colors.GREEN,
            )
        else:
            print(result)
            error_msg = result.get("error") or result.get("success_reason", "Unknown error")
            failure_class = result.get("failure_class", "runtime_failure")
            print_colored(
                f"  ✗ FAILED ({result['execution_time']:.1f}s) [{failure_class}] - {error_msg}",
                Colors.RED,
            )
            if result.get("stderr"):
                # Print first few lines of stderr
                stderr_lines = result["stderr"].split("\n")[:3]
                for line in stderr_lines:
                    if line.strip():
                        print_colored(f"    {line}", Colors.RED)

        # Stop on failure if requested
        if not result["success"] and (stop_on_failure or canonical):
            print_colored("\nStopping on first failure (--stop-on-failure)", Colors.YELLOW)
            break

        print()  # Blank line between tests

    return results


def print_summary(results: List[Dict]):
    """Print test execution summary.

    Args:
        results: List of test result dictionaries.
    """
    total = len(results)
    passed = sum(1 for r in results if r.get("success", False))
    failed = total - passed
    total_time = sum(r.get("execution_time", 0) for r in results)

    print_colored(f"\n{'='*80}", Colors.BOLD)
    print_colored("Test Summary", Colors.BOLD)
    print_colored(f"{'='*80}", Colors.BOLD)
    print(f"Total tests: {total}")
    print_colored(f"Passed: {passed}", Colors.GREEN)
    print_colored(f"Failed: {failed}", Colors.RED)
    print(f"Total time: {total_time:.1f}s ({total_time/60:.1f} minutes)")

    if failed > 0:
        print_colored("\nFailed tests:", Colors.RED)
        for result in results:
            if not result.get("success", False):
                error = result.get("error") or result.get("success_reason", "Unknown")
                failure_class = result.get("failure_class", "runtime_failure")
                print_colored(
                    f"  - {result['config_path']} [{failure_class}]: {error}",
                    Colors.RED,
                )

        failure_counts = {}
        for result in results:
            failure_class = result.get("failure_class")
            if failure_class:
                failure_counts[failure_class] = failure_counts.get(failure_class, 0) + 1
        if failure_counts:
            print_colored("\nFailure classes:", Colors.YELLOW)
            for failure_class in sorted(failure_counts.keys()):
                print_colored(
                    f"  - {failure_class}: {failure_counts[failure_class]}",
                    Colors.YELLOW,
                )

    print()


def main():
    """Main entry point for test runner."""
    parser = argparse.ArgumentParser(
        description="Run end-to-end tests for Continuum framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "--suite",
        help="Test suite to run (resolved from the loaded test config)",
    )
    parser.add_argument(
        "--list-suites",
        action="store_true",
        help="List configured suites and their prerequisite summaries",
    )
    parser.add_argument(
        "--check-prereqs",
        action="store_true",
        help="Validate suite prerequisites without discovering or running tests",
    )
    parser.add_argument(
        "--config",
        help="Single config file to test",
    )
    parser.add_argument(
        "--provider",
        choices=["qemu", "gcp", "aws"],
        help="Filter tests by provider",
    )
    parser.add_argument(
        "--manifest",
        help="Path to test manifest JSON file",
    )
    parser.add_argument(
        "--base-path",
        help="Override base_path for all tests",
    )
    parser.add_argument(
        "--delete-on-exit", action="store_true",
        help="Request and verify QEMU teardown for one --config with an explicit --base-path",
    )
    parser.add_argument(
        "--middle-ip",
        type=int,
        help="Override middleIP for all tests",
    )
    parser.add_argument(
        "--middle-ip-base",
        type=int,
        help="Override middleIP_base for all tests",
    )
    parser.add_argument(
        "--external-physical-machines",
        help="Override external_physical_machines for all tests",
    )
    parser.add_argument(
        "--stop-on-failure",
        action="store_true",
        default=None,
        help="Stop on first test failure",
    )
    parser.add_argument(
        "--test-config",
        default="scripts/test/test_config.json",
        help="Path to test configuration file (default: scripts/test/test_config.json)",
    )

    args = parser.parse_args()
    if 'CONTINUUM_PILOT_ADMISSION' in os.environ and (not args.config or args.suite):
        parser.error('environment admission requires one --config; suites use --manifest')
    if args.delete_on_exit and (not args.config or not args.base_path or args.suite):
        parser.error("--delete-on-exit requires one --config and an explicit --base-path")

    # Resolve test config path relative to project root if needed
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(os.path.dirname(script_dir))

    if not os.path.isabs(args.test_config):
        # Relative path - try relative to project root first
        test_config_path = os.path.join(project_root, args.test_config)
        if not os.path.exists(test_config_path):
            # Try relative to current directory
            test_config_path = args.test_config
    else:
        test_config_path = args.test_config

    # Load test configuration
    if not os.path.exists(test_config_path):
        print_colored(f"Error: Test config file not found: {test_config_path}", Colors.RED)
        sys.exit(1)

    try:
        test_config = load_test_config(test_config_path)
    except ValueError as exc:
        print_colored("Error: %s" % exc, Colors.RED)
        sys.exit(1)
    available_suites = list(test_config.get("test_suites", {}).keys())
    if not available_suites:
        print_colored("Error: No test suites defined in test config", Colors.RED)
        sys.exit(1)

    if args.suite and args.suite not in available_suites:
        print_colored(
            "Error: Unknown test suite '%s'. Available suites: %s"
            % (args.suite, ", ".join(sorted(available_suites))),
            Colors.RED,
        )
        sys.exit(1)

    if args.list_suites:
        print_suite_catalog(test_config)
        sys.exit(0)

    if args.check_prereqs:
        if args.suite:
            selected_suites = {args.suite: test_config["test_suites"][args.suite]}
        else:
            selected_suites = test_config["test_suites"]
        sys.exit(check_suite_prerequisites(selected_suites))

    stop_on_failure = test_config.get("stop_on_failure", False)

    # Determine which config files to test
    manifest = None
    if args.manifest:
        try:
            manifest_path = Path(args.manifest)
            if not manifest_path.is_absolute() and not manifest_path.exists():
                manifest_path = Path(project_root) / manifest_path
            manifest = test_utils.load_test_manifest(str(manifest_path))
        except (OSError, ValueError) as exc:
            parser.error('invalid explicit manifest: '+str(exc))
    selected_suite_config = None
    if args.config:
        # Single config file
        if not os.path.exists(args.config):
            print_colored(f"Error: Config file not found: {args.config}", Colors.RED)
            sys.exit(1)
        config_files = [args.config]
    else:
        # Use test suite or discover all
        suite_name = args.suite or ("smoke" if "smoke" in test_config["test_suites"] else None)
        if suite_name is None:
            suite_name = available_suites[0]

        suite_config = test_config["test_suites"][suite_name]
        selected_suite_config = suite_config
        try:
            missing_commands = validate_suite_prerequisites(suite_name, suite_config)
            failed_checks = validate_suite_prerequisite_checks(suite_name, suite_config)
        except ValueError as exc:
            print_colored("Error: %s" % (exc), Colors.RED)
            sys.exit(1)
        if missing_commands or failed_checks:
            summary = suite_prerequisite_summary(suite_name, suite_config)
            if summary:
                print_colored(
                    "Suite '%s' prerequisites: %s" % (suite_name, summary),
                    Colors.YELLOW,
                )
            if missing_commands:
                print_colored(
                    "Error: Missing required host command(s) for suite '%s': %s"
                    % (suite_name, ", ".join(missing_commands)),
                    Colors.RED,
                )
            if failed_checks:
                print_colored(
                    "Error: Failed prerequisite check(s) for suite '%s': %s"
                    % (suite_name, "; ".join(failed_checks)),
                    Colors.RED,
                )
            sys.exit(1)

        directories = suite_config["directories"]
        stop_on_failure = suite_config.get("stop_on_failure", stop_on_failure)

        exclude_patterns = test_config.get("exclude_patterns", [])

        # Load manifest if provided

        # Discover config files
        try:
            config_files = test_utils.discover_config_files(
                directories,
                exclude_patterns,
                manifest=manifest,
                provider=args.provider,
            )
        except Exception as e:
            print_colored(f"Error discovering config files: {e}", Colors.RED)
            sys.exit(1)

        if not config_files:
            print_colored("No config files found matching criteria", Colors.YELLOW)
            print_colored(f"Searched in: {', '.join(directories)}", Colors.YELLOW)
            if manifest:
                print_colored(f"Using manifest: {args.manifest}", Colors.YELLOW)
            sys.exit(0)

    # Override with command-line flags (applies to both single config and test suites)
    if args.stop_on_failure is not None:
        stop_on_failure = args.stop_on_failure

    try:
        run_test_config = merge_success_detection_config(test_config, selected_suite_config)
    except ValueError as exc:
        print_colored("Error: %s" % (exc), Colors.RED)
        sys.exit(1)

    # Run tests
    results = run_tests(
        config_files,
        run_test_config,
        base_path_override=args.base_path,
        middle_ip_override=args.middle_ip,
        middle_ip_base_override=args.middle_ip_base,
        external_physical_machines_override=args.external_physical_machines,
        delete_on_exit=args.delete_on_exit,
        stop_on_failure=stop_on_failure,
        manifest=manifest,
    )

    # Print summary
    print_summary(results)

    # Save results
    results_dir = resolve_results_dir(base_path_override=args.base_path)
    results_file = test_utils.save_test_results(results, results_dir)
    print_colored(f"Results saved to: {results_file}", Colors.BLUE)

    # Exit with appropriate code
    failed_count = sum(1 for r in results if not r.get("success", False))
    sys.exit(1 if failed_count > 0 else 0)


if __name__ == "__main__":
    main()
