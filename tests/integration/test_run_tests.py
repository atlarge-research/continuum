"""Regression tests for the end-to-end test runner CLI."""

import importlib.util
from contextlib import redirect_stdout
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.unit import test_pilot_execution as pilot_fixture


def _load_run_tests_module():
    module_path = Path(__file__).resolve().parents[2] / "scripts/test/run_tests.py"
    spec = importlib.util.spec_from_file_location("continuum_run_tests", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run_tests_module = _load_run_tests_module()


def _wait_for_path(path, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for %s" % path)


def _spawn_process_tree(directory, ignore_grandchild_sigterm=False):
    ready_path = directory / "grandchild-ready"
    release_path = directory / "release-grandchild"
    sentinel_path = directory / "delayed-sentinel"
    grandchild_code = """
import signal
import sys
import time
from pathlib import Path

ready_path = Path(sys.argv[1])
release_path = Path(sys.argv[2])
sentinel_path = Path(sys.argv[3])
if sys.argv[4] == "ignore-term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready_path.write_text("ready", encoding="utf-8")
while not release_path.exists():
    time.sleep(0.01)
sentinel_path.write_text("survived", encoding="utf-8")
"""
    child_code = """
import subprocess
import sys
import time

subprocess.Popen(
    [sys.executable, "-u", "-c", %r, *sys.argv[1:]],
)
print("child-output", flush=True)
print("child-error", file=sys.stderr, flush=True)
while True:
    time.sleep(1)
""" % grandchild_code
    parent_code = """
import subprocess
import sys
import time

subprocess.Popen(
    [sys.executable, "-u", "-c", %r, *sys.argv[1:]],
)
print("parent-output", flush=True)
while True:
    time.sleep(1)
""" % child_code
    process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            parent_code,
            str(ready_path),
            str(release_path),
            str(sentinel_path),
            "ignore-term" if ignore_grandchild_sigterm else "handle-term",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _wait_for_path(ready_path)
    except BaseException:
        coordinator = run_tests_module._RunnerSignalCoordinator()
        coordinator.claim(process)
        _emergency_cleanup(process, coordinator)
        raise
    return process, release_path, sentinel_path


def _emergency_cleanup(process, coordinator):
    """Test-only cleanup, gated against a confirmed-stale process group."""
    if coordinator.group_absent:
        return
    try:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            coordinator.group_absent = True
        process.communicate(timeout=2)
    except BaseException as exc:
        raise run_tests_module._RunnerInfrastructureError("Emergency cleanup failed") from exc


class _SignalingProcess:
    def __init__(self, process, signum):
        self._process = process
        self._signum = signum
        self._signaled = False

    @property
    def pid(self):
        return self._process.pid

    @property
    def returncode(self):
        return self._process.returncode

    def poll(self):
        return self._process.poll()

    def communicate(self, *args, **kwargs):
        if not self._signaled:
            self._signaled = True
            os.kill(os.getpid(), self._signum)
        return self._process.communicate(*args, **kwargs)


def _basic_config():
    return {
        "infrastructure": {"base_path": "/tmp", "infra_only": False},
        "benchmark": {"resource_manager_only": False},
    }


def _mock_process(returncode=0, stdout=b"output\n", stderr=b""):
    process = mock.Mock(pid=424242)
    process.returncode = returncode
    process.poll.return_value = returncode
    process.communicate.return_value = (stdout, stderr)
    return process


def _run_with_process(process, detection=(True, "ok"), **kwargs):
    with (
        mock.patch.object(run_tests_module.test_utils, "parse_config_simple", return_value=_basic_config()),
        mock.patch.object(run_tests_module.test_utils, "detect_success", return_value=detection),
        mock.patch.object(run_tests_module.subprocess, "Popen", return_value=process) as popen,
        mock.patch.object(run_tests_module.os, "killpg", side_effect=ProcessLookupError),
    ):
        result = run_tests_module.run_single_test("config.yaml", {}, **kwargs)
    return result, popen


def _process_context(*_args, **_kwargs):
    """Process-lifecycle tests isolate parsing and result semantics at their boundary."""
    return {'prepared': SimpleNamespace(plan=SimpleNamespace(targets=('software',)),
                experiment=SimpleNamespace(run=SimpleNamespace(required_prior_phase=None))),
            'invocation': SimpleNamespace(evidence_root=Path('/tmp/process-test-results')),
            'run_id': 'a0000000000040008000000000000001', 'lock_sha256': 'sha256:'+'a'*64}


def _process_detection(stdout, stderr, code, _context):
    passed, reason = run_tests_module.test_utils.detect_success(stdout, stderr, code, {}, {})
    return passed, reason, {}


class RunTestsCliTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(run_tests_module.test_utils,
                                           'validate_canonical_admissions'))
        self.test_config_path = str(
            (Path(__file__).resolve().parents[2] / "scripts/test/test_config.json").resolve()
        )

    def test_retired_cache_cli_flags_are_rejected(self):
        runner = Path(__file__).resolve().parents[2] / "scripts/test/run_tests.py"
        for flag in ("--use-cache", "--rebuild-base-images"):
            with self.subTest(flag=flag):
                result = subprocess.run(
                    [sys.executable, str(runner), flag, "--list-suites"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("unrecognized arguments", result.stderr)

    def test_retired_cache_config_keys_fail_cleanly_at_root_and_suite(self):
        runner = Path(__file__).resolve().parents[2] / "scripts/test/run_tests.py"
        for key in ("base_image_rebuild_frequency", "use_cache", "rebuild_base_images"):
            for location in ("root", "suite"):
                with self.subTest(key=key, location=location), tempfile.TemporaryDirectory() as tempdir:
                    config = {"test_suites": {"smoke": {"directories": []}}}
                    target = config if location == "root" else config["test_suites"]["smoke"]
                    target[key] = False
                    path = Path(tempdir) / "config.json"
                    path.write_text(json.dumps(config), encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, str(runner), "--test-config", str(path), "--list-suites"],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(key, result.stdout)
                    self.assertIn("QEMU", result.stdout)
                    self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_runner_never_deletes_legacy_named_base_image(self):
        with tempfile.TemporaryDirectory() as tempdir:
            import getpass
            image = Path(tempdir) / ".continuum/images" / ("base0_" + getpass.getuser() + ".qcow2")
            image.parent.mkdir(parents=True)
            image.write_bytes(b"preserve")
            config = {"infrastructure": {"infra_only": True, "base_path": tempdir}}
            result = {"success": True, "execution_time": 0, "success_reason": "mocked VM boundary"}
            with mock.patch.object(run_tests_module.test_utils, "parse_config_simple", return_value=config):
                with mock.patch.object(run_tests_module, "_run_single_test", side_effect=lambda *a, **k: dict(result)):
                    results = run_tests_module.run_tests(
                        ["mock.yaml"] * 10, {}, external_physical_machines_override="",
                    )
            self.assertEqual(image.read_bytes(), b"preserve")
            self.assertTrue(all(item["base_images_rebuilt"] == [] for item in results))

    def test_kubecontrol_trace_suite_requires_full_metric_evidence(self):
        config = run_tests_module.load_test_config(self.test_config_path)
        suite = config["test_suites"]["qemu_kubecontrol_empty_trace_parity"]
        success_detection = suite["success_detection"]
        expected_columns = [
            "controller_read_workload (s)",
            "controller_unpacked_workload (s)",
            "scheduler_read_pod (s)",
            "kubelet_pod_received (s)",
            "kubelet_applied_sandbox (s)",
            "started_application (s)",
        ]

        stdout_table = success_detection["required_stdout_metric_tables"][0]
        artifact_table = success_detection["required_benchmark_metric_artifacts"][0]

        self.assertEqual(stdout_table["label"], "CLOUD OUTPUT")
        self.assertEqual(stdout_table["columns"], expected_columns)
        self.assertEqual(stdout_table["min_rows"], 1)
        self.assertEqual(artifact_table["label"], "CLOUD OUTPUT")
        self.assertEqual(artifact_table["columns"], expected_columns)
        self.assertEqual(artifact_table["numeric_columns"], expected_columns)
        self.assertEqual(artifact_table["min_rows"], 1)
        checks_by_name = {
            check["name"]: check["command"]
            for check in suite["prerequisites"]["checks"]
        }
        self.assertEqual(
            checks_by_name["Host helper interface"],
            ["sh", "scripts/test/setup_agent_host.sh", "verify"],
        )
        helper_check = next(
            check
            for check in suite["prerequisites"]["checks"]
            if check["name"] == "Host helper interface"
        )
        self.assertEqual(helper_check["skip_when_env"], ["CONTINUUM_SMOKE_BASE_ROOT"])
        self.assertIn("--check-only", checks_by_name["Local registry cache"])

    def test_kube_kata_empty_startup_suite_requires_kata_artifact_evidence(self):
        config = run_tests_module.load_test_config(self.test_config_path)
        suite = config["test_suites"]["qemu_kube_kata_empty_startup_parity"]
        success_detection = suite["success_detection"]

        self.assertTrue(success_detection["require_teardown"])
        self.assertIn(
            "configs/experiments/parity/qemu_kube_kata_empty_startup/",
            suite["directories"],
        )
        self.assertIn(
            "Wrote benchmark metric artifact manifest",
            success_detection["required_stdout_markers"],
        )

        stdout_table = success_detection["required_stdout_metric_tables"][0]
        self.assertEqual(stdout_table["label"], "CLOUD OUTPUT")
        self.assertEqual(stdout_table["min_rows"], 100)

        artifact_tables = {
            table["label"]: table
            for table in success_detection["required_benchmark_metric_artifacts"]
        }
        self.assertEqual(artifact_tables["CLOUD OUTPUT"]["min_rows"], 100)
        self.assertEqual(artifact_tables["KATA OUTPUT"]["min_rows"], 100)
        self.assertIn(
            "kata_create_vm (s)",
            artifact_tables["KATA OUTPUT"]["columns"],
        )
        checks_by_name = {
            check["name"]: check["command"]
            for check in suite["prerequisites"]["checks"]
        }
        self.assertEqual(
            checks_by_name["Kata host prerequisites"],
            [
                "python3",
                "scripts/test/check_kata_host_prereqs.py",
                "--min-cores",
                "16",
                "--min-memory-gb",
                "160",
                "--require-nested-kvm",
            ],
        )
        self.assertIn("--check-only", checks_by_name["Local registry cache"])

    def test_main_accepts_dynamic_suite_from_loaded_config(self):
        fake_test_config = {
            "test_suites": {
                "smoke": {"directories": ["configs/experiments/"]},
                "network_validation": {
                    "directories": ["configs/experiments/network_validation/"],
                },
            },
            "exclude_patterns": ["template.yaml"],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "network_validation",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(
                run_tests_module.test_utils,
                "discover_config_files",
                return_value=["configs/experiments/network_validation/bench_net_4g.yaml"],
            ) as discover_mock,
            mock.patch.object(
                run_tests_module,
                "run_tests",
                return_value=[{"success": True, "execution_time": 0.1}],
            ),
            mock.patch.object(run_tests_module, "print_summary"),
            mock.patch.object(
                run_tests_module.test_utils,
                "save_test_results",
                return_value="logs/test_results/test.json",
            ),
            mock.patch.object(run_tests_module, "print_colored"),
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 0)
        discover_mock.assert_called_once_with(
            ["configs/experiments/network_validation/"],
            ["template.yaml"],
            manifest=None,
            provider=None,
        )

    def test_main_rejects_unknown_suite_from_loaded_config(self):
        fake_test_config = {
            "test_suites": {
                "smoke": {"directories": ["configs/experiments/"]},
            },
            "exclude_patterns": [],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "network_validation",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(run_tests_module, "print_colored") as print_mock,
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 1)
        printed_messages = [call.args[0] for call in print_mock.call_args_list]
        self.assertTrue(
            any("Unknown test suite 'network_validation'" in message for message in printed_messages)
        )

    def test_main_uses_suite_stop_on_failure_default(self):
        fake_test_config = {
            "stop_on_failure": False,
            "test_suites": {
                "smoke": {
                    "directories": ["configs/experiments/smoke/"],
                    "stop_on_failure": True,
                },
            },
            "exclude_patterns": ["template.yaml"],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "smoke",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(
                run_tests_module.test_utils,
                "discover_config_files",
                return_value=["configs/experiments/smoke/infra_one_vm.yaml"],
            ),
            mock.patch.object(
                run_tests_module,
                "run_tests",
                return_value=[{"success": True, "execution_time": 0.1}],
            ) as run_tests_mock,
            mock.patch.object(run_tests_module, "print_summary"),
            mock.patch.object(
                run_tests_module.test_utils,
                "save_test_results",
                return_value="logs/test_results/test.json",
            ),
            mock.patch.object(run_tests_module, "print_colored"),
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 0)
        self.assertTrue(run_tests_mock.call_args.kwargs["stop_on_failure"])

    def test_main_merges_suite_success_detection_overrides(self):
        fake_test_config = {
            "success_detection": {
                "require_exit_code_zero": True,
            },
            "test_suites": {
                "benchmark_smoke": {
                    "directories": ["configs/experiments/benchmark_smoke/"],
                    "success_detection": {
                        "require_teardown": True,
                        "required_stdout_markers": ["ENDPOINT OUTPUT"],
                    },
                },
            },
            "exclude_patterns": [],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "benchmark_smoke",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(
                run_tests_module.test_utils,
                "discover_config_files",
                return_value=[
                    "configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml"
                ],
            ),
            mock.patch.object(
                run_tests_module,
                "run_tests",
                return_value=[{"success": True, "execution_time": 0.1}],
            ) as run_tests_mock,
            mock.patch.object(run_tests_module, "print_summary"),
            mock.patch.object(
                run_tests_module.test_utils,
                "save_test_results",
                return_value="logs/test_results/test.json",
            ),
            mock.patch.object(run_tests_module, "print_colored"),
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 0)
        run_config = run_tests_mock.call_args.args[1]
        self.assertTrue(run_config["success_detection"]["require_exit_code_zero"])
        self.assertTrue(run_config["success_detection"]["require_teardown"])
        self.assertEqual(
            run_config["success_detection"]["required_stdout_markers"],
            ["ENDPOINT OUTPUT"],
        )

    def test_merge_success_detection_allows_network_infra_override(self):
        merged = run_tests_module.merge_success_detection_config(
            {
                "success_detection": {
                    "require_exit_code_zero": True,
                    "infra_only_override": {
                        "require_ssh_output": False,
                    },
                }
            },
            {
                "success_detection": {
                    "infra_only_override": {
                        "require_ssh_output": False,
                        "require_network_validation_results": True,
                    }
                }
            },
        )

        self.assertTrue(
            merged["success_detection"]["infra_only_override"][
                "require_network_validation_results"
            ]
        )

    def test_main_rejects_suite_when_prerequisite_commands_are_missing(self):
        fake_test_config = {
            "test_suites": {
                "smoke": {
                    "directories": ["configs/experiments/smoke/"],
                    "prerequisites": {
                        "summary": "Requires local QEMU/libvirt access",
                        "commands": ["virsh", "ssh"],
                    },
                },
            },
            "exclude_patterns": [],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "smoke",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(run_tests_module.shutil, "which", side_effect=lambda cmd: None),
            mock.patch.object(run_tests_module, "print_colored") as print_mock,
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 1)
        printed_messages = [call.args[0] for call in print_mock.call_args_list]
        self.assertTrue(any("Suite 'smoke' prerequisites" in message for message in printed_messages))
        self.assertTrue(
            any(
                "Missing required host command(s) for suite 'smoke': virsh, ssh" in message
                for message in printed_messages
            )
        )

    def test_main_rejects_suite_when_prerequisite_check_fails(self):
        fake_test_config = {
            "test_suites": {
                "app_parity": {
                    "directories": ["configs/experiments/parity/qemu_k8s_image/"],
                    "prerequisites": {
                        "summary": "Requires Docker daemon access",
                        "commands": ["docker"],
                        "checks": [
                            {
                                "name": "Docker daemon access",
                                "command": ["docker", "info"],
                            }
                        ],
                    },
                },
            },
            "exclude_patterns": [],
        }

        failed_check = run_tests_module.subprocess.CompletedProcess(
            args=["docker", "info"],
            returncode=1,
            stdout="",
            stderr="permission denied while trying to connect to the Docker daemon socket\n",
        )
        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "app_parity",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(run_tests_module.shutil, "which", return_value="/usr/bin/mock"),
            mock.patch.object(run_tests_module.subprocess, "run", return_value=failed_check),
            mock.patch.object(run_tests_module, "print_colored") as print_mock,
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 1)
        printed_messages = [call.args[0] for call in print_mock.call_args_list]
        self.assertTrue(
            any(
                "Failed prerequisite check(s) for suite 'app_parity': Docker daemon access: permission denied"
                in message
                for message in printed_messages
            )
        )

    def test_prerequisite_check_can_be_skipped_when_env_is_set(self):
        suite_config = {
            "prerequisites": {
                "checks": [
                    {
                        "name": "Operator-only check",
                        "command": ["false"],
                        "skip_when_env": ["CONTINUUM_SMOKE_BASE_ROOT"],
                    }
                ]
            }
        }

        with mock.patch.dict(
            run_tests_module.os.environ,
            {"CONTINUUM_SMOKE_BASE_ROOT": "/tmp/smoke"},
        ):
            failures = run_tests_module.validate_suite_prerequisite_checks(
                "app_parity",
                suite_config,
            )

        self.assertEqual(failures, [])

    def test_prerequisite_check_rejects_invalid_skip_env_config(self):
        suite_config = {
            "prerequisites": {
                "checks": [
                    {
                        "name": "Operator-only check",
                        "command": ["true"],
                        "skip_when_env": "CONTINUUM_SMOKE_BASE_ROOT",
                    }
                ]
            }
        }

        with self.assertRaisesRegex(ValueError, "skip_when_env must be a list"):
            run_tests_module.validate_suite_prerequisite_checks(
                "app_parity",
                suite_config,
            )

    def test_prerequisite_check_failure_prefers_actionable_stdout(self):
        failed_check = run_tests_module.subprocess.CompletedProcess(
            args=["python3", "scripts/test/prime_local_registry_cache.py"],
            returncode=1,
            stdout="MISSING config.yaml: 8 of 8 image(s) absent from 127.0.0.1:5000\n",
            stderr="Matplotlib created a temporary cache directory at /tmp/mpl\n",
        )

        reason = run_tests_module._prerequisite_check_failure_reason(failed_check)

        self.assertEqual(
            reason,
            "MISSING config.yaml: 8 of 8 image(s) absent from 127.0.0.1:5000",
        )

    def test_main_lists_configured_suites(self):
        fake_test_config = {
            "test_suites": {
                "smoke": {
                    "directories": ["configs/experiments/smoke/"],
                    "prerequisites": {
                        "summary": "Requires local QEMU/libvirt access",
                        "commands": ["virsh", "ssh"],
                    },
                },
                "full": {
                    "directories": ["configs/experiments/"],
                },
            },
            "exclude_patterns": [],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--list-suites",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(run_tests_module, "print_colored") as print_mock,
            mock.patch("builtins.print") as builtins_print,
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 0)
        colored_messages = [call.args[0] for call in print_mock.call_args_list]
        self.assertTrue(any("Configured test suites:" in message for message in colored_messages))
        plain_messages = [call.args[0] for call in builtins_print.call_args_list]
        self.assertTrue(any("directories: configs/experiments/smoke/" in message for message in plain_messages))
        self.assertTrue(any("prerequisites: Requires local QEMU/libvirt access" in message for message in plain_messages))

    def test_main_check_prereqs_succeeds_for_selected_suite(self):
        fake_test_config = {
            "test_suites": {
                "smoke": {
                    "directories": ["configs/experiments/smoke/"],
                    "prerequisites": {
                        "summary": "Requires local QEMU/libvirt access",
                        "commands": ["virsh", "ssh"],
                    },
                },
            },
            "exclude_patterns": [],
        }

        with (
            mock.patch.object(
                run_tests_module.sys,
                "argv",
                [
                    "run_tests.py",
                    "--suite",
                    "smoke",
                    "--check-prereqs",
                    "--test-config",
                    self.test_config_path,
                ],
            ),
            mock.patch.object(
                run_tests_module, "load_test_config", return_value=fake_test_config
            ),
            mock.patch.object(run_tests_module.shutil, "which", return_value="/usr/bin/mock"),
            mock.patch.object(run_tests_module, "print_colored") as print_mock,
        ):
            with self.assertRaises(SystemExit) as exc:
                run_tests_module.main()

        self.assertEqual(exc.exception.code, 0)
        colored_messages = [call.args[0] for call in print_mock.call_args_list]
        self.assertTrue(any("Suite 'smoke': Requires local QEMU/libvirt access" in message for message in colored_messages))
        self.assertTrue(any("Prerequisites satisfied" in message for message in colored_messages))

    def test_resolve_results_dir_prefers_env_override(self):
        with mock.patch.dict(
            run_tests_module.os.environ,
            {"CONTINUUM_TEST_RESULTS_DIR": "/tmp/custom-results"},
        ):
            self.assertEqual(
                run_tests_module.resolve_results_dir(base_path_override="/tmp/ignored"),
                "/tmp/custom-results",
            )

    def test_resolve_results_dir_uses_base_path_workspace(self):
        with mock.patch.dict(run_tests_module.os.environ, {}, clear=True):
            self.assertEqual(
                run_tests_module.resolve_results_dir(base_path_override="/tmp/continuum-run"),
                "/tmp/continuum-run/.continuum/test_results",
            )


class RunSingleTestTests(unittest.TestCase):
    def setUp(self):
        from modules.infrastructure.qemu import runtime
        from modules import pilot_execution
        from modules.infrastructure.qemu.placement import HostCapacity
        def observations(experiment):
            base = Path(experiment.provider.config['base_path'])
            return (runtime.OwnerAdmission('local', os.geteuid(),
                Path('/etc/machine-id').read_text().strip(), base, 1001),)
        self.enterContext(mock.patch.object(runtime, 'observe_owners', side_effect=observations))
        self.enterContext(mock.patch.object(runtime, 'admit_hosts',
            return_value=(HostCapacity('local', tuple(range(64))),)))
        self.enterContext(mock.patch.object(pilot_execution, '_trusted_ancestors'))
        process_tests = ('direct_wrapper', 'normal_nonzero', 'child_inherits', 'timeout_result',
                         'graceful_tree', 'sigterm_ignoring', 'real_tree', 'cancellation_during',
                         'popen_failure', 'cancellation_between', 'unresolved_cleanup')
        if any(self._testMethodName.startswith('test_'+name) for name in process_tests):
            self.enterContext(mock.patch.object(run_tests_module.test_utils,
                'canonical_case_mapping', return_value={'experiment': 'config.yaml'}))
            self.enterContext(mock.patch.object(run_tests_module.test_utils,
                'prepare_canonical_case', side_effect=_process_context))
            self.enterContext(mock.patch.object(run_tests_module.test_utils,
                'detect_canonical_success', side_effect=_process_detection))
            self.enterContext(mock.patch.object(run_tests_module.test_utils,
                'validate_canonical_admissions'))
    def test_canonical_case_uses_same_popen_with_real_cli_nonce_receipt_and_no_overrides(self):
        """Exercise real admission/CLI/receipts with only infrastructure effects mocked."""
        fixture = pilot_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        source = fixture.fresh_case(software=False, delete=True)
        def child(_argv, **kwargs):
            output = io.StringIO()
            with mock.patch.dict(os.environ, kwargs['env'], clear=True), redirect_stdout(output):
                code = fixture.invoke(installed_runtime=True, source=source, cli=True)
            return _mock_process(code, output.getvalue().encode(), b'')
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(run_tests_module.subprocess, 'Popen', side_effect=child) as popen, \
                mock.patch.object(run_tests_module.os, 'killpg', side_effect=ProcessLookupError), \
                mock.patch.object(run_tests_module.test_utils, 'parse_config_simple') as legacy, \
                mock.patch.object(run_tests_module.test_utils, 'override_config_parameters') as rewrite:
            result = run_tests_module.run_single_test(str(source), {},
                                                       base_path_override=str(fixture.base))
        self.assertTrue(result['success'], result)
        self.assertEqual(result['execution_contract'], 'canonical-v3')
        self.assertIn(result['run_id'], result['receipt_path'])
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
        self.assertEqual(popen.call_args.kwargs['env']['CONTINUUM_PILOT_RUN_ID'], result['run_id'])
        self.assertEqual(popen.call_args.args[0][2], str(source))
        legacy.assert_not_called()
        rewrite.assert_not_called()

    def test_manifest_selects_private_copy_with_actual_admission_and_current_cli_receipt(self):
        fixture = pilot_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        selection = fixture.fresh_case(software=False, delete=True)
        source = selection.with_name('operator-copy.yaml')
        source.write_bytes(selection.read_bytes())
        manifest = {'experiments': {str(selection): {'experiment': str(source)}}}
        def child(argv, **kwargs):
            self.assertEqual(argv[2], str(source))
            output = io.StringIO()
            with mock.patch.dict(os.environ, kwargs['env'], clear=True), redirect_stdout(output):
                code = fixture.invoke(installed_runtime=True, source=source, cli=True)
            return _mock_process(code, output.getvalue().encode(), b'')
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(run_tests_module.subprocess, 'Popen', side_effect=child), \
                mock.patch.object(run_tests_module.os, 'killpg', side_effect=ProcessLookupError):
            result = run_tests_module.run_single_test(str(selection), {}, manifest=manifest)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['config_path'], str(selection))
        self.assertEqual(result['case_binding']['experiment'], str(source))
        self.assertNotEqual(result['case_binding']['selection_path'], str(source))

    def test_operational_child_records_source_changes_without_losing_results(self):
        """Keep the original outcome and both source identities even if the checkout changed."""
        row = {"success": True, "execution_time": 1.0, "success_reason": "ok"}
        with mock.patch.dict(os.environ, {"CONTINUUM_OPERATIONAL_PASS": "pass-id"}), \
                mock.patch.object(run_tests_module.test_utils, "validate_canonical_admissions"), \
                mock.patch.object(run_tests_module, "_run_single_test", return_value=row), \
                mock.patch("scripts.test.static_audit.clean_revision", side_effect=["a"*40, None]):
            result, = run_tests_module.run_tests(["case"], {})
        self.assertTrue(result["success"])
        launch = result["operational"]
        self.assertEqual(launch["pass_id"], "pass-id")
        self.assertEqual(launch["revision"], "a"*40)
        self.assertIsNone(launch["final_revision"])
        self.assertLessEqual(launch["started_ns"], launch["finished_ns"])

    def test_manifest_sequence_carries_immutable_snapshot_and_stops_on_any_failure(self):
        manifest = {'experiments': {'one': {}, 'two': {}, 'three': {}}}
        results = [{'success': True, 'execution_time': 0, 'success_reason': 'ok',
                    'deployment_state': {'sha256': 'sha256:'+'a'*64}},
                   {'success': False, 'execution_time': 0, 'error': 'cleanup uncertain'}]
        with mock.patch.object(run_tests_module.test_utils, 'validate_canonical_admissions'), \
                mock.patch.object(run_tests_module, '_run_single_test', side_effect=results) as run:
            actual = run_tests_module.run_tests(['one', 'two', 'three'], {}, manifest=manifest)
        self.assertEqual(len(actual), 2)
        self.assertEqual(run.call_args_list[1].kwargs['predecessor_state_sha256'], 'sha256:'+'a'*64)

    def test_mapped_smoke_suite_runs_three_fresh_children_without_state_handoff(self):
        """Actual suite/runner/CLI receipts keep unrelated fresh snapshots independent."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixtures, admissions = {}, {}
            for _index in range(3):
                fixture = pilot_fixture.PilotExecutionTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                source = fixture.fresh_case(software=False, delete=True)
                fixtures[str(source)] = fixture
                admissions[str(source)] = {'experiment': str(source)}
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'experiments': admissions}))
            children = []
            def child(argv, **kwargs):
                self.assertNotIn('CONTINUUM_PILOT_EXPECTED_STATE_SHA256', kwargs['env'])
                children.append(argv[2])
                fixture = fixtures[argv[2]]
                output = io.StringIO()
                with mock.patch.dict(os.environ, kwargs['env'], clear=True), redirect_stdout(output):
                    code = fixture.invoke(installed_runtime=True, source=Path(argv[2]), cli=True)
                return _mock_process(code, output.getvalue().encode(), b'')
            with mock.patch.dict(os.environ, {'CONTINUUM_TEST_RESULTS_DIR': str(root / 'reports')},
                                 clear=True), \
                    mock.patch.object(sys, 'argv', ['run_tests.py', '--suite', 'smoke',
                                                  '--manifest', str(manifest)]), \
                    mock.patch.object(run_tests_module, 'validate_suite_prerequisites', return_value=[]), \
                    mock.patch.object(run_tests_module, 'validate_suite_prerequisite_checks', return_value=[]), \
                    mock.patch.object(run_tests_module.test_utils, 'discover_config_files',
                                      return_value=list(fixtures)), \
                    mock.patch.object(run_tests_module.subprocess, 'Popen', side_effect=child), \
                    mock.patch.object(run_tests_module.os, 'killpg', side_effect=ProcessLookupError), \
                    redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                run_tests_module.main()
            self.assertEqual(stopped.exception.code, 0)
            self.assertEqual(children, list(fixtures))
            report, = (root / 'reports').glob('test_results_*.json')
            results = json.loads(report.read_bytes())
            self.assertEqual((results['total_tests'], results['passed']), (3, 3))
            self.assertTrue(all('deployment_state' in item for item in results['results']))

    def test_later_invalid_composed_input_refuses_every_child_before_seed(self):
        import yaml
        for problem in ("missing", "malformed", "base", "output", "owner-shape"):
            with self.subTest(problem=problem):
                selections, entries = [], {}
                for _index in range(3):
                    fixture = pilot_fixture.PilotExecutionTests()
                    fixture.setUp()
                    self.addCleanup(fixture.doCleanups)
                    source = fixture.fresh_case()
                    selections.append(str(source))
                    entries[str(source)] = {"experiment": str(source)}
                environment_path = fixture.root/"environment.yaml"
                environment = yaml.safe_load(environment_path.read_bytes())
                options = environment["provider"]["config"]
                if problem == "missing":
                    fixture.python_bundle.unlink()
                elif problem == "malformed":
                    options["tools"] = []
                elif problem == "base":
                    options["base_path"] = str(fixture.root/"absent")
                elif problem == "output":
                    fixture.evidence.chmod(0o755)
                else:
                    options["external_physical_machines"] = [17]
                environment_path.write_text(yaml.safe_dump(environment))
                with mock.patch.dict(os.environ, {}, clear=True), \
                        mock.patch.object(run_tests_module.subprocess, "Popen") as popen, \
                        self.assertRaises((OSError, ValueError)):
                    run_tests_module.run_tests(selections, {}, manifest={"experiments": entries})
                popen.assert_not_called()

    def test_public_operational_case_without_mapping_cannot_launch_legacy_path(self):
        path = Path(__file__).resolve().parents[2] / 'configs/experiments/smoke/infra_one_vm.yaml'
        with mock.patch.object(run_tests_module.subprocess, 'Popen') as popen:
            result = run_tests_module.run_single_test(str(path), {})
        self.assertFalse(result['success'])
        self.assertIn('operational-none', result['error'])
        popen.assert_not_called()

    def test_canonical_input_change_or_legacy_criteria_refuses_launch(self):
        """Disallow silent input rewriting and legacy evidence-policy substitution."""
        for kind in ('override', 'criteria', 'nested-network', 'nested-markers', 'malformed'):
            with self.subTest(kind=kind):
                fixture = pilot_fixture.PilotExecutionTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                source = fixture.fresh_case(software=False, delete=True)
                config = {'success_detection': {'required_stdout_markers': ['legacy']}}
                if kind.startswith('nested'):
                    nested = ({'require_network_validation_results': True}
                              if kind == 'nested-network' else {'required_stdout_markers': ['legacy']})
                    config = {'success_detection': {'infra_only_override': nested}}
                elif kind == 'malformed':
                    config = {'success_detection': {'infra_only_override': ['invalid']}}
                with mock.patch.dict(os.environ, {}), \
                        mock.patch.object(run_tests_module.subprocess, 'Popen') as popen:
                    result = run_tests_module.run_single_test(str(source),
                        config if kind != 'override' else {},
                        base_path_override=str(fixture.root/'wrong') if kind == 'override' else None)
                self.assertFalse(result['success'])
                popen.assert_not_called()

    def test_unused_infra_only_legacy_criteria_do_not_refuse_a_software_case(self):
        """Only active infra-only overrides participate in the refusal policy."""
        fixture = pilot_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        source = fixture.fresh_case(software=True)
        config = {'success_detection': {'infra_only_override': {
            'require_network_validation_results': True, 'required_stdout_markers': ['legacy']}}}
        with mock.patch.dict(os.environ, {}), \
                mock.patch.object(run_tests_module.subprocess, 'Popen',
                                  return_value=_mock_process(7, b'', b'primary failure')) as popen, \
                mock.patch.object(run_tests_module.os, 'killpg', side_effect=ProcessLookupError):
            result = run_tests_module.run_single_test(str(source), config)
        popen.assert_called_once()
        self.assertFalse(result['success'])
        self.assertIn('Exit code 7', result['success_reason'])

    def test_delete_on_exit_override_is_visible_in_temporary_qemu_lock(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "input.yaml"
            source = (
                "kind: ContinuumExperimentLock\nnormalized_config:\n"
                "  provider: {name: qemu, config: {delete_on_exit: false}}\n"
                "  run: {targets: [infrastructure]}\n"
            )
            path.write_text(source, encoding="utf-8")
            result = run_tests_module.test_utils.override_config_parameters(
                str(path), base_path=tempdir, delete_on_exit=True,
            )
            override = Path(result)
            try:
                parsed = run_tests_module.test_utils.parse_config_simple(str(override))
                self.assertTrue(parsed["infrastructure"]["delete_on_exit"])
                self.assertEqual(path.read_text(encoding="utf-8"), source)
            finally:
                override.unlink()

    def test_flagged_config_is_discoverable_but_never_executed(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "invalid.yaml"
            path.write_text(
                "kind: ContinuumExperimentLock\nnormalized_config:\n"
                "  provider: {name: qemu, config: {}}\n"
                "  run: {targets: [infrastructure], dry_run: false}\n",
                encoding="utf-8",
            )
            self.assertIn(str(path), run_tests_module.test_utils.discover_config_files(
                [tempdir], [], provider="qemu",
            ))
            with (
                mock.patch.object(run_tests_module.subprocess, "Popen") as popen,
                mock.patch.object(run_tests_module.test_utils, "override_config_parameters") as override,
            ):
                result = run_tests_module.run_single_test(
                    str(path), {"success_detection": {"require_exit_code_zero": False}},
                    base_path_override=tempdir,
                )
            self.assertFalse(result["success"])
            self.assertIn("normalized_config: unexpected key", result["error"])
            override.assert_not_called()
            popen.assert_not_called()

    def test_rejected_overridden_lock_is_removed_before_returning(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "input.yaml"
            override = Path(tempdir) / "override.yaml"
            config = (
                "kind: ContinuumExperimentLock\nnormalized_config:\n"
                "  provider: {name: qemu, config: {}}\n"
                "  run: {targets: [software]%s}\n"
            )
            path.write_text(config % "", encoding="utf-8")
            override.write_text(config % ", clean: false", encoding="utf-8")
            with (
                mock.patch.object(run_tests_module.subprocess, "Popen") as popen,
                mock.patch.object(
                    run_tests_module.test_utils, "override_config_parameters",
                    return_value=str(override),
                ),
            ):
                result = run_tests_module.run_single_test(str(path), {}, base_path_override=tempdir)
            self.assertFalse(result["success"])
            self.assertIn("normalized_config: unexpected key", result["error"])
            self.assertTrue(override.exists())
            popen.assert_not_called()

    def test_direct_wrapper_preserves_success_temp_cleanup_and_session_launch(self):
        previous = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        with tempfile.TemporaryDirectory() as tempdir:
            override = Path(tempdir) / "override.yaml"
            override.write_text("infrastructure: {}\n", encoding="utf-8")
            process = _mock_process()
            with (
                mock.patch.object(
                    run_tests_module.test_utils,
                    "parse_config_simple",
                    side_effect=[_basic_config(), _basic_config()],
                ),
                mock.patch.object(
                    run_tests_module.test_utils,
                    "override_config_parameters",
                    return_value=str(override),
                ),
                mock.patch.object(
                    run_tests_module.test_utils,
                    "detect_success",
                    return_value=(True, "completed"),
                ),
                mock.patch.object(
                    run_tests_module.subprocess, "Popen", return_value=process
                ) as popen,
                mock.patch.object(
                    run_tests_module.os, "killpg", side_effect=ProcessLookupError
                ),
            ):
                result = run_tests_module.run_single_test(
                    "config.yaml", {}, base_path_override=tempdir
                )
        self.assertTrue(result["success"])
        self.assertFalse(override.exists())
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(
            previous,
            (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)),
        )
    def test_normal_nonzero_execution_preserves_output(self):
        result, _ = _run_with_process(
            _mock_process(23, b"normal output\n", b"normal error\n"),
            detection=(False, "nonzero"),
        )
        self.assertEqual(result["exit_code"], 23)
        self.assertEqual(result["stdout"], "normal output\n")
        self.assertEqual(result["stderr"], "normal error\n")
        self.assertFalse(result["success"])
        self.assertFalse(result["timed_out"])
    def test_child_inherits_unblocked_sigint_and_sigterm(self):
        child_code = """
import signal
line = next(line for line in open("/proc/self/status", encoding="utf-8")
            if line.startswith("SigBlk:"))
mask = int(line.split()[1], 16)
print(int(bool(mask & (1 << (signal.SIGINT - 1)))),
      int(bool(mask & (1 << (signal.SIGTERM - 1)))), flush=True)
"""
        real_popen = subprocess.Popen
        def launch(_cmd, **kwargs):
            return real_popen([sys.executable, "-u", "-c", child_code], **kwargs)
        with (
            mock.patch.object(
                run_tests_module.test_utils,
                "parse_config_simple",
                return_value=_basic_config(),
            ),
            mock.patch.object(
                run_tests_module.test_utils,
                "detect_success",
                return_value=(True, "probe"),
            ),
            mock.patch.object(run_tests_module.subprocess, "Popen", side_effect=launch),
        ):
            result = run_tests_module.run_single_test("config.yaml", {})
        self.assertEqual(result["stdout"].strip(), "0 0")
    def test_timeout_result_contract_and_already_absent_group(self):
        process = _mock_process(stdout=b"before timeout\n", stderr=b"timeout error\n")
        process.communicate.side_effect = [
            subprocess.TimeoutExpired(["continuum"], 0),
            (b"before timeout\n", b"timeout error\n"),
        ]
        result, _ = _run_with_process(process, timeout_minutes=0)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["exit_code"], -1)
        self.assertEqual(result["stdout"], "before timeout\n")
        self.assertEqual(result["stderr"], "timeout error\n")
    def _run_real_timeout(self, ignore_term):
        real_killpg = os.killpg
        with tempfile.TemporaryDirectory() as tempdir:
            process, release, sentinel = _spawn_process_tree(
                Path(tempdir), ignore_grandchild_sigterm=ignore_term
            )
            coordinator = run_tests_module._RunnerSignalCoordinator()
            try:
                with (
                    coordinator,
                    mock.patch.object(
                        run_tests_module.test_utils,
                        "parse_config_simple",
                        return_value=_basic_config(),
                    ),
                    mock.patch.object(
                        run_tests_module.subprocess, "Popen", return_value=process
                    ),
                    mock.patch.object(
                        run_tests_module.os, "killpg", wraps=real_killpg
                    ) as killpg,
                    mock.patch.object(
                        run_tests_module,
                        "_PROCESS_GROUP_CLEANUP_GRACE_SECONDS",
                        0.05,
                    ),
                ):
                    result = run_tests_module._run_single_test(
                        "config.yaml", {}, timeout_minutes=0, coordinator=coordinator
                    )
            finally:
                _emergency_cleanup(process, coordinator)
            release.write_text("release", encoding="utf-8")
            time.sleep(0.1)
            self.assertFalse(sentinel.exists())
            self.assertIn("parent-output", result["stdout"])
            self.assertIn("child-output", result["stdout"])
            return result, [call.args[1] for call in killpg.call_args_list]
    def test_graceful_tree_timeout_uses_sigterm_and_drains_pipes(self):
        result, signals = self._run_real_timeout(ignore_term=False)
        self.assertTrue(result["timed_out"])
        self.assertIn(signal.SIGTERM, signals)
        self.assertNotIn(signal.SIGKILL, signals)
    def test_sigterm_ignoring_descendant_requires_sigkill_without_sentinel(self):
        result, signals = self._run_real_timeout(ignore_term=True)
        self.assertTrue(result["timed_out"])
        self.assertIn(signal.SIGKILL, signals)

    def _assert_real_cancellation(self, signum, expected_exception):
        with tempfile.TemporaryDirectory() as tempdir:
            process, release, sentinel = _spawn_process_tree(Path(tempdir))
            signaling_process = _SignalingProcess(process, signum)
            coordinator = run_tests_module._RunnerSignalCoordinator()
            try:
                with (
                    self.assertRaises(expected_exception) as raised,
                    coordinator,
                    mock.patch.object(
                        run_tests_module.test_utils,
                        "parse_config_simple",
                        return_value=_basic_config(),
                    ),
                    mock.patch.object(
                        run_tests_module.subprocess,
                        "Popen",
                        return_value=signaling_process,
                    ),
                    mock.patch.object(
                        run_tests_module,
                        "_PROCESS_GROUP_CLEANUP_GRACE_SECONDS",
                        0.2,
                    ),
                ):
                    run_tests_module._run_single_test(
                        "config.yaml", {}, coordinator=coordinator
                    )
            finally:
                _emergency_cleanup(process, coordinator)
            release.write_text("release", encoding="utf-8")
            time.sleep(0.1)
            self.assertFalse(sentinel.exists())
            self.assertTrue(coordinator.group_absent)
            self.assertIsNone(coordinator.process)
            return raised.exception
    def test_real_tree_sigint_cleans_then_raises_keyboard_interrupt(self):
        self._assert_real_cancellation(signal.SIGINT, KeyboardInterrupt)
    def test_real_tree_sigterm_cleans_then_exits_143(self):
        exception = self._assert_real_cancellation(signal.SIGTERM, SystemExit)
        self.assertEqual(exception.code, 143)
    def test_cancellation_during_popen_claims_and_cleans_returned_process(self):
        process = _mock_process()
        def launch(_cmd, **_kwargs):
            os.kill(os.getpid(), signal.SIGINT)
            return process
        with (
            mock.patch.object(
                run_tests_module.test_utils,
                "parse_config_simple",
                return_value=_basic_config(),
            ),
            mock.patch.object(run_tests_module.subprocess, "Popen", side_effect=launch),
            mock.patch.object(
                run_tests_module.os, "killpg", side_effect=ProcessLookupError
            ) as killpg,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_tests_module.run_single_test("config.yaml", {})
        self.assertEqual(killpg.call_args.args, (process.pid, signal.SIGTERM))
        process.communicate.assert_called_once()
    def test_popen_failure_gives_recorded_cancellation_precedence_and_context(self):
        launch_error = OSError("launch failed")
        def launch(_cmd, **_kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            raise launch_error
        with (
            mock.patch.object(
                run_tests_module.test_utils,
                "parse_config_simple",
                return_value=_basic_config(),
            ),
            mock.patch.object(run_tests_module.subprocess, "Popen", side_effect=launch),
        ):
            with self.assertRaises(SystemExit) as raised:
                run_tests_module.run_single_test("config.yaml", {})
        self.assertEqual(raised.exception.code, 143)
        self.assertIs(raised.exception.__context__, launch_error)
    def test_cancellation_between_tests_prevents_launch_and_handlers_are_scoped_once(self):
        calls = []
        real_signal = signal.signal

        def execute(*_args, **kwargs):
            calls.append(kwargs["coordinator"])
            kwargs["coordinator"]._record_cancellation(signal.SIGINT, None)
            return {"success": True, "execution_time": 0, "success_reason": "ok"}
        with (
            mock.patch.object(
                run_tests_module.test_utils,
                "parse_config_simple",
                return_value=_basic_config(),
            ),
            mock.patch.object(run_tests_module, "_run_single_test", side_effect=execute),
            mock.patch.object(
                run_tests_module.signal, "signal", wraps=real_signal
            ) as signal_mock,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_tests_module.run_tests(["one.yaml", "two.yaml"], {})
        self.assertEqual(len(calls), 1)
        self.assertEqual(signal_mock.call_count, 4)

    def test_first_cancellation_signal_wins(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        coordinator._record_cancellation(signal.SIGTERM, None)
        coordinator._record_cancellation(signal.SIGINT, None)
        exception = coordinator.cancellation_exception()
        self.assertIsInstance(exception, SystemExit)
        self.assertEqual(exception.code, 143)

    def test_esrch_publishes_absence_and_stops_stale_group_operations(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        process = _mock_process()
        coordinator.claim(process)
        with mock.patch.object(
            run_tests_module.os, "killpg", side_effect=ProcessLookupError
        ) as killpg:
            output = run_tests_module._cleanup_owned_process(coordinator)
            coordinator.release()

        self.assertEqual(output, (b"output\n", b""))
        killpg.assert_called_once_with(process.pid, signal.SIGTERM)
        self.assertTrue(coordinator.group_absent)
        self.assertIsNone(coordinator.process)

    def test_unresolved_cleanup_failure_prevents_restoration_and_next_test(self):
        process = _mock_process()
        executions = []

        def fail(*_args, **kwargs):
            executions.append(1)
            kwargs["coordinator"].claim(process)
            raise run_tests_module._RunnerInfrastructureError("cleanup failed")

        with (
            mock.patch.object(
                run_tests_module.test_utils,
                "parse_config_simple",
                return_value=_basic_config(),
            ),
            mock.patch.object(run_tests_module, "_run_single_test", side_effect=fail),
            mock.patch.object(run_tests_module.signal, "signal") as signal_mock,
        ):
            with self.assertRaisesRegex(
                run_tests_module._RunnerInfrastructureError, "cleanup failed"
            ):
                run_tests_module.run_tests(["one.yaml", "two.yaml"], {})

        self.assertEqual(executions, [1])
        self.assertEqual(signal_mock.call_count, 2)

    def test_ownership_clears_only_after_absence_and_leader_reap(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        process = _mock_process()
        process.returncode = None
        coordinator.claim(process)
        coordinator.group_absent = True
        with self.assertRaises(run_tests_module._RunnerInfrastructureError):
            coordinator.release()
        process.returncode = 0
        coordinator.release()
        self.assertIsNone(coordinator.process)

    def test_drain_failure_after_absence_does_not_touch_stale_group(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        coordinator.previous_handlers = (object(), object())
        coordinator.installed = 2
        process = _mock_process()
        process.communicate.side_effect = OSError("drain failed")
        coordinator.claim(process)
        coordinator.group_absent = True

        with (
            mock.patch.object(run_tests_module.os, "killpg") as killpg,
            mock.patch.object(run_tests_module.signal, "signal") as restore,
        ):
            with self.assertRaises(run_tests_module._RunnerInfrastructureError) as raised:
                run_tests_module._cleanup_owned_process(coordinator)
            self.assertFalse(coordinator.__exit__(
                run_tests_module._RunnerInfrastructureError, raised.exception, None
            ))
            restore.assert_not_called()
            coordinator.release()
            self.assertFalse(coordinator.__exit__(None, None, None))

        killpg.assert_not_called()
        self.assertEqual(restore.call_count, 2)

    def test_permission_error_is_cleanup_failure_and_keeps_ownership(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        process = _mock_process()
        coordinator.claim(process)
        with mock.patch.object(
            run_tests_module.os, "killpg", side_effect=PermissionError("denied")
        ):
            with self.assertRaisesRegex(
                run_tests_module._RunnerInfrastructureError, "denied"
            ):
                run_tests_module._cleanup_owned_process(coordinator)
        self.assertFalse(coordinator.group_absent)
        self.assertIs(coordinator.process, process)

    def test_final_restoration_failure_is_infrastructure_failure_and_attempts_both(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        coordinator.previous_handlers = (object(), object())
        coordinator.installed = 2
        with mock.patch.object(
            run_tests_module.signal,
            "signal",
            side_effect=[OSError("restore failed"), None],
        ) as restore:
            with self.assertRaisesRegex(
                run_tests_module._RunnerInfrastructureError, "restore failed"
            ):
                coordinator.__exit__(None, None, None)
        self.assertEqual(restore.call_count, 2)

    def test_test_emergency_cleanup_is_gated_after_confirmed_absence(self):
        coordinator = run_tests_module._RunnerSignalCoordinator()
        process = _mock_process()
        coordinator.group_absent = True
        with mock.patch.object(run_tests_module.os, "killpg") as killpg:
            _emergency_cleanup(process, coordinator)
        killpg.assert_not_called()
        process.communicate.assert_not_called()
    def test_process_tree_setup_failure_uses_owned_emergency_cleanup(self):
        process = _mock_process()
        setup_error = RuntimeError("setup failed")
        with (
            mock.patch.object(subprocess, "Popen", return_value=process),
            mock.patch(__name__ + "._wait_for_path", side_effect=setup_error),
            mock.patch.object(os, "killpg") as killpg,
        ):
            with self.assertRaises(RuntimeError) as raised:
                _spawn_process_tree(Path("/tmp"))
        self.assertIs(raised.exception, setup_error)
        killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        process.communicate.assert_called_once_with(timeout=2)
