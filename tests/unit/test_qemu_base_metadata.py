"""Owner-local QEMU base metadata, build and publication."""

import base64
import json
import pathlib
import shlex
import tempfile
import unittest
from unittest import mock

from infrastructure.qemu import host_cache_helper
from infrastructure.qemu import qemu as qemu_module
from infrastructure import orchestration_schema
from tests.unit.image_fixtures import RAW_BASE_NAME, base_config, base_machine, cache_protocol


class QemuBaseImageMetadataTests(unittest.TestCase):
    _last_rebuild_events: list[tuple[str, str]]

    @staticmethod
    def _pinned_config(base_path, machines, playbooks=()):
        config = base_config(base_path)
        config.update(
            tmp_dir=base_path,
            ssh_pinned_host_keys=True,
            ssh_known_hosts_file=str(pathlib.Path(base_path) / "known_hosts"),
            qemu_owner_roots={owner.name: base_path for owner in machines if not owner.is_local},
            qemu_base_recipes={name: qemu_module.BaseRecipe(playbooks, {})
                               for owner in machines for name in owner.base_names},
        )
        return config

    def _local_cache_process(self, _config, command):
        self.assertEqual(command[:3], ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE])
        operation, *paths = command[3:]
        if operation == "check":
            return cache_protocol(host_cache_helper.check(*paths))
        if operation == "publish":
            host_cache_helper.publish(*paths)
        elif operation == "cleanup":
            host_cache_helper.remove_paths(paths)
        else:
            self.fail(f"Unexpected local cache operation {operation}")
        return cache_protocol({"status": "ok"})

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
            machine = base_machine()
            machine.process.side_effect = self._local_cache_process
            config = self._pinned_config(tempdir, [machine])
            images_dir = pathlib.Path(tempdir) / ".continuum" / "images"
            images_dir.mkdir(parents=True)
            (images_dir / (RAW_BASE_NAME + ".qcow2")).write_bytes(b"qcow2")
            qemu_module._write_base_image_metadata(
                config,
                [machine],
                RAW_BASE_NAME,
                machine=machine,
            )
            original_config = self._pinned_config(tempdir, [machine])
            runner = mock.Mock()

            qemu_module.base_image(config, [machine], runner=runner)

            runner.run_playbook.assert_not_called()
            self.assertEqual(config, original_config)

    def test_valid_external_owner_reuse_uses_managed_ssh(self):
        with tempfile.TemporaryDirectory() as tempdir:
            machine = base_machine(is_local=False)
            config = self._pinned_config(tempdir, [machine])
            machine.process.return_value = self._metadata_response(config, [machine])
            machine.process_on_owner.return_value = [([], [])]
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
            self.assertEqual(machine.process.call_count, 1)
            workspace = pathlib.Path(tempdir) / ".continuum"
            self.assertEqual(machine.process_on_owner.call_args_list, [
                mock.call(config, ["rm", "-f", "--", str(workspace / filename)],
                          timeout_seconds=30)
                for filename in (f"user_data_{RAW_BASE_NAME}.yml",
                                 f"network_config_{RAW_BASE_NAME}.yml")
            ])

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
            machine = base_machine()
            machine.process.side_effect = self._local_cache_process
            paths = qemu_module._base_image_paths(config, RAW_BASE_NAME)
            for path in paths.values():
                pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(path).write_bytes(b"artifact")

            qemu_module._cleanup_base_image_cache(machine, config, RAW_BASE_NAME)
            qemu_module._cleanup_base_image_cache(machine, config, RAW_BASE_NAME)

            eligible = [paths[key] for key in ("metadata", "image", "cloud_init")]
            self.assertEqual([call.args[1][4:] for call in machine.process.call_args_list],
                             [eligible, eligible])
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

    def test_failed_prepare_preserves_valid_peer_cache(self):
        """A rebuild failure cannot invalidate a hit on a different physical owner."""
        with tempfile.TemporaryDirectory() as tempdir:
            valid = base_machine(raw_base_name="base_cloud_none_np1_mm0_0_user")
            rebuild = base_machine(is_local=False, raw_base_name="base_cloud_none_np1_mm0_1_user")
            machines = [valid, rebuild]
            config = self._pinned_config(tempdir, machines)
            valid_paths = qemu_module._base_image_paths(config, valid.base_names[0])
            invalid_paths = qemu_module._base_image_paths(config, rebuild.base_names[0])
            for paths in (valid_paths, invalid_paths):
                for key in ("metadata", "image", "cloud_init"):
                    path = pathlib.Path(paths[key])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"cache artifact")
            valid.process.return_value = self._metadata_response(
                config, [valid], valid.base_names[0],
            )
            rebuild.process_on_owner.return_value = [([], [])]
            events = []

            def rebuild_process(_config, command, **_kwargs):
                operation = command[3]
                events.append(operation)
                if operation == "check":
                    return cache_protocol({"status": "invalid", "reason": "image missing"})
                if operation == "invalidate":
                    self.assertEqual(command[4:], [invalid_paths["metadata"]])
                elif operation == "cleanup":
                    self.assertEqual(
                        command[4:],
                        [invalid_paths[key] for key in ("metadata", "image", "cloud_init")],
                    )
                else:
                    self.fail(f"Unexpected invalid-owner operation {operation}")
                host_cache_helper.remove_paths(command[4:])
                return cache_protocol({"status": "ok"})

            def prepare_failure(*_args, **_kwargs):
                events.append("prepare")
                raise RuntimeError("stop at preparation boundary")

            rebuild.process.side_effect = rebuild_process
            runner = mock.Mock()
            runner.run_playbook.side_effect = prepare_failure
            with self.assertRaisesRegex(RuntimeError, "preparation boundary"):
                qemu_module.base_image(config, machines, runner=runner)

            self.assertEqual([call.args[1][3] for call in valid.process.call_args_list], ["check"])
            valid.process_on_owner.assert_not_called()
            self.assertEqual(events, ["check", "invalidate", "cleanup", "prepare"])
            runner.run_playbook.assert_called_once_with(
                "playbooks/infrastructure/qemu_prepare_base.yml",
                inventory="machine",
                extra_vars={"continuum_base_images_by_host": {
                    rebuild.name_sanitized: rebuild.base_names,
                }},
            )
            for key in ("metadata", "image", "cloud_init"):
                self.assertEqual(pathlib.Path(valid_paths[key]).read_bytes(), b"cache artifact")
                self.assertFalse(pathlib.Path(invalid_paths[key]).exists())

    def test_invalidation_failure_prevents_owner_prepare_and_preserves_unvisited_peer(self):
        """Stop on failed marker removal before preparing this owner or visiting the next."""
        with tempfile.TemporaryDirectory() as tempdir:
            first = base_machine(raw_base_name="base_cloud_none_np1_mm0_0_user")
            peer = base_machine(is_local=False, raw_base_name="base_cloud_none_np1_mm0_1_user")
            machines = [first, peer]
            config = self._pinned_config(tempdir, machines)
            first_marker, peer_marker = (
                pathlib.Path(qemu_module._base_image_metadata_path(config, owner.base_names[0]))
                for owner in machines
            )
            first_marker.parent.mkdir(parents=True)
            for marker in (first_marker, peer_marker):
                marker.write_bytes(b"ready")
            runner = mock.Mock()

            def fail_invalidation(_config, command):
                operation = command[3]
                if operation == "check":
                    return cache_protocol({"status": "invalid", "reason": "image missing"})
                self.assertEqual(operation, "invalidate")
                self.assertEqual(command[4:], [str(first_marker)])
                try:
                    host_cache_helper.remove_paths(command[4:])
                except OSError:
                    return [([], ["Command exited with non-zero return code 7: invalidate"])]
                raise AssertionError("Injected invalidation failure did not occur")

            first.process.side_effect = fail_invalidation
            failure = OSError("injected fsync failure")
            with (
                mock.patch.object(host_cache_helper, "_fsync_parent", side_effect=failure),
                mock.patch.object(host_cache_helper, "_report_failure") as report,
            ):
                with self.assertRaisesRegex(RuntimeError, "returned nonzero"):
                    qemu_module.base_image(config, machines, runner=runner)

            report.assert_called_once_with("fsync parent after unlink", str(first_marker), failure)
            self.assertEqual(
                [call.args[1][3] for call in first.process.call_args_list], ["check", "invalidate"],
            )
            runner.run_playbook.assert_not_called()
            peer.process.assert_not_called()
            peer.process_on_owner.assert_not_called()
            self.assertFalse(first_marker.exists())
            self.assertEqual(peer_marker.read_bytes(), b"ready")

    def test_cleanup_failure_prevents_prepare_role(self):
        with tempfile.TemporaryDirectory() as tempdir:
            machine = base_machine(is_local=False)
            config = self._pinned_config(tempdir, [machine])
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

    @staticmethod
    def _write_base_trust(config, owners):
        pathlib.Path(config["ssh_known_hosts_file"]).write_text(
            "".join(f"{owner.base_ips[0]} ssh-ed25519 test-key\n" for owner in owners)
            + "192.0.2.99 ssh-ed25519 unrelated-key\n",
            encoding="ascii",
        )

    def _stub_rebuild(self, config, owner, events, *, fail_operation=None, create_response=None,
                      shutdown_response=None, running_names=None, keep_uuid=False):
        name, = owner.base_names
        ip, = owner.base_ips
        login = orchestration_schema.guest_login_name(name)
        uuid = "00000000-0000-0000-0000-%012x" % int(ip.rsplit(".", 1)[1])
        paths = qemu_module._base_image_paths(config, name)
        known_hosts = pathlib.Path(config["ssh_known_hosts_file"])
        seed = pathlib.Path(paths["cloud_init"])
        domain_xml = (
            f"<domain><name>{name}</name><uuid>{uuid}</uuid><devices>"
            f"<disk type='file'><source file='{paths['image']}'/><target dev='vda'/></disk>"
            f"<disk type='file'><source file='{seed}'/><target dev='vdb'/></disk>"
            "</devices></domain>"
        )

        if owner.is_local:
            seed.parent.mkdir(parents=True, exist_ok=True)
            seed.write_bytes(b"seed")
        owner.cloud_controller_names = []
        owner.cloud_names = []
        owner.edge_names = []
        owner.endpoint_names = []
        live = False
        stopped = False
        synthetic = "Command exited with non-zero return code 9: injected"

        def process_owner(_config, command, *, timeout_seconds):
            self.assertEqual(timeout_seconds, 30)
            if command[:3] == ["rm", "-f", "--"]:
                if command[3] == str(seed):
                    events.append((owner.name, "retire seed"))
                else:
                    workspace = pathlib.Path(config["infrastructure"]["base_path"]) / ".continuum"
                    self.assertIn(command[3], [
                        str(workspace / f"user_data_{name}.yml"),
                        str(workspace / f"network_config_{name}.yml"),
                    ])
                return [([], [])]
            if command[:3] == ["/usr/bin/realpath", "-m", "--"]:
                self.assertEqual(command[3:], [paths["image"], str(seed)])
                return [(command[3:], [])]
            self.assertEqual(command[:3], ["virsh", "--connect", "qemu:///system"])
            if command[3:] in (["list", "--all", "--uuid"],
                               ["list", "--all", "--transient", "--uuid"]):
                if stopped:
                    events.append((owner.name, "confirm UUID"))
                return [([uuid] if live else [], [])]
            self.assertEqual(command[3:], ["dumpxml", uuid])
            return [([domain_xml], [])]

        def virsh(command):
            nonlocal live, stopped
            operation = command[3]
            events.append((owner.name, operation))
            if fail_operation == operation:
                return [(["partial"], [synthetic])]
            if operation == "create":
                live = True
                display_name = name if owner.is_local else f"'{name}'"
                return create_response or [
                    ([f"Domain {display_name} created from {command[4]}", ""], []),
                ]
            if operation == "shutdown":
                self.assertEqual(command[4:], [uuid])
                stopped = True
                live = keep_uuid
                return shutdown_response or [([], [])]
            if operation == "list":
                self.assertEqual(command[4:], ["--all", "--name"])
                return [(running_names or [], [])]
            raise AssertionError(f"Unexpected virsh operation {operation}")

        def guest(active_config, command, target):
            if command[:2] == ["sudo", "ln"]:
                self.assertEqual(target, [f"{login}@{ip}"])
                return [([], [synthetic] if fail_operation == "timezone" else [])]
            self.assertEqual(target, f"{login}@{ip}")
            self.assertTrue(active_config["ssh_pinned_host_keys"])
            self.assertIn(f"{ip} ", known_hosts.read_text(encoding="ascii"))
            if command == ["hostname"]:
                events.append((owner.name, "verify hostname"))
                hostname = "wrong-peer" if fail_operation == "readiness" else name.replace("_", "")
                return [([hostname], [])]
            if command == ["cloud-init", "status", "--wait", "--format", "json"]:
                if fail_operation == "boot":
                    return [([], [synthetic])]
                return [(['{"status":"done","extended_status":"done"}'], [])]
            if command[:4] == ["sudo", "-n", "sh", "-c"]:
                events.append((owner.name, "seal"))
                return [([], [synthetic] if fail_operation == "seal" else [])]
            raise AssertionError(f"Unexpected guest command {command!r}")

        def process(active_config, command, **kwargs):
            if kwargs.get("ssh") == owner.name:
                self.assertEqual(kwargs, {"ssh": owner.name, "ssh_key": False})
                command = shlex.split(" ".join(command))
            if command[:3] == ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE]:
                operation = command[3]
                events.append((owner.name, operation))
                if operation == "check":
                    return cache_protocol({"status": "invalid", "reason": "metadata missing"})
                if operation == "publish":
                    self.assertEqual(command[4], paths["metadata"])
                    self.assertFalse(live)
                    self.assertTrue(stopped)
                    self.assertNotIn(f"{ip} ", known_hosts.read_text(encoding="ascii"))
                    if owner.is_local:
                        self.assertFalse(seed.exists())
                    else:
                        self.assertIn((owner.name, "retire seed"), events)
                return cache_protocol({"status": "ok"})

            if command[:3] == ["virsh", "--connect", "qemu:///system"]:
                return virsh(command)
            return guest(active_config, command, kwargs["ssh"])

        owner.process.side_effect = process
        owner.process_on_owner.side_effect = process_owner

    def _run_rebuild(self, *, fail_operation=None, runner_failure=None, create_response=None,
                     shutdown_response=None, running_names=None, keep_uuid=False):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        machine = base_machine(is_local=False)
        playbooks = (("playbooks/infrastructure/common_base_install.yml",)
                     if runner_failure == "install" else ())
        config = self._pinned_config(tempdir.name, [machine], playbooks)
        self._write_base_trust(config, [machine])
        events = []
        self._stub_rebuild(
            config, machine, events, fail_operation=fail_operation, create_response=create_response,
            shutdown_response=shutdown_response, running_names=running_names, keep_uuid=keep_uuid,
        )
        runner = mock.Mock()
        installer = None
        self._last_rebuild_events = events
        if runner_failure == "prepare":
            runner.run_playbook.side_effect = RuntimeError("prepare failed")
        elif runner_failure == "common":
            runner.run_playbook.side_effect = [mock.DEFAULT, RuntimeError("common failed")]
        elif runner_failure == "install":
            installer = mock.Mock(side_effect=RuntimeError("install failed"))

        with mock.patch.object(qemu_module.time, "sleep"):
            qemu_module.base_image(config, [machine], runner=runner, base_installer=installer)
        return machine, [event for _, event in events]

    def _assert_not_published(self):
        operations = [event for _, event in self._last_rebuild_events]
        self.assertNotIn("publish", operations)
        self.assertNotIn("retire seed", operations)

    def test_base_launch_accepts_virsh_presentation_blank_lines(self):
        message = "Domain base_test created from /exact/domain.xml"
        for output in ([message], [message, ""], ["", " \t", message, "", "\t"]):
            with self.subTest(output=output):
                _machine, operations = self._run_rebuild(create_response=[[output, []]])
                self.assertEqual(operations[-1], "publish")

    def test_base_launch_already_accepts_quoted_domain(self):
        response = [[["Domain 'base_test' created from /exact/domain.xml", ""], []]]
        _machine, operations = self._run_rebuild(create_response=response)
        self.assertEqual(operations[-1], "publish")

    def test_base_launch_rejects_invalid_records_and_preserves_raw_output(self):
        message = "Domain base_test created from /exact/domain.xml"
        for output in ([], ["", " \t"], [message, "unexpected"], ["wrong"],
                       [None, message], [0, message], [" " + message]):
            with self.subTest(output=output):
                with self.assertRaises(RuntimeError) as raised:
                    self._run_rebuild(create_response=[[output, []]])
                self.assertIn(repr(output), str(raised.exception))
                self._assert_not_published()

    def test_base_launch_stderr_and_nonzero_are_not_blank_normalized(self):
        message = "Domain base_test created from /exact/domain.xml"
        for error in (["warning"], [qemu_module._SYNTHETIC_NONZERO_MARKER + ": create"]):
            with self.subTest(error=error):
                with self.assertRaises(RuntimeError):
                    self._run_rebuild(create_response=[[[message, ""], error]])
                self._assert_not_published()

    def test_successful_build_confirms_shutdown_retires_seed_and_then_publishes(self):
        """Publish the ready marker only after the domain and seed are gone."""
        _machine, operations = self._run_rebuild()

        self.assertEqual(operations, [
            "check", "invalidate", "cleanup", "create", "verify hostname", "seal", "shutdown",
            "list", "confirm UUID", "retire seed", "publish",
        ])

    def _successful_shutdown_outputs(self):
        return (
            ["Domain %s is being shutdown" % RAW_BASE_NAME],
            ["Domain '%s' is being shutdown" % RAW_BASE_NAME, ""],
            ["Arrêt du domaine demandé"], ["different successful message", "extra message"],
            [], ["", " \t"],
        )

    def test_base_shutdown_uses_state_not_success_message(self):
        for output in self._successful_shutdown_outputs():
            with self.subTest(output=output):
                _machine, operations = self._run_rebuild(shutdown_response=[[output, []]])
                self.assertEqual(
                    operations[-4:], ["list", "confirm UUID", "retire seed", "publish"],
                )

    def test_base_shutdown_rejects_nonstring_records_and_preserves_raw_output(self):
        message = "Domain %s is being shutdown" % RAW_BASE_NAME
        for output in ([None], [0], [None, message], [message, "", 42]):
            with self.subTest(output=output):
                with self.assertRaises(RuntimeError) as raised:
                    self._run_rebuild(shutdown_response=[[output, []]])
                self.assertIn(repr(output), str(raised.exception))
                self._assert_not_published()

    def test_successful_shutdown_messages_cannot_bypass_running_domain_confirmation(self):
        for output in self._successful_shutdown_outputs():
            with self.subTest(output=output):
                with mock.patch.object(qemu_module, "_BASE_SHUTDOWN_ATTEMPTS", 2):
                    with self.assertRaisesRegex(RuntimeError, "not confirmed after 2 attempts"):
                        self._run_rebuild(shutdown_response=[[output, []]],
                                          running_names=[RAW_BASE_NAME, ""])
                self._assert_not_published()
                self.assertEqual(
                    [event for _, event in self._last_rebuild_events].count("list"), 2,
                )

    def test_surviving_uuid_prevents_seed_retirement_and_publication(self):
        """An empty name list is insufficient while the bound UUID is live."""
        with self.assertRaisesRegex(RuntimeError, "base domain survived shutdown"):
            self._run_rebuild(keep_uuid=True)
        self._assert_not_published()

    def test_local_and_remote_owners_publish_after_their_own_shutdown(self):
        """Each owner independently refreshes its slot and retires only its own trust."""
        with tempfile.TemporaryDirectory() as tempdir:
            local = base_machine(raw_base_name="base_cloud_none_np1_mm0_0_user")
            remote = base_machine(is_local=False, raw_base_name="base_cloud_none_np1_mm0_1_user")
            remote.base_ips = ["192.0.2.21"]
            machines = [local, remote]
            config = self._pinned_config(tempdir, machines)
            self._write_base_trust(config, machines)
            events = []
            for owner in machines:
                self._stub_rebuild(config, owner, events)

            qemu_module.base_image(config, machines, runner=mock.Mock())

            self.assertEqual(
                [entry for entry in events if entry[1] in ("check", "confirm UUID", "publish")],
                [
                    (local.name, "check"), (local.name, "confirm UUID"), (local.name, "publish"),
                    (remote.name, "check"), (remote.name, "confirm UUID"), (remote.name, "publish"),
                ],
            )
            trust = pathlib.Path(config["ssh_known_hosts_file"]).read_text(encoding="ascii")
            self.assertEqual(trust, "192.0.2.99 ssh-ed25519 unrelated-key\n")

    def test_base_shutdown_stderr_and_nonzero_remain_fatal(self):
        message = "Domain %s is being shutdown" % RAW_BASE_NAME
        for error in (["warning"], [qemu_module._SYNTHETIC_NONZERO_MARKER + ": shutdown"]):
            with self.subTest(error=error):
                with self.assertRaises(RuntimeError):
                    self._run_rebuild(shutdown_response=[[[message, ""], error]])
                self._assert_not_published()

    def test_shutdown_confirmation_keeps_waiting_past_blank_presentation_records(self):
        with tempfile.TemporaryDirectory() as tempdir:
            machine = base_machine(is_local=False)
            config = self._pinned_config(tempdir, [machine])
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
        for stage in ("create", "boot", "timezone", "seal", "shutdown", "list"):
            with self.subTest(stage=stage):
                with self.assertRaises(RuntimeError):
                    self._run_rebuild(fail_operation=stage)
                self._assert_not_published()

    def test_preflight_timezone_is_reused_for_build_and_publication(self):
        timezone = "/usr/share/zoneinfo/UTC"
        with mock.patch.object(
            qemu_module.os, "readlink", side_effect=[timezone, OSError("changed")]
        ) as readlink:
            machine, operations = self._run_rebuild()
        readlink.assert_called_once_with("/etc/localtime")
        self.assertEqual(operations[-1], "publish")
        timezone_calls = [call for call in machine.process.call_args_list
                          if call.args[1][:2] == ["sudo", "ln"]]
        self.assertEqual(
            timezone_calls[0].args[1], ["sudo", "ln", "-sf", timezone, "/etc/localtime"],
        )
        for call in machine.process.call_args_list:
            command = shlex.split(" ".join(call.args[1]))
            if command[:4] == ["python3", "-c", qemu_module._HOST_CACHE_HELPER_SOURCE, "publish"]:
                payload = json.loads(base64.b64decode(command[5]))
                self.assertEqual(payload["base_recipe_inputs"]["timezone"], timezone)
                self.assertEqual(payload["base_recipe_inputs"]["pinned_guest_seed_policy"], 3)

    def test_failed_readiness_and_software_stages_prevent_publication(self):
        cases = (
            ({"runner_failure": "prepare"}, "prepare failed"),
            ({"fail_operation": "readiness"}, "Cannot verify pinned QEMU guest identity"),
            ({"runner_failure": "install"}, "install failed"),
            ({"runner_failure": "common"}, "common failed"),
        )
        for case, message in cases:
            with self.subTest(case=case):
                with self.assertRaisesRegex(RuntimeError, message):
                    self._run_rebuild(**case)
                self._assert_not_published()

    def test_shutdown_confirmation_is_bounded_and_prevents_publication(self):
        with mock.patch.object(qemu_module, "_BASE_SHUTDOWN_ATTEMPTS", 3):
            with self.assertRaisesRegex(RuntimeError, "not confirmed after 3 attempts"):
                self._run_rebuild(running_names=[RAW_BASE_NAME])
        self.assertEqual([event for _, event in self._last_rebuild_events].count("list"), 3)
        self._assert_not_published()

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
