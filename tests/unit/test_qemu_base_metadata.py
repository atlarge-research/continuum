"""Owner-local QEMU base metadata, build and publication."""

import base64
import copy
import json
import os
import pathlib
import shlex
import sys
import tempfile
import unittest
from unittest import mock

from infrastructure.qemu import host_cache_helper
from infrastructure.qemu import qemu as qemu_module
from infrastructure import infrastructure as infrastructure_module
from infrastructure import image_registry as image_registry_module
from infrastructure import orchestration_schema
from infrastructure.machine import Machine
from tests.unit.image_fixtures import RAW_BASE_NAME, base_config, base_machine, cache_protocol


class QemuBaseImageMetadataTests(unittest.TestCase):
    @staticmethod
    def _metadata_response(config, machines, raw_base_name=None):
        raw_base_name = raw_base_name or RAW_BASE_NAME
        payload = qemu_module._expected_base_image_metadata(config, machines, raw_base_name)
        metadata = json.dumps(payload, sort_keys=True).encode("utf-8")
        return cache_protocol(
            {"status": "ok", "metadata_b64": base64.b64encode(metadata).decode("ascii")}
        )

    def test_valid_local_reuse(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            machine = Machine("local", True)
            machine.base_names = [RAW_BASE_NAME]
            machine.base_ips = ["192.0.2.20"]
            images_dir = pathlib.Path(tempdir) / ".continuum" / "images"
            images_dir.mkdir(parents=True)
            (images_dir / (RAW_BASE_NAME + ".qcow2")).write_bytes(b"qcow2")
            qemu_module._write_base_image_metadata(
                config,
                [machine],
                RAW_BASE_NAME,
                machine=machine,
            )
            original_config = copy.deepcopy(config)
            runner = mock.Mock()

            qemu_module.base_image(config, [machine], runner=runner)

            runner.run_playbook.assert_not_called()
            self.assertEqual(config, original_config)

    def test_valid_external_owner_reuse_uses_managed_ssh(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            machine = base_machine(is_local=False)
            machine.process.return_value = self._metadata_response(config, [machine])
            runner = mock.Mock()

            qemu_module.base_image(config, [machine], runner=runner)

            runner.run_playbook.assert_not_called()
            command = machine.process.call_args.args[1]
            self.assertEqual(
                shlex.split(" ".join(command))[:4],
                ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE, "check"],
            )
            self.assertEqual(
                machine.process.call_args.kwargs,
                {"ssh": machine.name, "ssh_key": False},
            )

    def test_missing_owner_artifacts_are_invalid(self):
        reasons = (
            "image missing",
            "metadata missing",
        )
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            for reason in reasons:
                with self.subTest(reason=reason):
                    machine = base_machine(is_local=False)
                    machine.process.return_value = cache_protocol(
                        {"status": "invalid", "reason": reason}
                    )
                    self.assertEqual(
                        qemu_module._base_image_cache_invalid_reason(
                            config,
                            [machine],
                            RAW_BASE_NAME,
                            machine=machine,
                        ),
                        reason,
                    )

    def test_unreadable_cache_protocol_is_rejected_without_invalidation(self):
        for reason in ("image unreadable", "metadata unreadable"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tempdir:
                machine = base_machine(is_local=False)
                machine.process.return_value = cache_protocol(
                    {"status": "invalid", "reason": reason})
                with self.assertRaises(RuntimeError):
                    qemu_module._select_base_image_rebuilds(base_config(tempdir), [machine])
                self.assertEqual(machine.process.call_count, 1)

    def test_cache_failure_preserves_real_stderr_without_synthetic_source_dump(self):
        machine = base_machine(is_local=False)
        machine.process.return_value = [[[], [
            "PermissionError: unlink /exact/cache.qcow2; operator must inspect ownership",
            qemu_module._SYNTHETIC_NONZERO_MARKER + ": embedded helper source",
        ]]]
        with self.assertRaises(RuntimeError) as raised:
            qemu_module._cleanup_base_image_cache(machine, base_config("/exact"), RAW_BASE_NAME)
        self.assertIn("/exact/cache.qcow2", str(raised.exception))
        self.assertIn("PermissionError", str(raised.exception))
        self.assertNotIn("embedded helper source", str(raised.exception))

    def test_malformed_and_non_mapping_metadata_are_invalid(self):
        payloads = (b"{", b"[]", b"not-json", b"\xff")
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            for payload in payloads:
                with self.subTest(payload=payload):
                    machine = base_machine(is_local=False)
                    machine.process.return_value = cache_protocol(
                        {
                            "status": "ok",
                            "metadata_b64": base64.b64encode(payload).decode("ascii"),
                        }
                    )
                    reason = qemu_module._base_image_cache_invalid_reason(
                        config,
                        [machine],
                        RAW_BASE_NAME,
                        machine=machine,
                    )
                    self.assertIn(reason, ("metadata malformed", "metadata invalid"))

    def test_every_schema_v1_field_mismatch_is_invalid(self):
        fields = (
            "schema_version",
            "status",
            "guest_user",
            "base_install_playbooks",
            "base_install_fingerprints",
            "base_recipe_inputs",
        )
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            for field in fields:
                with self.subTest(field=field):
                    machine = base_machine(is_local=False)
                    payload = qemu_module._expected_base_image_metadata(
                        config, [machine], RAW_BASE_NAME
                    )
                    payload[field] = "mismatch"
                    metadata = json.dumps(payload).encode("utf-8")
                    machine.process.return_value = cache_protocol(
                        {
                            "status": "ok",
                            "metadata_b64": base64.b64encode(metadata).decode("ascii"),
                        }
                    )
                    self.assertEqual(
                        qemu_module._base_image_cache_invalid_reason(
                            config,
                            [machine],
                            RAW_BASE_NAME,
                            machine=machine,
                        ),
                        "metadata %s mismatch" % (field,),
                    )

    def test_schema_version_requires_exact_integer_one(self):
        cases = (
            ("integer", 1, False),
            ("boolean", True, True),
            ("float", 1.0, True),
            ("missing", None, True),
            ("string", "1", True),
            ("unsupported", 2, True),
        )
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            for label, schema_version, invalid in cases:
                with self.subTest(label=label):
                    machine = base_machine(is_local=False)
                    payload = qemu_module._expected_base_image_metadata(
                        config, [machine], RAW_BASE_NAME
                    )
                    if label == "missing":
                        del payload["schema_version"]
                    else:
                        payload["schema_version"] = schema_version
                    metadata = json.dumps(payload).encode("utf-8")
                    machine.process.return_value = cache_protocol(
                        {
                            "status": "ok",
                            "metadata_b64": base64.b64encode(metadata).decode("ascii"),
                        }
                    )

                    reason = qemu_module._base_image_cache_invalid_reason(
                        config,
                        [machine],
                        RAW_BASE_NAME,
                        machine=machine,
                    )

                    if invalid:
                        self.assertEqual(reason, "metadata schema_version mismatch")
                    else:
                        self.assertIsNone(reason)

    def test_protocol_transport_failures_abort_instead_of_rebuilding(self):
        synthetic = "Command exited with non-zero return code 7: python3"
        results = (
            [],
            None,
            [None],
            [([],)],
            [("not a line list", [])],
            [([], "not an error list")],
            [([], []), ([], [])],
            [(["partial"], [synthetic])],
            [([], [])],
            [(["not-json"], [])],
            [([json.dumps({"protocol": qemu_module._CACHE_PROTOCOL, "status": "ok"})], [])],
            [(["one", "two"], [])],
            [([json.dumps({"protocol": qemu_module._CACHE_PROTOCOL, "status": "ok"}), ""], [])],
        )
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            for result in results:
                with self.subTest(result=result):
                    machine = base_machine(is_local=False)
                    machine.process.return_value = result
                    with self.assertRaises(RuntimeError):
                        qemu_module._base_image_cache_invalid_reason(
                            config,
                            [machine],
                            RAW_BASE_NAME,
                            machine=machine,
                        )

    def test_exact_cleanup_order_and_already_absent_paths(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            machine = Machine("local", True)
            paths = qemu_module._base_image_paths(config, RAW_BASE_NAME)
            for path in paths.values():
                pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(path).write_bytes(b"artifact")

            qemu_module._cleanup_base_image_cache(machine, config, RAW_BASE_NAME)
            qemu_module._cleanup_base_image_cache(machine, config, RAW_BASE_NAME)

            self.assertTrue(pathlib.Path(paths["user_data"]).exists())
            self.assertTrue(all(not pathlib.Path(paths[key]).exists()
                                for key in ("metadata", "image", "cloud_init")))

    def test_cleanup_paths_and_payloads_are_inert_argv_data(self):
        raw_base_name = "base $(touch SHOULD_NOT_EXIST); peer user"
        with tempfile.TemporaryDirectory(prefix="continuum cache ; ") as tempdir:
            config = base_config(tempdir)
            machine = base_machine(is_local=False, raw_base_name=raw_base_name)
            machine.process.return_value = cache_protocol({"status": "ok"})

            qemu_module._cleanup_base_image_cache(machine, config, raw_base_name)

            command = machine.process.call_args.args[1]
            decoded_command = shlex.split(" ".join(command))
            expected = qemu_module._base_image_paths(config, raw_base_name)
            self.assertEqual(decoded_command[3], "cleanup")
            self.assertEqual(
                decoded_command[4:],
                [
                    expected["metadata"],
                    expected["image"],
                    expected["cloud_init"],
                ],
            )
            self.assertNotIn("shell", machine.process.call_args.kwargs)

    def test_local_and_external_protocol_commands_have_semantic_parity(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            local = base_machine(is_local=True)
            external = base_machine(is_local=False)
            for machine in (local, external):
                machine.process.return_value = cache_protocol(
                    {"status": "invalid", "reason": "image missing"}
                )
                self.assertEqual(
                    qemu_module._base_image_cache_invalid_reason(
                        config,
                        [machine],
                        RAW_BASE_NAME,
                        machine=machine,
                    ),
                    "image missing",
                )

            self.assertEqual(
                local.process.call_args.args[1],
                shlex.split(" ".join(external.process.call_args.args[1])),
            )
            self.assertEqual(local.process.call_args.kwargs, {})
            self.assertEqual(
                external.process.call_args.kwargs,
                {"ssh": external.name, "ssh_key": False},
            )

    def test_publication_path_and_canonical_payload_are_inert_argv_data(self):
        raw_base_name = "base0_peer user;$(touch SHOULD_NOT_EXIST)"
        with tempfile.TemporaryDirectory(prefix="continuum publish ; ") as tempdir:
            config = base_config(tempdir)
            machine = base_machine(is_local=False, raw_base_name=raw_base_name)
            machine.process.return_value = cache_protocol({"status": "ok"})

            qemu_module._write_base_image_metadata(
                config,
                [machine],
                raw_base_name,
                machine=machine,
            )

            command = machine.process.call_args.args[1]
            decoded_command = shlex.split(" ".join(command))
            self.assertEqual(decoded_command[3], "publish")
            self.assertEqual(
                decoded_command[4], qemu_module._base_image_metadata_path(config, raw_base_name)
            )
            self.assertEqual(
                base64.b64decode(decoded_command[5]),
                qemu_module._canonical_base_image_metadata(
                    config,
                    [machine],
                    raw_base_name,
                ),
            )
            self.assertNotIn("shell", machine.process.call_args.kwargs)

    def test_all_participating_markers_are_invalidated_before_prepare_failure(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            first_name = "base_cloud_none_np1_mm0_0_user"
            second_name = "base_cloud_none_np1_mm0_1_user"
            valid_owner = base_machine(is_local=False, raw_base_name=first_name)
            valid_owner.name = "valid-owner"
            valid_owner.name_sanitized = "valid_owner"
            invalid_owner = base_machine(is_local=False, raw_base_name=second_name)
            invalid_owner.name = "invalid-owner"
            invalid_owner.name_sanitized = "invalid_owner"
            machines = [valid_owner, invalid_owner]
            events = []
            valid_paths = qemu_module._base_image_paths(config, first_name)
            invalid_paths = qemu_module._base_image_paths(config, second_name)
            for path in tuple(valid_paths.values()) + tuple(invalid_paths.values()):
                pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(path).write_bytes(b"cache artifact")

            def valid_process(_config, command, **_kwargs):
                operation = command[3]
                events.append("valid:%s" % (operation,))
                if operation == "check":
                    return self._metadata_response(config, machines, first_name)
                if operation == "invalidate":
                    host_cache_helper.remove_paths([valid_paths["metadata"]])
                    return cache_protocol({"status": "ok"})
                self.fail("valid peer cache files must not be deleted")

            def invalid_process(_config, command, **_kwargs):
                operation = command[3]
                events.append("invalid:%s" % (operation,))
                if operation == "check":
                    return cache_protocol({"status": "invalid", "reason": "image missing"})
                if operation == "invalidate":
                    host_cache_helper.remove_paths([invalid_paths["metadata"]])
                    return cache_protocol({"status": "ok"})
                if operation == "cleanup":
                    for path in (invalid_paths[key] for key in ("metadata", "image", "cloud_init")):
                        if os.path.exists(path):
                            os.remove(path)
                    return cache_protocol({"status": "ok"})
                self.fail("unexpected invalid-owner operation %s" % (operation,))

            valid_owner.process.side_effect = valid_process
            invalid_owner.process.side_effect = invalid_process
            runner = mock.Mock()

            def prepare_failure(*_args, **_kwargs):
                events.append("prepare")
                raise RuntimeError("stop at preparation boundary")

            runner.run_playbook.side_effect = prepare_failure
            real_fsync_parent = host_cache_helper._fsync_parent

            def durable_parent(path):
                real_fsync_parent(path)
                owner = "valid" if path == valid_paths["metadata"] else "invalid"
                events.append("%s:invalidate-durable" % (owner,))

            with mock.patch.object(
                host_cache_helper, "_fsync_parent", side_effect=durable_parent
            ):
                with self.assertRaisesRegex(RuntimeError, "preparation boundary"):
                    qemu_module.base_image(config, machines, runner=runner)

            valid_operations = [call.args[1][3] for call in valid_owner.process.call_args_list]
            invalid_operations = [call.args[1][3] for call in invalid_owner.process.call_args_list]
            self.assertEqual(valid_operations, ["check", "invalidate"])
            self.assertEqual(invalid_operations, ["check", "invalidate", "cleanup"])
            self.assertEqual(
                events,
                [
                    "valid:check",
                    "invalid:check",
                    "valid:invalidate",
                    "valid:invalidate-durable",
                    "invalid:invalidate",
                    "invalid:invalidate-durable",
                    "invalid:cleanup",
                    "prepare",
                ],
            )
            prepare_mapping = runner.run_playbook.call_args.kwargs["extra_vars"][
                "continuum_base_images_by_host"
            ]
            self.assertEqual(prepare_mapping[valid_owner.name_sanitized], [first_name])
            self.assertEqual(prepare_mapping[invalid_owner.name_sanitized], [second_name])
            self.assertFalse(pathlib.Path(valid_paths["metadata"]).exists())
            self.assertFalse(pathlib.Path(invalid_paths["metadata"]).exists())
            self.assertTrue(pathlib.Path(valid_paths["image"]).exists())
            self.assertTrue(pathlib.Path(valid_paths["cloud_init"]).exists())
            self.assertTrue(pathlib.Path(valid_paths["user_data"]).exists())
            self.assertFalse(pathlib.Path(invalid_paths["image"]).exists())
            self.assertTrue(pathlib.Path(invalid_paths["user_data"]).exists())

    def test_partial_multi_owner_invalidation_failure_prevents_prepare_and_restore(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            first_name = "base_cloud_none_np1_mm0_0_user"
            second_name = "base_cloud_none_np1_mm0_1_user"
            first_owner = base_machine(is_local=False, raw_base_name=first_name)
            second_owner = base_machine(is_local=False, raw_base_name=second_name)
            first_owner.name = "first-owner"
            second_owner.name = "second-owner"
            machines = [first_owner, second_owner]
            events = []
            first_marker = qemu_module._base_image_metadata_path(config, first_name)
            second_marker = qemu_module._base_image_metadata_path(config, second_name)
            pathlib.Path(first_marker).parent.mkdir(parents=True, exist_ok=True)
            pathlib.Path(first_marker).write_bytes(b"ready")
            pathlib.Path(second_marker).write_bytes(b"ready")

            def owner_process(owner_name, fail_invalidation):
                def process(_config, command, **_kwargs):
                    operation = command[3]
                    events.append("%s:%s" % (owner_name, operation))
                    if operation == "check":
                        return cache_protocol(
                            {"status": "invalid", "reason": "image missing"}
                        )
                    if operation == "invalidate" and fail_invalidation:
                        with mock.patch.object(
                            host_cache_helper,
                            "_fsync_parent",
                            side_effect=OSError("injected directory fsync failure"),
                        ):
                            try:
                                host_cache_helper.remove_paths([second_marker])
                            except OSError:
                                synthetic = (
                                    "Command exited with non-zero return code 7: invalidate"
                                )
                                return [([], [synthetic])]
                    if operation == "invalidate":
                        host_cache_helper.remove_paths([first_marker])
                        return cache_protocol({"status": "ok"})
                    self.fail("cleanup or publication must not run after invalidation failure")

                return process

            first_owner.process.side_effect = owner_process("first", False)
            second_owner.process.side_effect = owner_process("second", True)
            runner = mock.Mock()

            with self.assertRaisesRegex(RuntimeError, "returned nonzero"):
                qemu_module.base_image(config, machines, runner=runner)

            self.assertEqual(
                events,
                [
                    "first:check",
                    "second:check",
                    "first:invalidate",
                    "second:invalidate",
                ],
            )
            runner.run_playbook.assert_not_called()
            self.assertFalse(pathlib.Path(first_marker).exists())
            self.assertFalse(pathlib.Path(second_marker).exists())

    def test_cleanup_failure_prevents_prepare_role(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            machine = base_machine(is_local=False)
            synthetic = "Command exited with non-zero return code 1: cleanup"
            machine.process.side_effect = [
                cache_protocol({"status": "invalid", "reason": "image missing"}),
                cache_protocol({"status": "ok"}),
                [([], [synthetic])],
            ]
            runner = mock.Mock()

            with self.assertRaisesRegex(RuntimeError, "returned nonzero"):
                qemu_module.base_image(config, [machine], runner=runner)

            runner.run_playbook.assert_not_called()

    def _successful_rebuild_process(self, machine, published_operations, fail_operation=None,
                                    create_response=None, shutdown_response=None,
                                    running_names=None, events=None):
        synthetic = "Command exited with non-zero return code 9: injected"

        def process(_config, command, **kwargs):
            decoded_command = (
                shlex.split(" ".join(command)) if kwargs.get("ssh") else command
            )
            operation = (
                decoded_command[3]
                if decoded_command[:3]
                == ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE]
                else None
            )
            if events is not None and operation:
                events.append((machine.name, operation))
            if operation:
                if operation == "check":
                    return cache_protocol({"status": "invalid", "reason": "metadata missing"})
                if operation == "publish":
                    published_operations.append(operation)
                if fail_operation == operation:
                    return [(["partial"], [synthetic])]
                return cache_protocol({"status": "ok"})

            if decoded_command[0] == "virsh":
                operation = decoded_command[3]
                if events is not None:
                    events.append((machine.name, operation))
                if fail_operation == operation:
                    return [(["partial"], [synthetic])]
                display_name = (machine.base_names[0] if machine.is_local
                                else "'%s'" % machine.base_names[0])
                if operation == "create":
                    if create_response is not None:
                        return create_response
                    message = "Domain %s created from %s" % (
                        display_name,
                        decoded_command[4],
                    )
                    return [([message, ""], [])]
                if operation == "shutdown":
                    if shutdown_response is not None:
                        return shutdown_response
                    return [(["Domain %s is being shutdown" % display_name, ""], [])]
                if operation == "list":
                    return [(running_names if running_names is not None else [], [])]

            if decoded_command[:2] == ["sudo", "ln"]:
                if fail_operation == "timezone":
                    return [([], [synthetic])]
                return [([], []) for _ in kwargs.get("ssh", [])]
            if decoded_command == ["cloud-init", "status", "--wait", "--format", "json"]:
                if fail_operation == "boot":
                    return [([], [synthetic])]
                return [(['{"status":"done","extended_status":"done"}'], [])]
            if decoded_command == ["sudo", "rm", "-f", "--", "/etc/netplan/50-cloud-init.yaml"]:
                if fail_operation == "netplan":
                    return [([], [synthetic])]
                return [([], []) for _ in kwargs["ssh"]]
            if decoded_command[:2] == ["sudo", "cloud-init"]:
                if fail_operation == "cloud-init":
                    return [([], [synthetic])]
                return [([], []) for _ in kwargs.get("ssh", [])]
            self.fail("unexpected rebuild command %r" % (command,))

        return process

    def _run_rebuild(
        self,
        fail_operation=None,
        runner_failure=None,
        prefetch_failure=False,
        readiness_failure=False,
        create_response=None,
        shutdown_response=None,
        running_names=None,
    ):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        config = base_config(tempdir.name)
        install_playbook = pathlib.Path(tempdir.name) / "install.yml"
        install_playbook.write_text("---\n- hosts: base\n  tasks: []\n", encoding="utf-8")
        machine = base_machine(is_local=False)
        published = []
        machine.process.side_effect = self._successful_rebuild_process(
            machine, published, fail_operation=fail_operation, create_response=create_response,
            shutdown_response=shutdown_response,
            running_names=running_names,
        )
        runner = mock.Mock()
        self._last_rebuild = (machine, runner, published)
        if runner_failure == "prepare":
            runner.run_playbook.side_effect = RuntimeError("prepare failed")
        elif runner_failure == "common":
            runner.run_playbook.side_effect = [mock.DEFAULT, RuntimeError("common failed")]
        elif runner_failure == "install":
            runner.run_playbooks.side_effect = RuntimeError("install failed")

        prefetch_enabled = prefetch_failure
        patches = (
            mock.patch.object(
                infrastructure_module,
                "add_ssh",
                side_effect=RuntimeError("SSH readiness failed") if readiness_failure else None,
            ),
            mock.patch.object(
                image_registry_module,
                "has_prefetch_requirements",
                return_value=prefetch_enabled,
            ),
            mock.patch.object(
                image_registry_module,
                "docker_pull",
                side_effect=RuntimeError("prefetch failed") if prefetch_failure else None,
            ),
            mock.patch.object(qemu_module.time, "sleep"),
            mock.patch.object(qemu_module.config_access, "orchestrator_name", return_value=None),
        )
        install_patch = mock.patch.object(
            qemu_module,
            "_base_install_playbooks_for_base_names",
            return_value=[str(install_playbook)] if runner_failure == "install" else [],
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], install_patch:
            qemu_module.base_image(config, [machine], runner=runner)
        return machine, runner, published

    def test_base_launch_accepts_virsh_presentation_blank_lines(self):
        message = "Domain base_test created from /exact/domain.xml"
        response = Machine("local", True).process(
            {}, [sys.executable, "-c", "print(%r)" % (message + "\n",)]
        )
        self.assertEqual(response, [[[message, ""], []]])
        for output in ([message], response[0][0], ["", " \t", message, "", "\t"]):
            with self.subTest(output=output):
                _machine, _runner, published = self._run_rebuild(create_response=[[output, []]])
                self.assertEqual(published, ["publish"])

    def test_base_launch_already_accepts_quoted_domain(self):
        response = [[["Domain 'base_test' created from /exact/domain.xml", ""], []]]
        _machine, _runner, published = self._run_rebuild(create_response=response)
        self.assertEqual(published, ["publish"])

    def test_base_launch_rejects_invalid_records_and_preserves_raw_output(self):
        message = "Domain base_test created from /exact/domain.xml"
        for output in ([], ["", " \t"], [message, "unexpected"], ["wrong"],
                       [None, message], [0, message], [" " + message]):
            with self.subTest(output=output):
                with self.assertRaises(RuntimeError) as raised:
                    self._run_rebuild(create_response=[[output, []]])
                self.assertIn(repr(output), str(raised.exception))
                self.assertEqual(self._last_rebuild[2], [])

    def test_base_launch_stderr_and_nonzero_are_not_blank_normalized(self):
        message = "Domain base_test created from /exact/domain.xml"
        for error in (["warning"], [qemu_module._SYNTHETIC_NONZERO_MARKER + ": create"]):
            with self.subTest(error=error):
                with self.assertRaises(RuntimeError):
                    self._run_rebuild(create_response=[[[message, ""], error]])
                self.assertEqual(self._last_rebuild[2], [])

    def test_successful_build_confirms_shutdown_then_publishes_atomically(self):
        machine, _runner, published = self._run_rebuild()

        decoded_commands = [
            shlex.split(" ".join(call.args[1]))
            if call.kwargs.get("ssh")
            else call.args[1]
            for call in machine.process.call_args_list
        ]
        operations = [
            command[3]
            for command in decoded_commands
            if command[:3] == ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE]
        ]
        self.assertEqual(operations, ["check", "invalidate", "cleanup", "publish"])
        self.assertEqual(published, ["publish"])
        virsh_operations = [
            call.args[1][3]
            for call in machine.process.call_args_list
            if call.args[1][0] == "virsh"
        ]
        self.assertEqual(virsh_operations, ["create", "shutdown", "list"])
        cache_or_virsh_operations = [
            command[3]
            for command in decoded_commands
            if command[:3] == ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE]
            or command[0] == "virsh"
        ]
        self.assertEqual(
            cache_or_virsh_operations,
            ["check", "invalidate", "cleanup", "create", "shutdown", "list", "publish"],
        )

    def _successful_shutdown_outputs(self):
        return (
            ["Domain %s is being shutdown" % RAW_BASE_NAME],
            ["Domain '%s' is being shutdown" % RAW_BASE_NAME, ""],
            ["Arrêt du domaine demandé"], ["different successful message", "extra message"],
            [], ["", " \t"],
        )

    def test_base_shutdown_uses_state_not_success_message(self):
        message = "Domain '%s' is being shutdown" % RAW_BASE_NAME
        response = Machine("local", True).process(
            {}, [sys.executable, "-c", "print(%r)" % (message + "\n",)]
        )
        self.assertEqual(response, [[[message, ""], []]])
        for output in self._successful_shutdown_outputs() + (response[0][0],):
            with self.subTest(output=output):
                _machine, _runner, published = self._run_rebuild(shutdown_response=[[output, []]])
                self.assertEqual(published, ["publish"])

    def test_base_shutdown_rejects_nonstring_records_and_preserves_raw_output(self):
        message = "Domain %s is being shutdown" % RAW_BASE_NAME
        for output in ([None], [0], [None, message], [message, "", 42]):
            with self.subTest(output=output):
                with self.assertRaises(RuntimeError) as raised:
                    self._run_rebuild(shutdown_response=[[output, []]])
                self.assertIn(repr(output), str(raised.exception))
                self.assertEqual(self._last_rebuild[2], [])

    def test_successful_shutdown_messages_cannot_bypass_running_domain_confirmation(self):
        for output in self._successful_shutdown_outputs():
            with self.subTest(output=output):
                with mock.patch.object(qemu_module, "_BASE_SHUTDOWN_ATTEMPTS", 2):
                    with self.assertRaisesRegex(RuntimeError, "not confirmed after 2 attempts"):
                        self._run_rebuild(shutdown_response=[[output, []]],
                                          running_names=[RAW_BASE_NAME, ""])
                self.assertEqual(self._last_rebuild[2], [])
                list_calls = [call for call in self._last_rebuild[0].process.call_args_list
                              if call.args[1][:4] == ["virsh", "--connect",
                                                     "qemu:///system", "list"]]
                self.assertEqual(len(list_calls), 2)

    def test_mixed_version_owners_all_confirm_stopped_before_any_publication(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            local = base_machine(raw_base_name="base_cloud_none_np1_mm0_0_user")
            remote = base_machine(is_local=False, raw_base_name="base_cloud_none_np1_mm0_1_user")
            remote.base_ips = ["192.0.2.21"]
            events, published = [], []
            for owner in (local, remote):
                owner.process.side_effect = self._successful_rebuild_process(
                    owner, published, events=events,
                )
            patches = (
                mock.patch.object(infrastructure_module, "add_ssh"),
                mock.patch.object(image_registry_module, "has_prefetch_requirements",
                                  return_value=False),
                mock.patch.object(qemu_module.config_access, "orchestrator_name",
                                  return_value=None),
                mock.patch.object(qemu_module, "_base_install_playbooks_for_base_names",
                                  return_value=[]),
            )
            with patches[0], patches[1], patches[2], patches[3]:
                qemu_module.base_image(config, [local, remote], runner=mock.Mock())
            self.assertEqual([event for event in events if event[1] in ("list", "publish")], [
                (local.name, "list"), (remote.name, "list"),
                (local.name, "publish"), (remote.name, "publish"),
            ])
            self.assertEqual(published, ["publish", "publish"])
            for owner in (local, remote):
                confirmations = [call for call in owner.process.call_args_list
                                 if call.args[1][:4] == ["virsh", "--connect",
                                                        "qemu:///system", "list"]]
                self.assertEqual(len(confirmations), 1)
                self.assertEqual(confirmations[0].args[1], ["virsh", "--connect",
                                 "qemu:///system", "list", "--all", "--name"])
                self.assertEqual(confirmations[0].kwargs,
                                 {} if owner.is_local else {"ssh": remote.name, "ssh_key": False})

    def test_base_shutdown_stderr_and_nonzero_remain_fatal(self):
        message = "Domain %s is being shutdown" % RAW_BASE_NAME
        for error in (["warning"], [qemu_module._SYNTHETIC_NONZERO_MARKER + ": shutdown"]):
            with self.subTest(error=error):
                with self.assertRaises(RuntimeError):
                    self._run_rebuild(shutdown_response=[[[message, ""], error]])
                self.assertEqual(self._last_rebuild[2], [])

    def test_shutdown_confirmation_keeps_waiting_past_blank_presentation_records(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            machine = base_machine(is_local=False)
            selected = [(machine, RAW_BASE_NAME, "base_cloud_none_np1_mm0", "invalid")]
            machine.process.side_effect = [
                [([RAW_BASE_NAME, ""], [])], [(["", "\t"], [])],
            ]
            with mock.patch.object(qemu_module.time, "sleep") as sleep_mock:
                qemu_module._confirm_base_vms_stopped(config, selected)
            self.assertEqual(machine.process.call_count, 2)
            sleep_mock.assert_called_once()

    def test_ordinary_vm_launch_already_accepts_trailing_blank(self):
        machine = mock.Mock()
        machine.cloud_controller_names = []
        machine.cloud_names = ["vm"]
        machine.edge_names = []
        machine.endpoint_names = []
        for display_name in ("vm", "'vm'"):
            with self.subTest(display_name=display_name):
                machine.process_on_owner.return_value = [
                    (["Domain %s created from /exact/domain.xml" % display_name, ""], []),
                ]
                with mock.patch.object(qemu_module.time, "sleep"):
                    qemu_module.launch_vms({"infrastructure": {"base_path": "/exact"}}, [machine])

    def test_failed_machine_process_stages_prevent_publication(self):
        stages = (
            "create",
            "boot",
            "timezone",
            "cloud-init",
            "netplan",
            "shutdown",
            "list",
        )
        for stage in stages:
            with self.subTest(stage=stage):
                with self.assertRaises(RuntimeError):
                    self._run_rebuild(fail_operation=stage)
                self.assertEqual(self._last_rebuild[2], [])

    def test_preflight_timezone_is_reused_for_build_and_publication(self):
        timezone = "/usr/share/zoneinfo/UTC"
        with mock.patch.object(qemu_module.os, "readlink", side_effect=[timezone, OSError("changed")]) as readlink:
            machine, _runner, published = self._run_rebuild()
        readlink.assert_called_once_with("/etc/localtime")
        self.assertEqual(published, ["publish"])
        timezone_calls = [call for call in machine.process.call_args_list
                          if call.args[1][:2] == ["sudo", "ln"]]
        self.assertEqual(timezone_calls[0].args[1], ["sudo", "ln", "-sf", timezone, "/etc/localtime"])
        for call in machine.process.call_args_list:
            command = shlex.split(" ".join(call.args[1]))
            if command[:4] == ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE, "publish"]:
                payload = json.loads(base64.b64decode(command[5]))
                self.assertEqual(payload["base_recipe_inputs"]["timezone"], timezone)

    def test_failed_readiness_and_software_stages_prevent_publication(self):
        cases = (
            ({"runner_failure": "prepare"}, "prepare failed"),
            ({"readiness_failure": True}, "SSH readiness failed"),
            ({"runner_failure": "install"}, "install failed"),
            ({"runner_failure": "common"}, "common failed"),
            ({"prefetch_failure": True}, "prefetch failed"),
        )
        for case, message in cases:
            with self.subTest(case=case):
                with self.assertRaisesRegex(RuntimeError, message):
                    self._run_rebuild(**case)
                self.assertEqual(self._last_rebuild[2], [])

    def test_shutdown_confirmation_is_bounded_and_prevents_publication(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = base_config(tempdir)
            machine = base_machine(is_local=False)
            selected = [(machine, RAW_BASE_NAME, "base_cloud_none_np1_mm0", "invalid")]
            machine.process.return_value = [([RAW_BASE_NAME], [])]
            with mock.patch.object(qemu_module, "_BASE_SHUTDOWN_ATTEMPTS", 3):
                with mock.patch.object(qemu_module.time, "sleep") as sleep_mock:
                    with self.assertRaisesRegex(
                        RuntimeError, "not confirmed after 3 attempts"
                    ):
                        qemu_module._confirm_base_vms_stopped(config, selected)
            self.assertEqual(machine.process.call_count, 3)
            self.assertEqual(sleep_mock.call_count, 2)

    def test_base_image_cache_invalid_without_metadata(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = {"infrastructure": {"base_path": tempdir}, "module": {},
                      "prefetch_image_requirements": []}
            raw_base_name = "base_cloud_kubernetes_np1_mm0_0_continuum-smoke"
            images_dir = pathlib.Path(tempdir) / ".continuum" / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            (images_dir / ("%s.qcow2" % (raw_base_name))).write_text("", encoding="utf-8")

            self.assertEqual(
                qemu_module._base_image_cache_invalid_reason(config, [], raw_base_name),
                "metadata missing",
            )

    def test_base_image_cache_valid_with_matching_metadata(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = {"infrastructure": {"base_path": tempdir}, "module": {},
                      "prefetch_image_requirements": []}
            raw_base_name = "base_cloud_kubernetes_np1_mm0_0_continuum-smoke"
            images_dir = pathlib.Path(tempdir) / ".continuum" / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            (images_dir / ("%s.qcow2" % (raw_base_name))).write_bytes(b"qcow2")

            qemu_module._write_base_image_metadata(config, [], raw_base_name)

            self.assertIsNone(
                qemu_module._base_image_cache_invalid_reason(config, [], raw_base_name)
            )

    def test_infra_only_base_install_playbooks_require_resume_prep(self):
        rm_module = mock.Mock(
            base_install_playbook=mock.Mock(
                side_effect=lambda _config, tier: "playbooks/%s_base.yml" % (tier)
            )
        )
        config = {
            "mode": "cloud",
            "module": {"resource_manager": rm_module},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": False,
                }
            },
        }
        raw_base_name = "base0_continuum-smoke"
        machines = [
            mock.Mock(
                base_names=[raw_base_name],
                cloud_controller=1,
                clouds=1,
                edges=0,
                endpoints=0,
            )
        ]

        playbooks = qemu_module._base_install_playbooks_for_base_names(
            config,
            machines,
            [orchestration_schema.normalized_base_name(raw_base_name)],
        )

        self.assertEqual(playbooks, [])
        rm_module.base_install_playbook.assert_not_called()

    def test_base_image_cache_invalid_when_required_playbooks_change(self):
        with tempfile.TemporaryDirectory() as tempdir:
            repo_root = pathlib.Path(tempdir)
            for relative in ("playbooks/cloud_base.yml", "playbooks/edge_base.yml",
                             "playbooks/infrastructure/common_base_install.yml"):
                path = repo_root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("---\n- hosts: base\n  tasks: []\n", encoding="utf-8")
            config = {
                "base": tempdir,
                "prefetch_image_requirements": [],
                "mode": "cloud",
                "module": {
                    "resource_manager": mock.Mock(
                        base_install_playbook=mock.Mock(
                            side_effect=lambda _config, tier: "playbooks/%s_base.yml" % (tier)
                        )
                    )
                },
                "infrastructure": {"base_path": tempdir},
                "domains": {
                    "run": {
                        "targets": ["infrastructure"],
                        "prepare_for_resume": True,
                    }
                },
            }
            raw_base_name = "base0_continuum-smoke"
            images_dir = pathlib.Path(tempdir) / ".continuum" / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            (images_dir / ("%s.qcow2" % (raw_base_name))).write_bytes(b"qcow2")
            machines = [
                mock.Mock(
                    base_names=[raw_base_name],
                    cloud_controller=1,
                    clouds=1,
                    edges=0,
                    endpoints=1,
                )
            ]
            (images_dir / ("%s.meta.json" % (raw_base_name))).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "ready",
                        "guest_user": orchestration_schema.guest_login_name(raw_base_name),
                        "base_install_playbooks": [],
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                qemu_module._base_image_cache_invalid_reason(config, machines, raw_base_name),
                "metadata base_install_playbooks mismatch",
            )

    def test_base_image_cache_invalid_when_base_install_role_changes(self):
        with tempfile.TemporaryDirectory() as tempdir:
            repo_root = pathlib.Path(tempdir)
            playbook_path = repo_root / "playbooks/resource_manager/k8s_base_install.yml"
            playbook_path.parent.mkdir(parents=True)
            playbook_path.write_text(
                "---\n- hosts: base_cloud\n  roles:\n    - role: containerd_setup\n",
                encoding="utf-8",
            )
            role_task_path = (
                repo_root
                / "roles/resource_manager/containerd_setup/tasks/main.yml"
            )
            role_task_path.parent.mkdir(parents=True)
            role_task_path.write_text("---\n- debug:\n    msg: old\n", encoding="utf-8")
            defaults = role_task_path.parents[1] / "defaults/main.yml"
            defaults.parent.mkdir()
            copied_config = repo_root / "config.toml"
            copied_config.write_text("# copied containerd config\n", encoding="utf-8")
            common = repo_root / "playbooks/infrastructure/common_base_install.yml"
            common.parent.mkdir(parents=True)
            common.write_text("---\n- hosts: base\n  tasks: []\n", encoding="utf-8")
            defaults.write_text(
                '---\nrm_containerd_setup_config_src: "%s"\n' % copied_config,
                encoding="utf-8",
            )

            config = {
                "base": tempdir,
                "mode": "cloud",
                "module": {
                    "resource_manager": mock.Mock(
                        base_install_playbook=mock.Mock(
                            return_value="playbooks/resource_manager/k8s_base_install.yml"
                        )
                    )
                },
                "infrastructure": {"base_path": tempdir},
                "prefetch_image_requirements": [],
                "domains": {
                    "software": {"modules": [
                        {"id": "rm", "type": "kubernetes", "config": {"kube_version": "v1.27.0"}}
                    ]},
                    "run": {
                        "targets": ["infrastructure"],
                        "prepare_for_resume": True,
                    }
                },
            }
            raw_base_name = "base0_continuum-smoke"
            images_dir = pathlib.Path(tempdir) / ".continuum" / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            (images_dir / ("%s.qcow2" % (raw_base_name))).write_bytes(b"qcow2")
            machines = [
                mock.Mock(
                    base_names=[raw_base_name],
                    cloud_controller=1,
                    clouds=1,
                    edges=0,
                    endpoints=1,
                )
            ]
            (images_dir / ("%s.meta.json" % (raw_base_name))).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "ready",
                        "guest_user": orchestration_schema.guest_login_name(raw_base_name),
                        "base_install_playbooks": [
                            "playbooks/resource_manager/k8s_base_install.yml"
                        ],
                        "base_install_fingerprints": [],
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                qemu_module._base_image_cache_invalid_reason(
                    config,
                    machines,
                    raw_base_name,
                ),
                "metadata base_install_fingerprints mismatch",
            )

    def test_common_base_install_hosts_target_only_rebuilt_tiers(self):
        self.assertEqual(
            qemu_module._common_base_install_hosts_for_base_names(
                ["base_cloud_kubeedge_np1", "base_edge_kubeedge_np1"]
            ),
            "base_cloud:base_edge",
        )

    def test_common_base_install_hosts_falls_back_for_legacy_base_names(self):
        self.assertEqual(
            qemu_module._common_base_install_hosts_for_base_names(["base0_continuum-smoke"]),
            "base",
        )
