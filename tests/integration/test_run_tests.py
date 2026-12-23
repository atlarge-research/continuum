"""Regression tests for the end-to-end test runner CLI."""

from contextlib import redirect_stdout
import hashlib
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

import yaml

import continuum
from scripts.test import run_tests as run_tests_module
from tests.unit.pilot_fixtures import pilot_case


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


def _mock_process(returncode=0, stdout=b"output\n", stderr=b""):
    process = mock.Mock(pid=424242)
    process.returncode = returncode
    process.poll.return_value = returncode
    process.communicate.return_value = (stdout, stderr)
    return process


def _run_with_process(process, **kwargs):
    with (
        mock.patch.object(run_tests_module.subprocess, "Popen", return_value=process) as popen,
        mock.patch.object(run_tests_module.os, "killpg", side_effect=ProcessLookupError),
    ):
        result = run_tests_module.run_single_test("config.yaml", {}, **kwargs)
    return result, popen


def _process_context(*_args, **_kwargs):
    """Process-lifecycle tests isolate parsing and result semantics at their boundary."""
    return {'prepared': SimpleNamespace(plan=SimpleNamespace(targets=('software',)),
                experiment=SimpleNamespace(run=SimpleNamespace(required_prior_phase=None))),
            'evidence_root': Path('/tmp/process-test-results'),
            'run_id': 'a0000000000040008000000000000001', 'lock_sha256': 'sha256:'+'a'*64}


def _process_detection(_stdout, _stderr, code, _context):
    return code == 0, f"Exit code {code}", {}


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
            result = {"success": True, "execution_time": 0, "success_reason": "mocked VM boundary"}
            with mock.patch.object(run_tests_module, "_run_single_test",
                                   side_effect=lambda *a, **k: dict(result)):
                results = run_tests_module.run_tests(
                    ["mock.yaml"] * 10, {}, base_path_override=tempdir,
                )
            self.assertEqual(image.read_bytes(), b"preserve")
            self.assertTrue(all(item["base_images_rebuilt"] == [] for item in results))

    def test_rejects_retired_suites_and_empty_selections_before_launch(self):
        """A retired name and a filter with no matches both fail before execution."""
        for suite in ("full", "qemu_kubecontrol_empty_trace_parity",
                      "qemu_kube_kata_empty_startup_parity", "smoke"):
            with (
                self.subTest(suite=suite),
                mock.patch.object(sys, "argv", ["run_tests.py", "--suite", suite]),
                mock.patch.object(run_tests_module.shutil, "which", return_value="/bin/tool"),
                mock.patch.object(run_tests_module.test_utils, "discover_config_files",
                                  return_value=[]) as discover,
                mock.patch.object(run_tests_module, "run_tests",
                                  side_effect=AssertionError("unexpected launch")) as launch,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(SystemExit) as exc,
            ):
                run_tests_module.main()
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(discover.called, suite == "smoke")
            expected = "No config files" if suite == "smoke" else "Unknown test suite"
            self.assertIn(expected, output.getvalue())
            launch.assert_not_called()

    def test_custom_config_cannot_silently_drop_obsolete_evidence(self):
        """Reject obsolete assertions or disabled network verification in custom suites."""
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "config.json"
            for criteria in ({"required_stdout_markers": ["done"]},
                             {"canonical_network_validation": False}):
                with self.subTest(criteria=criteria), self.assertRaises(ValueError):
                    path.write_text(json.dumps({"test_suites": {
                        "custom": {"success_detection": criteria}}}), encoding="utf-8")
                    run_tests_module.load_test_config(path)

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

    def test_filtered_benchmark_cannot_skip_a_leg_or_teardown(self):
        """Apply a real manifest filter before the first child can retain guests."""
        selections = run_tests_module.test_utils.OPERATIONAL_CASES["benchmark_k8s_resume"]
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "manifest.json"
            for omitted in selections:
                path.write_text(json.dumps({"exclude": [omitted]}), encoding="utf-8")
                with (
                    self.subTest(omitted=omitted),
                    mock.patch.object(sys, "argv", ["run_tests.py", "--suite", "benchmark_smoke",
                                                   "--manifest", str(path)]),
                    mock.patch.object(run_tests_module.shutil, "which", return_value="/bin/tool"),
                    mock.patch.object(run_tests_module, "run_tests",
                                      side_effect=AssertionError("unexpected launch")) as launch,
                    mock.patch.object(sys, "stderr", new_callable=io.StringIO) as error,
                    redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exc,
                ):
                    run_tests_module.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("complete ordered selection", error.getvalue())
                launch.assert_not_called()

    def test_fixed_selections_and_benchmark_application_criteria(self):
        """Preserve native network and latency checks across suite and individual launches."""
        config = run_tests_module.load_test_config(self.test_config_path)
        cases = run_tests_module.test_utils.OPERATIONAL_CASES["benchmark_k8s_resume"]
        merge = run_tests_module.merge_success_detection_config
        for suite, paths in (("benchmark_smoke", cases), (None, cases[-1:])):
            with self.subTest(suite=suite):
                self.assertEqual(merge(config, suite, paths)["success_detection"], {
                    "canonical_network_validation": True,
                    "canonical_classification_latency_max_ms": 600000.0,
                })
        self.assertNotIn("canonical_classification_latency_max_ms", config["success_detection"])
        for suite, paths in (("benchmark_smoke", reversed(cases)),
                             ("network_validation", cases[:1]),
                             ("qemu_k8s_nobench_parity", cases[:1])):
            with self.subTest(suite=suite), self.assertRaisesRegex(ValueError, "ordered"):
                merge(config, suite, paths)
        del config["test_suites"]["benchmark_smoke"]
        with self.assertRaisesRegex(ValueError, "latency limit"):
            merge(config, None, cases[-1:])

    def test_single_application_launch_receives_the_benchmark_limit(self):
        """The application alias invokes --config and must still recheck native samples."""
        application = run_tests_module.test_utils.OPERATIONAL_CASES["benchmark_k8s_resume"][-1]
        with (
            mock.patch.object(sys, "argv", ["run_tests.py", "--config", application]),
            mock.patch.object(run_tests_module, "run_tests", side_effect=SystemExit) as launch,
            self.assertRaises(SystemExit),
        ):
            run_tests_module.main()
        files, config = launch.call_args.args
        self.assertEqual(files, [application])
        self.assertEqual(config["success_detection"]["canonical_classification_latency_max_ms"],
                         600000.0)

    def test_invalid_latency_limits_fail_before_execution(self):
        """Reject invalid JSON numbers, booleans and nonpositive limits at load time."""
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "suite.json"
            for limit in (False, None, 0, -1, "1", float("nan"), float("inf"), 10 ** 400):
                with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "positive"):
                    path.write_text(json.dumps({"success_detection": {
                        "canonical_classification_latency_max_ms": limit,
                    }}), encoding="utf-8")
                    run_tests_module.load_test_config(path)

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
        self.assertTrue(any("Requires local QEMU/libvirt" in msg for msg in printed_messages))
        self.assertTrue(any("Missing required host command(s): virsh, ssh" in msg
                            for msg in printed_messages))

    def test_obsolete_prerequisite_commands_are_rejected_without_running_them(self):
        """Neither preflight nor live selection can execute a command supplied in JSON."""
        config = {"test_suites": {"smoke": {"prerequisites": {
            "checks": [{"command": ["retired-helper"]}],
        }}}}
        for flags in ([], ["--check-prereqs"]):
            with (
                self.subTest(flags=flags),
                mock.patch.object(sys, "argv", ["run_tests.py", *flags]),
                mock.patch.object(run_tests_module, "load_test_config", return_value=config),
                mock.patch.object(subprocess, "run") as command,
                mock.patch.object(run_tests_module, "run_tests",
                                  side_effect=AssertionError("unexpected launch")) as launch,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(SystemExit) as exc,
            ):
                run_tests_module.main()
            self.assertEqual(exc.exception.code, 1)
            self.assertIn("only commands and summary", output.getvalue())
            command.assert_not_called()
            launch.assert_not_called()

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
        self.assertTrue(any("Required commands found" in message for message in colored_messages))

    def test_redirected_results_are_refused_before_any_launch(self):
        """Refuse redirects and invalid parents before touching a retained guest."""
        config = "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml"
        for kind in ("redirect", "dangling", "loop", "file", "link-parent", "missing-parent"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp) / ".continuum"
                workspace.mkdir()
                results = workspace / "test_results"
                if kind == "file":
                    results.write_text("not a directory")
                    results /= "nested"
                elif kind != "missing-parent":
                    target = Path(tmp) / "outside"
                    if kind in ("redirect", "link-parent"):
                        target.mkdir()
                    results.symlink_to(results if kind == "loop" else target)
                if kind.endswith("-parent"):
                    results = results / ".." / "reports"
                with (
                    mock.patch.dict(os.environ, {"CONTINUUM_TEST_RESULTS_DIR": str(results)}),
                    mock.patch.object(sys, "argv", ["run_tests.py", "--config", config]),
                    mock.patch.object(sys, "stderr", new_callable=io.StringIO) as errors,
                    mock.patch.object(run_tests_module, "run_tests",
                                      side_effect=AssertionError("unexpected launch")),
                    self.assertRaises(SystemExit) as stopped,
                ):
                    run_tests_module.main()
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn("result directory", errors.getvalue())

    def test_result_preflight_leaves_the_fresh_workspace_alone(self):
        """Fresh workspace admission requires an untouched results path."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "fresh"
            args = ["run_tests.py", "--config", "configs/experiments/smoke/infra_one_vm.yaml",
                    "--base-path", str(workspace)]
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(sys, "argv", args),
                mock.patch.object(run_tests_module, "run_tests", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                run_tests_module.main()
            self.assertFalse(workspace.exists())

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

    def test_runner_rejects_inherited_admission_and_handoff_before_resolution(self):
        """Do not let the parent environment impersonate the current child."""
        nonce = "a0000000000040008000000000000001"
        digest = "sha256:" + "a" * 64
        for fields in (
            {"CONTINUUM_PILOT_ADMISSION": ""},
            {"CONTINUUM_PILOT_ADMISSION": "/foreign.json"},
            {"CONTINUUM_PILOT_RUN_ID": nonce},
            {"CONTINUUM_PILOT_EXPECTED_LOCK_SHA256": digest},
            {"CONTINUUM_PILOT_EXPECTED_STATE_SHA256": digest},
            {"CONTINUUM_PILOT_RUN_ID": nonce, "CONTINUUM_PILOT_EXPECTED_LOCK_SHA256": digest},
        ):
            with (
                self.subTest(fields=fields),
                mock.patch.dict(os.environ, fields, clear=True),
                mock.patch.object(run_tests_module.test_utils, "resolve_canonical_case") as resolve,
                mock.patch.object(run_tests_module.subprocess, "Popen") as popen,
            ):
                result = run_tests_module.run_single_test("case.yaml", {})
                self.assertFalse(result["success"])
                self.assertIsNone(result["exit_code"])
                self.assertIn("remove inherited sidebands", result["error"])
                resolve.assert_not_called()
                popen.assert_not_called()

    def test_canonical_case_uses_same_popen_with_real_cli_nonce_receipt_and_no_overrides(self):
        """Exercise real admission/CLI/receipts with only infrastructure effects mocked."""
        fixture = pilot_case(self)
        source = fixture.fresh_case(software=False, delete=True)
        original = source.read_bytes()

        def child(_argv, **kwargs):
            output = io.StringIO()
            with mock.patch.dict(os.environ, kwargs['env'], clear=True), redirect_stdout(output):
                code = fixture.invoke(installed_runtime=True, source=source, cli=True)
            return _mock_process(code, output.getvalue().encode(), b'')
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(run_tests_module.subprocess, 'Popen', side_effect=child) as popen, \
                mock.patch.object(run_tests_module.os, 'killpg', side_effect=ProcessLookupError):
            result = run_tests_module.run_single_test(str(source), {},
                                                       base_path_override=str(fixture.base))
        self.assertTrue(result['success'], result)
        self.assertEqual(result['execution_contract'], 'canonical-v3')
        self.assertIn(result['run_id'], result['receipt_path'])
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
        self.assertEqual(popen.call_args.kwargs['env']['CONTINUUM_PILOT_RUN_ID'], result['run_id'])
        self.assertEqual(popen.call_args.args[0][2], str(source))
        self.assertEqual(source.read_bytes(), original)

    def test_manifest_selects_private_copy_with_actual_admission_and_current_cli_receipt(self):
        fixture = pilot_case(self)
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

    def test_child_rejects_private_profile_changed_after_selection(self):
        """The handoff must cover the profile that passed public-case comparison."""
        fixture = pilot_case(self)
        selection = fixture.fresh_case()
        source = selection.with_name("operator-copy.yaml")
        profile = selection.with_name("operator-env.yaml")
        document = yaml.safe_load(selection.read_bytes())
        environment = Path(document["use"]["environment"])
        profile.write_bytes(environment.read_bytes())
        document["use"]["environment"] = str(profile)
        source.write_text(yaml.safe_dump(document))
        manifest = {"experiments": {str(selection): {"experiment": str(source)}}}
        prepare = run_tests_module.test_utils.prepare_canonical_case

        def change_profile(*args, **kwargs):
            modified = yaml.safe_load(profile.read_bytes())
            modified["provider"]["config"]["guest_release"] = "22.04"
            profile.write_text(yaml.safe_dump(modified))
            return prepare(*args, **kwargs)

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                run_tests_module.test_utils, "prepare_canonical_case", change_profile
            ),
            mock.patch.object(
                run_tests_module.subprocess, "Popen", return_value=_mock_process(1)
            ) as child,
            mock.patch.object(run_tests_module.os, "killpg", side_effect=ProcessLookupError),
        ):
            run_tests_module.run_single_test(str(selection), {}, manifest=manifest)
        child.assert_called_once()
        with (
            mock.patch.dict(os.environ, child.call_args.kwargs["env"], clear=True),
            mock.patch(
                "modules.pilot_execution.prepare_invocation", side_effect=AssertionError
            ) as admit,
            self.assertLogs(level="ERROR") as errors,
        ):
            self.assertEqual(continuum.cli(child.call_args.args[0][2:]), 1)
        admit.assert_not_called()
        self.assertIn("expected lock differs", errors.output[0])

    def test_operational_child_records_source_changes_without_losing_results(self):
        """Keep the original outcome and both source identities even if the checkout changed."""
        row = {"success": True, "execution_time": 1.0, "success_reason": "ok"}
        with mock.patch.dict(os.environ, {"CONTINUUM_OPERATIONAL_PASS": "pass-id"}), \
                mock.patch.object(run_tests_module.test_utils, "validate_canonical_admissions"), \
                mock.patch.object(run_tests_module, "_run_single_test", return_value=row), \
                mock.patch("scripts.test.static_audit.clean_revision", side_effect=["a"*40, None]):
            results = run_tests_module.run_tests(["case"], {})
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        launch = results[0]["operational"]
        self.assertEqual(launch["pass_id"], "pass-id")
        self.assertEqual(launch["revision"], "a"*40)
        self.assertIsNone(launch["final_revision"])
        self.assertLessEqual(launch["started_ns"], launch["finished_ns"])

    def test_operational_child_binds_the_extended_report_before_each_start(self):
        """Each command records the extended report present before that command starts."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            directory = root / run_tests_module.static_audit.REPORTS
            directory.mkdir(parents=True)
            report = directory / "cloud_static_audit_extended_100.json"
            report.write_bytes(b"original")
            (directory / "cloud_static_audit_200.json").write_bytes(b"routine")

            def child(*_args, **_kwargs):
                report.write_bytes(b"changed")
                return {"success": True, "execution_time": 1.0, "success_reason": "ok"}

            with (
                mock.patch.dict(os.environ, {"CONTINUUM_OPERATIONAL_PASS": "pass-id"}),
                mock.patch.object(run_tests_module, "PROJECT_ROOT", root),
                mock.patch.object(run_tests_module.test_utils, "validate_canonical_admissions"),
                mock.patch.object(run_tests_module, "_run_single_test", side_effect=child),
                mock.patch.object(
                    run_tests_module.static_audit, "clean_revision", return_value=None
                ),
            ):
                rows = run_tests_module.run_tests(["case", "another"], {})
            self.assertEqual([row["operational"]["audit_sha256"] for row in rows], [
                "sha256:" + hashlib.sha256(raw).hexdigest() for raw in (b"original", b"changed")
            ])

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
                fixture = pilot_case(self)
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
                    mock.patch.object(run_tests_module.test_utils, 'discover_config_files',
                                      return_value=list(fixtures)), \
                    mock.patch.object(run_tests_module.subprocess, 'Popen', side_effect=child), \
                    mock.patch.object(run_tests_module.os, 'killpg', side_effect=ProcessLookupError), \
                    redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                run_tests_module.main()
            self.assertEqual(stopped.exception.code, 0)
            self.assertEqual(children, list(fixtures))
            for fixture in fixtures.values():
                self.assertCountEqual(
                    fixture.python_events, [guest.name for guest in fixture.deployment.bindings],
                )
            report, = (root / 'reports').glob('test_results_*.json')
            results = json.loads(report.read_bytes())
            self.assertEqual((results['total_tests'], results['passed']), (3, 3))
            self.assertTrue(all('deployment_state' in item for item in results['results']))

    def test_later_invalid_composed_input_refuses_every_child_before_seed(self):
        for problem in ("missing", "malformed", "base", "output", "owner-shape"):
            with self.subTest(problem=problem):
                selections, entries = [], {}
                for _index in range(3):
                    fixture = pilot_case(self)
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

    def test_public_runner_cases_require_a_private_mapping_before_launch(self):
        """Neither direct execution nor the CLI can fall back to a public template."""
        utils = run_tests_module.test_utils
        root = Path(__file__).resolve().parents[2]
        cases = [root / path for paths in utils.OPERATIONAL_CASES.values() for path in paths]
        for case in (*cases, utils.NETWORK_CASE, utils.MONITORING_CASE):
            with self.subTest(case=case.name), mock.patch.object(subprocess, "Popen") as popen:
                for manifest in (None, {'experiments': {str(case): {'experiment': str(case)}}}):
                    result = run_tests_module.run_single_test(str(case), {}, manifest=manifest)
                    self.assertFalse(result["success"])
                    self.assertIn("private experiment", result["error"])
                with (
                    mock.patch.object(sys, "argv", ["run_tests.py", "--config", str(case)]),
                    mock.patch.object(sys, "stderr", new_callable=io.StringIO) as error,
                    self.assertRaises(SystemExit) as exc,
                ):
                    run_tests_module.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("private experiment", error.getvalue())
                self.assertNotIn("Traceback", error.getvalue())
                popen.assert_not_called()

    def test_canonical_input_change_or_legacy_criteria_refuses_launch(self):
        """Disallow silent input rewriting and legacy evidence-policy substitution."""
        for kind in ('override', 'criteria', 'nested-network', 'nested-markers', 'malformed'):
            with self.subTest(kind=kind):
                fixture = pilot_case(self)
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

    def test_legacy_evidence_criteria_are_rejected_even_for_software(self):
        """A stale requirement must never turn into an unchecked success."""
        fixture = pilot_case(self)
        source = fixture.fresh_case(software=True)
        config = {'success_detection': {'infra_only_override': {
            'require_network_validation_results': True}}}
        with mock.patch.object(run_tests_module.subprocess, 'Popen') as popen:
            result = run_tests_module.run_single_test(str(source), config)
        popen.assert_not_called()
        self.assertFalse(result['success'])
        self.assertIn('migrated evidence criteria', result['error'])

    def test_invalid_mapped_provider_input_is_an_actionable_cli_error(self):
        """Neither YAML syntax nor malformed fields should escape as a traceback."""
        fixture = pilot_case(self)
        source = fixture.fresh_case()
        private = fixture.root / "private.yaml"
        manifest = fixture.root / "manifest.json"
        manifest.write_text(json.dumps({"experiments": {
            str(source): {"experiment": str(private)},
        }}), encoding="utf-8")
        for document in ("invalid: [", source.read_text(encoding="utf-8") + "benchmark: []\n"):
            private.write_text(document, encoding="utf-8")
            with (
                self.subTest(document=document[:20]),
                mock.patch.object(sys, "argv", ["run_tests.py", "--config", str(source),
                                               "--provider", "qemu", "--manifest", str(manifest)]),
                mock.patch.object(run_tests_module, "run_tests",
                                  side_effect=AssertionError("unexpected launch")) as launch,
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as error,
                self.assertRaises(SystemExit) as exc,
            ):
                run_tests_module.main()
            self.assertEqual(exc.exception.code, 2)
            self.assertIn(str(private), error.getvalue())
            self.assertNotIn("Traceback", error.getvalue())
            launch.assert_not_called()

    def test_single_config_cannot_ignore_a_mismatched_provider(self):
        """An explicit provider filter also applies to the single-input CLI."""
        fixture = pilot_case(self)
        source = fixture.fresh_case()
        with (
            mock.patch.object(sys, "argv", ["run_tests.py", "--config", str(source),
                                           "--provider", "aws"]),
            mock.patch.object(run_tests_module, "run_tests",
                              side_effect=AssertionError("unexpected launch")) as launch,
            mock.patch.object(sys, "stderr", new_callable=io.StringIO) as error,
            self.assertRaises(SystemExit) as exc,
        ):
            run_tests_module.main()
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("provider aws", error.getvalue())
        launch.assert_not_called()

    def test_delete_request_must_match_the_composed_experiment(self):
        """The runner must never rewrite the input to force teardown."""
        fixture = pilot_case(self)
        source = fixture.fresh_case(delete=False)
        original = source.read_bytes()
        with mock.patch.object(subprocess, "Popen") as popen:
            result = run_tests_module.run_single_test(
                str(source), {}, delete_on_exit=True, base_path_override=str(fixture.base)
            )
        popen.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("no overrides", result["error"])
        self.assertEqual(source.read_bytes(), original)

    def test_legacy_lock_fails_provider_selection_and_cannot_launch(self):
        """Do not skip broken locks or rewrite them as runnable experiments."""
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "invalid.yaml"
            path.write_text(
                "kind: ContinuumExperimentLock\nnormalized_config:\n"
                "  provider: {name: qemu, config: {}}\n"
                "  run: {targets: [infrastructure], dry_run: false}\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                run_tests_module.test_utils.discover_config_files([tempdir], [], provider="qemu")
            with mock.patch.object(subprocess, "Popen") as popen:
                result = run_tests_module.run_single_test(str(path), {}, base_path_override=tempdir)
            self.assertFalse(result["success"])
            self.assertIn("normalized_config: unexpected key", result["error"])
            popen.assert_not_called()
            self.assertEqual(list(Path(tempdir).iterdir()), [path])


class RunnerProcessTests(unittest.TestCase):
    """Isolate process ownership and cancellation from admission and receipt parsing."""

    def setUp(self):
        helpers = run_tests_module.test_utils
        self.enterContext(mock.patch.object(
            helpers, "resolve_canonical_case", return_value=({"experiment": "config.yaml"}, None)
        ))
        self.enterContext(mock.patch.object(
            helpers, "prepare_canonical_case", side_effect=_process_context
        ))
        self.enterContext(mock.patch.object(
            helpers, "detect_canonical_success", side_effect=_process_detection
        ))
        self.enterContext(mock.patch.object(helpers, "validate_canonical_admissions"))

    def test_direct_wrapper_preserves_handlers_and_starts_a_session(self):
        previous = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        result, popen = _run_with_process(_mock_process())
        self.assertTrue(result["success"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(
            previous,
            (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)),
        )

    def test_normal_nonzero_execution_preserves_output(self):
        result, _ = _run_with_process(
            _mock_process(23, b"normal output\n", b"normal error\n"),
        )
        self.assertEqual(result["exit_code"], 23)
        self.assertEqual(result["stdout"], "normal output\n")
        self.assertEqual(result["stderr"], "normal error\n")
        self.assertFalse(result["success"])
        self.assertFalse(result["timed_out"])

    def test_failed_stream_bytes_survive_strict_preview_and_save(self):
        """Keep failed and timed-out streams exact under a strict console encoding."""
        output = b"stdout should stay private\r\n\xff"
        error = b"oops\xff\r\nsecond\nthird\nfourth"
        for timeout in (False, True):
            with self.subTest(timeout=timeout), tempfile.TemporaryDirectory() as tmp:
                process = _mock_process(23, output, error)
                if timeout:
                    process.communicate.side_effect = [
                        subprocess.TimeoutExpired(["continuum"], 0), (output, error),
                    ]
                buffer = io.BytesIO()
                with (
                    mock.patch.object(subprocess, "Popen", return_value=process),
                    mock.patch.object(os, "killpg", side_effect=ProcessLookupError),
                    io.TextIOWrapper(buffer, encoding="utf-8", errors="strict") as console,
                    redirect_stdout(console),
                ):
                    results = run_tests_module.run_tests(
                        ["config.yaml"], {"test_timeout_minutes": 0} if timeout else {},
                    )
                    console.flush()
                    preview = buffer.getvalue()
                self.assertNotIn(b"stdout should stay private", preview)
                self.assertNotIn(b"fourth", preview)
                self.assertIn(b"oops", preview)
                report = Path(run_tests_module.test_utils.save_test_results(results, tmp))
                row, = json.loads(report.read_bytes())["results"]
                self.assertFalse(row["success"])
                self.assertEqual(row["timed_out"], timeout)
                self.assertEqual(row["failure_class"], "timeout" if timeout else "nonzero_exit")
                for name, raw in (("stdout", output), ("stderr", error)):
                    self.assertEqual((report.parent / row[name + "_artifact"]).read_bytes(), raw)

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
