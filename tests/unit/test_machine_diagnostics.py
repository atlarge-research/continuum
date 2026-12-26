"""Machine command construction and diagnostics for processes, Docker and Ansible."""

import contextlib
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from infrastructure.qemu import qemu as qemu_module
from infrastructure import ansible as infrastructure_ansible
from infrastructure import machine as machine_module
from infrastructure.machine import Machine
from resource_manager.endpoint import endpoint as endpoint_module


class MachineProcessDiagnosticsTests(unittest.TestCase):
    SSH_NOTICE = (
        "Warning: Permanently added 'node3,192.168.1.103' (ECDSA) "
        "to the list of known hosts."
    )
    CACHE_RESPONSE = b'{"protocol":"continuum-qemu-cache-v1","status":"ok","metadata_b64":"e30="}\n'

    @staticmethod
    def _ssh_config():
        """Use inert paths and prohibit retries in notice-only transport fixtures."""
        return {
            "ssh_known_hosts_file": "/inert-fixture/known_hosts",
            "ssh_strict_host_key_checking": "accept-new",
            "ssh_transient_retries": 0,
            "ssh_auth_retries": 0,
        }

    @staticmethod
    @contextlib.contextmanager
    def _mock_process(stdout, stderr, returncode=0):
        """Keep transport parsing real while prohibiting external fixture effects."""
        process = mock.Mock(returncode=returncode)
        process.communicate.return_value = (stdout, stderr)
        with (
            mock.patch.object(machine_module.subprocess, "Popen", return_value=process) as popen,
            mock.patch.object(machine_module.subprocess, "run", side_effect=AssertionError),
            mock.patch.object(machine_module.time, "sleep", side_effect=AssertionError),
        ):
            yield popen
            popen.assert_called_once()

    @staticmethod
    def _cache_check(machine, config):
        """Exercise the strict cache protocol through the real transport boundary."""
        return qemu_module._host_cache_operation(  # pylint: disable=protected-access
            machine,
            config,
            "check",
            ["/inert-fixture/base.meta.json", "/inert-fixture/base.qcow2"],
            ({"protocol", "status", "metadata_b64"},),
        )

    def test_managed_ssh_acceptance_notice_allows_cache_protocol_response(self):
        """An accepted host must not prevent a valid remote cache response."""
        machine = Machine("owner@node3", False)
        with self._mock_process(
            self.CACHE_RESPONSE, (self.SSH_NOTICE + "\r\n").encode("utf-8")
        ) as popen, self.assertLogs(level="INFO") as logs:
            response = self._cache_check(machine, self._ssh_config())

        self.assertEqual(response, {
            "protocol": "continuum-qemu-cache-v1", "status": "ok", "metadata_b64": "e30=",
        })
        self.assertIn(self.SSH_NOTICE, "\n".join(logs.output))
        argv = popen.call_args.args[0]
        destination_index = argv.index("owner@node3")
        self.assertEqual(argv[0], "ssh")
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ControlPath=none"):
            self.assertLess(argv.index(option), destination_index)
        self.assertFalse(any(argument.startswith("UserKnownHostsFile=") for argument in argv))
        self.assertFalse(any("LogLevel" in argument for argument in argv))
        self.assertFalse(popen.call_args.kwargs["shell"])

    def test_managed_ssh_acceptance_notice_is_logged_and_removed_from_stderr(self):
        """Supported accepted-host notices leave stdout intact and remain logged."""
        notices = (
            self.SSH_NOTICE + "\r",
            self.SSH_NOTICE,
            "Warning: Permanently added 'node3' (ED25519) to the list of known hosts.",
        )
        for notice in notices:
            with self.subTest(notice=notice), self._mock_process(
                b"unchanged stdout\n", (notice + "\n").encode("utf-8")
            ), self.assertLogs(level="INFO") as logs:
                result = Machine("owner@node3", False).process(
                    self._ssh_config(), ["fixture-command"], ssh="owner@node3", ssh_key=False
                )
                self.assertEqual(result, [[["unchanged stdout"], []]])
                self.assertIn(notice.rstrip("\r"), "\n".join(logs.output))

    def test_managed_ssh_notice_removes_only_accepted_lines_and_preserves_real_errors(self):
        """Real stderr retains its content, order and duplicates and stays fatal."""
        stderr = ("real error\r\n" + self.SSH_NOTICE + "\r\nreal error\r\n\n").encode("utf-8")
        with self._mock_process(self.CACHE_RESPONSE, stderr):
            result = Machine("owner@node3", False).process(
                self._ssh_config(), ["fixture-command"], ssh="owner@node3", ssh_key=False
            )
        self.assertEqual(result[0][1], ["real error\r", "real error\r", ""])
        with self._mock_process(self.CACHE_RESPONSE, stderr):
            with self.assertRaisesRegex(RuntimeError, "failed: real error"):
                self._cache_check(Machine("owner@node3", False), self._ssh_config())

    def test_managed_ssh_preserves_unrelated_warnings_and_notice_lookalikes(self):
        """Partial, foreign-target and unrelated warnings remain command errors."""
        errors = (
            "Warning: remote command warning",
            "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!",
            "Host key verification failed.",
            self.SSH_NOTICE.replace("node3,", "node30,"),
            self.SSH_NOTICE.replace("node3,", "different-node,"),
            "prefix " + self.SSH_NOTICE,
            self.SSH_NOTICE + " suffix",
            self.SSH_NOTICE + "\r\r",
            self.SSH_NOTICE.replace("192.168.1.103", ""),
            self.SSH_NOTICE.replace(" (ECDSA)", " (ECDSA warning)"),
            self.SSH_NOTICE.replace("known hosts.", "known hosts!"),
            self.SSH_NOTICE.replace("Permanently added", "Permanently\nadded"),
        )
        for error in errors:
            with self.subTest(error=error), self._mock_process(
                self.CACHE_RESPONSE, (error + "\n").encode("utf-8")
            ):
                result = Machine("owner@node3", False).process(
                    self._ssh_config(), ["fixture-command"], ssh="owner@node3", ssh_key=False
                )
                self.assertEqual(result[0][1], error.split("\n"))
            with self.subTest(cache_error=error), self._mock_process(
                self.CACHE_RESPONSE, (error + "\n").encode("utf-8")
            ):
                with self.assertRaisesRegex(RuntimeError, "QEMU cache check.*failed:"):
                    self._cache_check(Machine("owner@node3", False), self._ssh_config())

    def test_local_and_local_ssh_bypass_preserve_notice_stderr(self):
        """Filtering applies only when this invocation actually used managed SSH."""
        for ssh in (None, "owner@node3"):
            with self.subTest(ssh=ssh), self._mock_process(
                self.CACHE_RESPONSE, (self.SSH_NOTICE + "\r\n").encode("utf-8")
            ) as popen:
                result = Machine("owner@node3", True).process(
                    self._ssh_config(), ["fixture-command"], ssh=ssh, ssh_key=False
                )
                self.assertEqual(result[0][1], [self.SSH_NOTICE + "\r"])
                self.assertEqual(popen.call_args.args[0], ["fixture-command"])
        with self._mock_process(self.CACHE_RESPONSE, (self.SSH_NOTICE + "\n").encode("utf-8")):
            with self.assertRaisesRegex(RuntimeError, "failed: Warning: Permanently added"):
                self._cache_check(Machine("owner@node3", True), self._ssh_config())

    def test_nonzero_ssh_preserves_notice_and_nonzero_marker(self):
        """Valid-looking stdout cannot hide an actual failed SSH return code."""
        for returncode in (7, 255):
            with self.subTest(returncode=returncode), self._mock_process(
                self.CACHE_RESPONSE, (self.SSH_NOTICE + "\r\n").encode("utf-8"), returncode
            ):
                result = Machine("owner@node3", False).process(
                    self._ssh_config(), ["fixture-command"], ssh="owner@node3", ssh_key=False
                )
                self.assertEqual(result[0][1][0], self.SSH_NOTICE + "\r")
                self.assertEqual(len(result[0][1]), 2)
                self.assertIn("non-zero return code %s:" % returncode, result[0][1][1])
            with self.subTest(cache_returncode=returncode), self._mock_process(
                self.CACHE_RESPONSE, (self.SSH_NOTICE + "\n").encode("utf-8"), returncode
            ):
                with self.assertRaisesRegex(RuntimeError, "command returned nonzero"):
                    self._cache_check(Machine("owner@node3", False), self._ssh_config())

    def test_nonzero_failed_stdout_keeps_existing_marker_exception_and_notice(self):
        """The existing FAILED! marker exception must not hide nonzero notices."""
        with self._mock_process(b"FAILED! fixture\n", self.SSH_NOTICE.encode("utf-8"), 7):
            result = Machine("owner@node3", False).process(
                self._ssh_config(), ["fixture-command"], ssh="owner@node3", ssh_key=False
            )
        self.assertEqual(result, [[["FAILED! fixture"], [self.SSH_NOTICE]]])

    def test_managed_notice_does_not_relax_cache_protocol_validation(self):
        """Removing a transport notice cannot validate a malformed helper response."""
        cases = (
            (b"", "expected one protocol response"),
            (self.CACHE_RESPONSE * 2, "expected one protocol response"),
            (b"not-json\n", "malformed protocol response"),
            (b"[]\n", "malformed protocol mapping"),
            (b'{"protocol":"continuum-qemu-cache-v1","status":"ok"}\n',
             "malformed protocol mapping"),
            (b'{"protocol":"wrong","status":"ok","metadata_b64":"e30="}\n',
             "protocol mismatch"),
        )
        for stdout, message in cases:
            with self.subTest(stdout=stdout), self._mock_process(
                stdout, (self.SSH_NOTICE + "\r\n").encode("utf-8")
            ):
                with self.assertRaisesRegex(RuntimeError, message):
                    self._cache_check(Machine("owner@node3", False), self._ssh_config())

    def test_incomplete_ssh_batch_stops_before_any_command(self):
        """Unpaired commands must never fall back to execution on the local host."""
        machine = Machine("local", True)
        first, second = "guest@192.0.2.1", "guest@192.0.2.2"
        with mock.patch.object(machine_module.subprocess, "Popen") as launch:
            launch.return_value.communicate.return_value = (b"", b"")
            launch.return_value.returncode = 0
            self.assertEqual(machine.process({}, [], ssh=[]), [])
            for count, targets in (
                (1, []), (3, [first, second]), (2, [first, second, first]),
                (2, [first, None]), (2, [first, " "]), (2, [first, "bad\0target"]),
            ):
                with self.subTest(count=count, targets=targets):
                    with self.assertRaisesRegex(ValueError, "SSH"):
                        machine.process({}, [["hostname"]] * count, ssh=targets, ssh_key=False)
                    launch.assert_not_called()

    def test_ssh_broadcast_preserves_destinations_and_command_order(self):
        """Accept both one command per guest and multiple commands for one guest."""
        first, second = "guest@192.0.2.1", "guest@192.0.2.2"
        for commands, targets, expected in (
            (["hostname"], [first, second], [(first, "hostname"), (second, "hostname")]),
            ([["one"], ["two"]], (first,), [(first, "one"), (first, "two")]),
            ([["one"], ["two"]], [first, second], [(first, "one"), (second, "two")]),
        ):
            with self.subTest(targets=targets), mock.patch.object(
                machine_module.subprocess, "Popen",
            ) as launch:
                launch.return_value.communicate.return_value = (b"ok", b"")
                launch.return_value.returncode = 0
                Machine("local", True).process({}, commands, ssh=targets, ssh_key=False)
                self.assertEqual(
                    [call.args[0][-3:] for call in launch.call_args_list],
                    [["--", target, command] for target, command in expected],
                )

    def test_guest_key_failure_cannot_trigger_repair_or_hide_behind_a_retry(self):
        """Host identity failures take precedence over authentication and transport errors."""
        message = "Host key verification failed. Permission denied. Connection closed."
        with tempfile.TemporaryDirectory() as directory:
            trust = pathlib.Path(directory) / "known_hosts"
            trust.write_bytes(b"existing trust\n")
            config = {"ssh_known_hosts_file": str(trust)}
            with self._mock_process(b"", message.encode(), returncode=255):
                output, errors = Machine("local", True).process(
                    config, ["hostname"], ssh="guest@192.0.2.1", ssh_key=False,
                )[0]
            self.assertEqual(output, [])
            self.assertIn(message, errors)
            self.assertEqual(trust.read_bytes(), b"existing trust\n")

    def test_remote_command_failure_is_not_an_ssh_retry(self):
        """A command can report its own permission or network error after doing work."""
        for code, error in (
            (1, "cannot write result: Permission denied"), (7, "Connection refused"),
        ):
            with self.subTest(code=code), self._mock_process(
                b"already started", error.encode(), returncode=code,
            ):
                output, errors = Machine("local", True).process(
                    {}, ["job"], ssh="guest@192.0.2.1", ssh_key=False,
                )[0]
                self.assertEqual(output, ["already started"])
                self.assertEqual(errors[0], error)
                self.assertIn(f"non-zero return code {code}:", errors[1])

    def test_ssh_retry_leaves_successful_peer_and_result_order_intact(self):
        """Retry only the failed guest while preserving the original batch order."""
        first, second = "guest@192.0.2.1", "guest@192.0.2.2"
        children = [mock.Mock(returncode=code) for code in (255, 0, 0)]
        children[0].communicate.return_value = (b"", b"Permission denied (publickey).")
        children[1].communicate.return_value = (b"second", b"")
        children[2].communicate.return_value = (b"first", b"")
        with (
            mock.patch.object(machine_module.subprocess, "Popen", side_effect=children) as launch,
            mock.patch.object(machine_module.time, "sleep") as sleep,
            self.assertLogs(level="WARNING"),
        ):
            results = Machine("local", True).process(
                {}, ["hostname"], ssh=[first, second], ssh_key=False,
            )
        hosts = [call.args[0][-2] for call in launch.call_args_list]
        self.assertEqual(hosts, [first, second, first])
        self.assertEqual(results, [[["first"], []], [["second"], []]])
        sleep.assert_called_once()

    def test_managed_ssh_keeps_configured_host_key_policy(self):
        """Guest transport keeps the configured policy and run-scoped host keys."""
        config = self._ssh_config()
        config["ssh_strict_host_key_checking"] = "yes"
        with self._mock_process(b"ok\n", b"") as popen:
            result = Machine("owner@node3", False).process(
                config, ["fixture-command"], ssh="guest@192.0.2.2", ssh_key=False
            )
        self.assertEqual(result, [[["ok"], []]])
        argv = popen.call_args.args[0]
        self.assertLess(argv.index("StrictHostKeyChecking=yes"), argv.index("guest@192.0.2.2"))
        self.assertIn("UserKnownHostsFile=/inert-fixture/known_hosts", argv)

    def test_worker_hardware_check_rejects_host_key_failure_without_repair(self):
        """Fail before provisioning when the worker key is missing or changed."""
        config = self._ssh_config()
        config["infrastructure"] = {"provider": "qemu"}
        worker = Machine("owner@node3", False)
        with (
            self._mock_process(b"", b"Host key verification failed.\n", returncode=255) as popen,
            self.assertLogs(level="ERROR") as logs,
            self.assertRaises(SystemExit),
        ):
            worker.check_hardware(config)

        self.assertIn("StrictHostKeyChecking=yes", popen.call_args.args[0])
        self.assertIn("Host key verification failed.", "\n".join(logs.output))

    def test_check_hardware_uses_local_lscpu_directly(self):
        machine = Machine("local", True)
        machine.process = mock.Mock(
            return_value=[
                (
                    ["CPU(s):              8", "Thread(s) per core:  2"],
                    [],
                )
            ]
        )

        machine.check_hardware({"infrastructure": {"provider": "qemu"}})

        machine.process.assert_called_once_with(
            {"infrastructure": {"provider": "qemu"}},
            ["lscpu"],
        )
        self.assertEqual(machine.cores, 4)

    def test_check_hardware_uses_managed_ssh_for_external_machine(self):
        machine = Machine("matthijs@node3", False)
        config = {
            "infrastructure": {"provider": "qemu"},
            "ssh_known_hosts_file": "/tmp/continuum-known-hosts",
        }
        machine.process = mock.Mock(
            return_value=[
                (
                    ["CPU(s):              32", "Thread(s) per core:  2"],
                    [],
                )
            ]
        )

        machine.check_hardware(config)

        machine.process.assert_called_once_with(
            config,
            ["lscpu"],
            ssh="matthijs@node3",
            ssh_key=False,
        )
        self.assertEqual(machine.cores, 16)

    def test_process_surfaces_silent_nonzero_return_code(self):
        machine = Machine("local", True)

        result = machine.process({}, ["false"])[0]

        self.assertEqual(result[0], [])
        self.assertEqual(len(result[1]), 1)
        self.assertIn("non-zero return code 1", result[1][0])
        self.assertIn("false", result[1][0])

    def test_process_appends_nonzero_return_code_to_warning_stderr(self):
        machine = Machine("local", True)

        result = machine.process({}, [["sh", "-c", "printf '[WARNING]: test\\n' >&2; exit 7"]])[0]

        self.assertEqual(result[0], [])
        self.assertEqual(len(result[1]), 2)
        self.assertEqual(result[1][0], "[WARNING]: test")
        self.assertIn("non-zero return code 7", result[1][1])


class MachineProcessCommandShapeTests(unittest.TestCase):
    @staticmethod
    def _echo_argv(tokens):
        return [
            sys.executable,
            "-c",
            "import json, sys; print(json.dumps(sys.argv[1:]))",
            *tokens,
        ]

    def test_flat_argv_preserves_ansible_tokens_with_whitespace(self):
        machine = Machine("local", True)
        tokens = [
            "ansible-playbook",
            "-i",
            "/tmp/inventory path",
            "site.yml",
            "--extra-vars",
            '{"label": "batch one"}',
            "",
            '"quoted token"',
        ]

        output, error = machine.process({}, self._echo_argv(tokens))[0]

        self.assertEqual(error, [])
        self.assertEqual(json.loads(output[0]), tokens)

    def test_flat_argv_does_not_interpret_shell_syntax(self):
        machine = Machine("local", True)
        with tempfile.TemporaryDirectory() as tempdir:
            sentinel = pathlib.Path(tempdir) / "shell-interpreted"
            token = "$(touch %s)" % (sentinel,)

            output, error = machine.process({}, self._echo_argv([token]))[0]

            self.assertEqual(error, [])
            self.assertEqual(json.loads(output[0]), [token])
            self.assertFalse(sentinel.exists())

    def test_nested_argv_commands_return_separate_ordered_results(self):
        machine = Machine("local", True)
        commands = [
            [sys.executable, "-c", "print('first')"],
            [sys.executable, "-c", "print('second')"],
        ]

        results = machine.process({}, commands)

        self.assertEqual(results, [[['first'], []], [['second'], []]])

    def test_string_shell_and_empty_command_compatibility(self):
        machine = Machine("local", True)

        self.assertEqual(machine.process({}, None), [])
        self.assertEqual(machine.process({}, []), [])
        self.assertEqual(
            machine.process({}, "printf string-command"),
            [[['string-command'], []]],
        )
        self.assertEqual(
            machine.process({}, "printf left' ' && printf right", shell=True),
            [[['left right'], []]],
        )
        self.assertEqual(
            machine.process({}, ["printf first", "printf second"], shell=True),
            [[['first'], []], [['second'], []]],
        )


class EndpointDockerStartDiagnosticsTests(unittest.TestCase):
    class _FakeMachine:
        def __init__(self, results):
            self.results = results
            self.calls = []

        def process(self, config, commands, ssh=None):
            self.calls.append({"config": config, "commands": commands, "ssh": ssh})
            return self.results

    def test_docker_container_status_command_uses_remote_shell_quotes(self):
        command = endpoint_module._DOCKER_CONTAINER_STATUS_COMMAND

        self.assertEqual(
            command,
            'docker container ls -a --format "{{.ID}}: {{.Status}} {{.Names}}"',
        )
        self.assertNotIn("\\\"", command)

    def test_docker_start_allows_pull_progress_with_container_id(self):
        stderr = [
            "Unable to find image '192.168.1.104:5000/image:latest' locally\n"
            "latest: Pulling from image\n"
            "Digest: sha256:abc\n"
            "Status: Downloaded newer image for 192.168.1.104:5000/image:latest\n"
            "WARNING: Your kernel does not support swap limit capabilities or the "
            "cgroup is not mounted. Memory limited without swap."
        ]

        self.assertFalse(endpoint_module._docker_start_stderr_is_fatal(["abc123"], stderr))

    def test_docker_start_treats_daemon_error_as_fatal_even_with_output(self):
        stderr = ["docker: Error response from daemon: pull access denied for image."]

        self.assertTrue(endpoint_module._docker_start_stderr_is_fatal(["abc123"], stderr))

    def test_docker_start_requires_container_id_before_accepting_stderr(self):
        stderr = ["WARNING: Your kernel does not support swap limit capabilities."]

        self.assertTrue(endpoint_module._docker_start_stderr_is_fatal([], stderr))

    def test_remove_existing_endpoint_containers_ignores_absent_container(self):
        machine = self._FakeMachine(
            [([], ["Error: No such container: cloud0_endpoint0"])]
        )

        endpoint_module._remove_existing_endpoint_containers(
            {},
            [machine],
            ["cloud0_endpoint0"],
            sshs=["endpoint0@192.168.100.4"],
        )

        self.assertEqual(
            machine.calls[0]["commands"],
            [["docker", "container", "rm", "--force", "cloud0_endpoint0"]],
        )
        self.assertEqual(machine.calls[0]["ssh"], ["endpoint0@192.168.100.4"])

    def test_remove_existing_endpoint_containers_fails_on_real_error(self):
        machine = self._FakeMachine([([], ["permission denied"])])

        with self.assertRaises(SystemExit):
            endpoint_module._remove_existing_endpoint_containers(
                {},
                [machine],
                ["cloud0_endpoint0"],
                sshs=["endpoint0@192.168.100.4"],
            )


class AnsibleCheckOutputDiagnosticsTests(unittest.TestCase):
    RESCUED_PLAY = [
        "TASK [Download from the primary endpoint] ************************************",
        "fatal: [vm_1]: FAILED! => ",
        "    msg: fixture unavailable",
        "TASK [Download from the fallback endpoint] ***********************************",
        "changed: [vm_1]",
        "",
        "PLAY RECAP *********************************************************************",
        "vm_1                       : ok=49   changed=30   unreachable=0    failed=0"
        "    skipped=4    rescued=1    ignored=0   ",
        "",
    ]

    def test_scoped_success_logs_only_the_complete_recap_in_native_order(self):
        """Keep both final rows in the success log without task values or warning contents."""
        header = self.RESCUED_PLAY[-3]
        first = self.RESCUED_PLAY[-2].replace("rescued=1", "rescued=0").rstrip()
        second = first.replace("vm_1", "vm_2")
        stdout = ["TASK [private] ===========", "secret value", "", header, second, first, ""]
        stderr = ["[WARNING]: Could not match supplied host pattern, ignoring: edges"]
        with self.assertLogs(level="DEBUG") as logged:
            infrastructure_ansible.check_output((stdout, stderr), expected_hosts=("vm_1", "vm_2"))
        self.assertEqual(logged.output, [f"INFO:root:{header}\n{second}\n{first}"])
        with self.assertLogs(level="ERROR") as logged, self.assertRaises(SystemExit):
            infrastructure_ansible.check_output(
                (stdout[:-2], stderr), expected_hosts=("vm_1", "vm_2")
            )
        self.assertIn("Invalid or missing Ansible recap", logged.output[0])
        self.assertNotIn("secret value", "\n".join(logged.output))

    def test_scoped_zero_status_still_requires_exact_host_outcomes(self):
        """A missing, ambiguous or incomplete final recap cannot prove success."""
        header = self.RESCUED_PLAY[-3]
        row = self.RESCUED_PLAY[-2].replace("rescued=1", "rescued=0")
        other = row.replace("vm_1", "vm_2")
        for stdout in (
            [], ["skipping: no hosts matched"], [header], [row], [header, other],
            [header, row, other], [header, row, row], [header, header, row],
            ["PLAY RECAP", header, row], [header, row, "footer"],
            [header, "vm_1 : ok=1 failed=0"], [header, row.replace("ignored=0", "ignored=1")],
            [header, self.RESCUED_PLAY[-2]], ["...ignoring", header, row],
            ["fatal: [vm_1]: F\x1b[31mAILED! =>", header, row],
        ):
            with (self.subTest(stdout=stdout), self.assertLogs(level="ERROR"),
                  self.assertRaises(SystemExit)):
                infrastructure_ansible.check_output((stdout, []), expected_hosts=("vm_1",))
        with self.assertLogs(level="ERROR"), self.assertRaises(SystemExit):
            infrastructure_ansible.check_output(
                ([header, row], []), expected_hosts=("vm_1", "vm_2"),
            )

    def test_scoped_software_rejects_an_incomplete_zero_status_play(self):
        """The normal execution path supplies the admitted aliases even without rescue."""
        executor = mock.Mock()
        row = self.RESCUED_PLAY[-2].replace("rescued=1", "rescued=0")
        executor.process.return_value = [([self.RESCUED_PLAY[-3], row], [])]
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "play.yml").write_text("---\n[]\n", encoding="utf-8")
            runner = infrastructure_ansible.AnsibleRunner(
                {"base": directory, "infrastructure": {"base_path": directory}}, (executor,),
            )
            with self.assertLogs(level="ERROR"), self.assertRaises(SystemExit):
                runner.run_scoped_playbook("play.yml", "/private/inventory", ("vm_1", "vm_2"),
                                           "/private/known_hosts")

    def test_scoped_recap_accepts_a_rescued_failure_for_the_exact_host(self):
        output = self.RESCUED_PLAY
        infrastructure_ansible.check_output(
            (output, []), expected_hosts=("vm_1",), allow_rescued=True,
        )
        for hosts in ((), ("vm_1",)):
            with (self.subTest(hosts=hosts), self.assertLogs(level="ERROR") as logged,
                  self.assertRaises(SystemExit)):
                infrastructure_ansible.check_output((output, []), expected_hosts=hosts)
            self.assertIn("msg: fixture unavailable", "\n".join(logged.output))

    def test_failed_or_unreachable_hosts_are_never_warning_continuations(self):
        """A warning or successful rescue must not mask another host's failure."""
        clean = "vm_1 : ok=2 changed=0 unreachable=0 failed=0 skipped=0 rescued=0 ignored=0"
        for failure in ("vm_2 : ok=1 changed=0 unreachable=1 failed=0",
                        "vm_2 : ok=1 changed=0 unreachable=0 failed=11",
                        "fatal: [vm_2]: UNREACHABLE! => connection failed"):
            for output, error in (
                (["PLAY RECAP ****", failure, clean], []),
                ([failure, *self.RESCUED_PLAY], []),
                ([clean], ["[WARNING]: retry", failure]),
                (self.RESCUED_PLAY, ["[WARNING]: retry", failure]),
            ):
                with (self.subTest(failure=failure, error=error), self.assertLogs(level="ERROR"),
                      self.assertRaises(SystemExit)):
                    infrastructure_ansible.check_output(
                        (output, error), expected_hosts=("vm_1",), allow_rescued=True,
                    )

    def test_scoped_playbook_checks_native_status_even_after_rescue(self):
        stdout = "\n".join(self.RESCUED_PLAY).encode()
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "play.yml").write_text("---\n[]\n")
            runner = infrastructure_ansible.AnsibleRunner(
                {"base": directory, "infrastructure": {"base_path": directory}},
                (Machine("owner@node3", True),),
            )
            arguments = ("play.yml", "/private/inventory", ("vm_1",), "/private/known_hosts")
            with MachineProcessDiagnosticsTests._mock_process(stdout, b"", 0) as popen:
                runner.run_scoped_playbook(*arguments, allow_rescued=True)
            self.assertEqual(popen.call_args.kwargs["env"]["ANSIBLE_NOCOLOR"], "1")
            self.assertEqual(popen.call_args.kwargs["env"]["ANSIBLE_FORCE_COLOR"], "0")
            with (
                MachineProcessDiagnosticsTests._mock_process(stdout, b"", 3),
                self.assertLogs(level="ERROR") as logged,
                self.assertRaises(SystemExit),
            ):
                runner.run_scoped_playbook(*arguments, allow_rescued=True)
            self.assertIn("non-zero return code 3", "\n".join(logged.output))
            with (
                MachineProcessDiagnosticsTests._mock_process(stdout, b"", 0),
                self.assertLogs(level="ERROR"),
                self.assertRaises(SystemExit),
            ):
                runner.run_scoped_playbook(*arguments)

    def test_scoped_recap_rejects_unreconciled_failure_evidence(self):
        output = self.RESCUED_PLAY
        row = output[-2]
        cases = (
            (output[:-3], ("vm_1",)),
            (output, ("vm_2",)),
            (output, ("vm_1", "vm_2")),
            (output + [row], ("vm_1",)),
            (output + [row.replace("vm_1", "vm_2")], ("vm_1",)),
            (output + ["unexpected footer"], ("vm_1",)),
            ([output[-3], *output], ("vm_1",)),
            (["fatal: [vm_1]: FAILED! =>", *output], ("vm_1",)),
            (["fatal: [vm_2]: FAILED! =>", *output], ("vm_1",)),
            (["fatal: [vm_1]: UNREACHABLE! =>", *output], ("vm_1",)),
            (["...ignoring", *output], ("vm_1",)),
            (["    msg: unknown FAILED! marker", *output], ("vm_1",)),
        )
        for field in ("failed", "unreachable", "ignored", "rescued"):
            bad_row = row.replace(f"{field}={int(field == 'rescued')}",
                                  f"{field}={0 if field == 'rescued' else 1}")
            cases += ((output[:-2] + [bad_row], ("vm_1",)),)
        for candidate, hosts in cases:
            with self.subTest(candidate=candidate, hosts=hosts), self.assertLogs(
                level="ERROR"
            ), self.assertRaises(SystemExit):
                infrastructure_ansible.check_output(
                    (candidate, []), expected_hosts=hosts, allow_rescued=True,
                )

    def test_long_failure_keeps_fatal_diagnostic_and_recap_in_both_error_branches(self):
        output = ([f'completed task {index}' for index in range(100)]
                  + ['fatal: [vm_1]: FAILED!', 'stderr: actual failed-task diagnostic']
                  + [f'compiler output {index}' for index in range(200)]
                  + ['PLAY RECAP', 'vm_1: failed=1'])
        for error in ([], ['nonwarning transport error']):
            with self.subTest(error=error):
                with self.assertLogs(level='ERROR') as logged, self.assertRaises(SystemExit):
                    infrastructure_ansible.check_output((output, error))
                text = '\n'.join(logged.output)
                self.assertIn('fatal: [vm_1]: FAILED!', text)
                self.assertIn('stderr: actual failed-task diagnostic', text)
                self.assertIn('PLAY RECAP', text)
                self.assertIn('vm_1: failed=1', text)
                self.assertNotIn('compiler output 100', text)
                self.assertLessEqual(len(text.splitlines()), 90)

    def test_short_failed_task_output_is_kept_complete(self):
        output = ['fatal: [vm_1]: FAILED!', 'stderr: actual diagnostic', 'PLAY RECAP']
        with self.assertLogs(level='ERROR') as logged, self.assertRaises(SystemExit):
            infrastructure_ansible.check_output((output, []))
        for line in output:
            self.assertIn(line, '\n'.join(logged.output))

    def test_check_output_accepts_wrapped_ansible_warning_blocks(self):
        stderr_lines = [
            "[WARNING]: Module remote_tmp /root/.continuum-ansible/tmp did",
            "not exist and was created with a mode of 0700, this may cause issues",
            "when running as another user.",
            "[WARNING]: Could not match supplied host pattern, ignoring: edges",
        ]

        infrastructure_ansible.check_output((["PLAY RECAP"], stderr_lines))

    def test_check_output_accepts_ansible_core_221_deprecation_blocks(self):
        """Successful Core 2.21 output can mix warnings, deprecations and source frames."""
        stderr_lines = [
            "[WARNING]: Deprecation warnings can be disabled by setting "
            "`deprecation_warnings=False` in ansible.cfg.",
            "[DEPRECATION WARNING]: ansible.builtin.apt_key has been deprecated. "
            "Use deb822_repository instead. This feature will be removed from "
            "ansible-core version 2.25.",
            "Origin: /mnt/sdc/matthijs/.continuum-br23-firstslice-20261114/source/roles/"
            "resource_manager/containerd_setup/tasks/main.yml:9:3",
            "",
            "7",
            "8 - name: Install Docker apt signing key",
            "9   ansible.builtin.apt_key:",
            "    ^ column 3",
            "",
            "[WARNING]: Could not match supplied host pattern, ignoring: base_edge",
            "[DEPRECATION WARNING]: Importing 'to_native' from 'ansible.module_utils._text' "
            "is deprecated. This feature will be removed from ansible-core version 2.24.",
            "[DEPRECATION WARNING]: INJECT_FACTS_AS_VARS default to `True` is deprecated, "
            "top-level facts will not be auto injected after the change. "
            "This feature will be removed from ansible-core version 2.24.",
            "Origin: /mnt/sdc/matthijs/.continuum-br23-firstslice-20261114/source/roles/"
            "resource_manager/k8s_prereqs/tasks/main.yml:52:9",
            "",
            "50 - name: Disable swap when enabled",
            "51   ansible.builtin.command: swapoff -a",
            "52   when: ansible_swaptotal_mb > 0",
            "           ^ column 9",
            "",
            'Use `ansible_facts["fact_name"]` (no `ansible_` prefix) instead.',
            "",
            "[WARNING]: Module remote_tmp /root/.continuum-ansible-matthijs/tmp did not "
            "exist and was created with a mode of 0700, this may cause issues when running "
            "as another user. To avoid this, create the remote_tmp dir with the correct "
            "permissions manually",
        ]

        infrastructure_ansible.check_output(
            (["PLAY RECAP", "base_cloud: ok=25 changed=18 unreachable=0 failed=0"], stderr_lines)
        )

    def test_check_output_rejects_failures_after_deprecation_warning(self):
        """A deprecation block must not swallow a subsequent command failure."""
        warning_lines = [
            "[DEPRECATION WARNING]: ansible.builtin.apt_key has been deprecated.",
            "This feature will be removed from ansible-core version 2.25.",
        ]
        failure_lines = [
            "[ERROR]: Task failed: module failure",
            "ERROR! the playbook could not be found",
            "fatal: [node]: FAILED! => msg=boom",
            "Traceback (most recent call last):",
            "Command exited with non-zero return code 2: ansible-playbook example.yml",
        ]
        for failure_line in failure_lines:
            with self.subTest(failure_line=failure_line):
                with self.assertRaises(SystemExit) as raised, self.assertLogs(level="ERROR"):
                    infrastructure_ansible.check_output(
                        (["PLAY RECAP"], warning_lines + [failure_line])
                    )
                self.assertEqual(raised.exception.code, 1)

    def test_check_output_rejects_stdout_failure_with_deprecation_warning(self):
        """Warning-only stderr must not hide a failed playbook reported on stdout."""
        with self.assertRaises(SystemExit) as raised, self.assertLogs(level="ERROR"):
            infrastructure_ansible.check_output(
                (
                    ["fatal: [node]: FAILED! => msg=boom"],
                    ["[DEPRECATION WARNING]: ansible.builtin.apt_key has been deprecated."],
                )
            )
        self.assertEqual(raised.exception.code, 1)

    def test_check_output_logs_stdout_context_for_synthetic_nonzero_failure(self):
        stdout_lines = [
            "PLAY [Example]",
            "TASK [Launch jobs]",
            "fatal: [node]: FAILED! => msg=boom",
        ]
        stderr_lines = [
            "Command exited with non-zero return code 2: ansible-playbook -i inventory example.yml"
        ]

        with (
            self.assertRaises(SystemExit),
            mock.patch.object(infrastructure_ansible.logging, "error") as mock_error,
        ):
            infrastructure_ansible.check_output((stdout_lines, stderr_lines))

        logged = mock_error.call_args.args[0]
        self.assertIn("Ansible command failed.", logged)
        self.assertIn("stdout:", logged)
        self.assertIn("TASK [Launch jobs]", logged)
        self.assertIn("fatal: [node]: FAILED! => msg=boom", logged)
        self.assertIn("stderr:", logged)
        self.assertIn("non-zero return code 2", logged)

    def test_check_output_logs_failed_playbook_output(self):
        stdout_lines = [
            "PLAY [Example]",
            "TASK [Launch jobs]",
            "fatal: [node]: FAILED! => msg=boom",
        ]

        with (
            self.assertRaises(SystemExit),
            mock.patch.object(infrastructure_ansible.logging, "error") as mock_error,
        ):
            infrastructure_ansible.check_output((stdout_lines, []))

        logged = mock_error.call_args.args[0]
        self.assertIn("Ansible playbook reported FAILED!", logged)
        self.assertIn("TASK [Launch jobs]", logged)
        self.assertIn("fatal: [node]: FAILED! => msg=boom", logged)
