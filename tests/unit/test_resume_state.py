"""Resume topology, SSH reachability and saved infrastructure state."""

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from infrastructure.qemu import qemu as qemu_module
from infrastructure import machine as machine_module
from infrastructure import state as infra_state
from infrastructure.machine import Machine


class QemuInfrastructureResumeTopologyTests(unittest.TestCase):
    def test_infra_only_kubernetes_cloud_topology_preserves_controller_vm(self):
        config = {
            "mode": "cloud",
            "username": "continuum-smoke",
            "postfixIP_lower": 2,
            "postfixIP_upper": 252,
            "infrastructure": {
                "prefixIP": "192.168",
                "middleIP": 100,
                "middleIP_base": 90,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"kube_version": "v1.27.0"},
                        }
                    ]
                },
            },
        }
        machine = Machine("local", True)

        qemu_module.set_ip_names(config, [machine], [{"cloud": 2, "edge": 0, "endpoint": 1}])

        self.assertEqual(machine.cloud_controller, 1)
        self.assertEqual(machine.cloud_controller_names, ["cloud_controller_continuum-smoke"])
        self.assertEqual(machine.cloud_controller_ips, ["192.168.100.2"])
        self.assertEqual(machine.cloud_names, ["cloud0_continuum-smoke"])
        self.assertEqual(machine.cloud_ips, ["192.168.100.3"])
        self.assertEqual(machine.endpoint_names, ["endpoint0_continuum-smoke"])
        self.assertEqual(machine.endpoint_ips, ["192.168.100.4"])

    def test_infra_only_mist_cloud_topology_does_not_create_controller_vm(self):
        config = {
            "mode": "cloud",
            "username": "continuum-smoke",
            "postfixIP_lower": 2,
            "postfixIP_upper": 252,
            "infrastructure": {
                "prefixIP": "192.168",
                "middleIP": 100,
                "middleIP_base": 90,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "mist-main",
                            "type": "mist",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = Machine("local", True)

        qemu_module.set_ip_names(config, [machine], [{"cloud": 2, "edge": 0, "endpoint": 0}])

        self.assertEqual(machine.cloud_controller, 0)
        self.assertEqual(machine.cloud_controller_names, [])
        self.assertEqual(machine.cloud_names, ["cloud0_continuum-smoke", "cloud1_continuum-smoke"])


class ResumeSshReachabilityTests(unittest.TestCase):
    @staticmethod
    def _machines():
        local = Machine("local", True)
        local.cloud_controller = 1
        local.cloud_controller_names = ["controller0"]
        local.cloud_controller_ips = ["192.0.2.10"]
        local.clouds = 1
        local.cloud_names = ["cloud0"]
        local.cloud_ips = ["192.0.2.11"]
        external = Machine("owner@example.invalid", False)
        external.endpoints = 1
        external.endpoint_names = ["endpoint0"]
        external.endpoint_ips = ["192.0.2.12"]
        return [local, external]

    @staticmethod
    def _config(cloud_nodes=2, edge_nodes=0, endpoint_nodes=1):
        return {
            "infrastructure": {
                "cloud_nodes": cloud_nodes,
                "edge_nodes": edge_nodes,
                "endpoint_nodes": endpoint_nodes,
            }
        }

    def test_valid_multi_category_topology_requires_ordered_exact_markers(self):
        machines = self._machines()
        config = self._config()
        marker = machine_module._RESUME_SSH_MARKER
        machines[0].process = mock.Mock(
            return_value=[([marker], []), ([marker], []), ([marker], [])]
        )

        targets = machine_module.validate_resume_ssh_reachability(config, machines)

        self.assertEqual(
            targets,
            [
                "controller0@192.0.2.10",
                "cloud0@192.0.2.11",
                "endpoint0@192.0.2.12",
            ],
        )
        machines[0].process.assert_called_once_with(
            config,
            ["printf", marker],
            ssh=targets,
        )

    def test_empty_stdout_is_not_success(self):
        machines = self._machines()
        marker = machine_module._RESUME_SSH_MARKER
        machines[0].process = mock.Mock(
            return_value=[([], []), ([marker], []), ([marker], [])]
        )

        with self.assertRaisesRegex(RuntimeError, "controller0@192.0.2.10.*missing exact marker"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

    def test_missing_result_is_rejected(self):
        machines = self._machines()
        marker = machine_module._RESUME_SSH_MARKER
        machines[0].process = mock.Mock(return_value=[([marker], []), ([marker], [])])

        with self.assertRaisesRegex(RuntimeError, "endpoint0@192.0.2.12.*missing result"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

    def test_marker_plus_synthetic_nonzero_marker_is_rejected(self):
        machines = self._machines()
        marker = machine_module._RESUME_SSH_MARKER
        machines[0].process = mock.Mock(
            return_value=[
                ([marker], []),
                ([marker], ["Command exited with non-zero return code 7: printf"]),
                ([marker], []),
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "cloud0@192.0.2.11.*command failed"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

    def test_each_target_must_return_its_own_marker(self):
        machines = self._machines()
        marker = machine_module._RESUME_SSH_MARKER
        machines[0].process = mock.Mock(
            return_value=[([marker], []), ([marker], []), (["wrong-target-marker"], [])]
        )

        with self.assertRaisesRegex(RuntimeError, "endpoint0@192.0.2.12.*missing exact marker"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

    def test_unexpected_output_is_not_success(self):
        machines = self._machines()
        marker = machine_module._RESUME_SSH_MARKER
        machines[0].process = mock.Mock(
            return_value=[
                ([marker, "unexpected"], []),
                ([marker], []),
                ([marker], []),
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "controller0@192.0.2.10.*missing exact marker"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

    def test_process_exception_is_rejected_without_an_outer_retry(self):
        machines = self._machines()
        machines[0].process = mock.Mock(side_effect=OSError("transport unavailable"))

        with self.assertRaisesRegex(RuntimeError, "SSH preflight raised.*transport unavailable"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

        machines[0].process.assert_called_once()

    def test_transient_machine_process_failure_retries_then_accepts_marker(self):
        machine = Machine("local", True)
        machine.clouds = 1
        machine.cloud_names = ["cloud0"]
        machine.cloud_ips = ["192.0.2.11"]
        marker = machine_module._RESUME_SSH_MARKER
        transient_process = mock.Mock(returncode=255)
        transient_process.communicate.return_value = (b"", b"Connection refused\n")
        successful_process = mock.Mock(returncode=0)
        successful_process.communicate.return_value = (marker.encode("utf-8"), b"")
        config = {
            "infrastructure": {
                "cloud_nodes": 1,
                "edge_nodes": 0,
                "endpoint_nodes": 0,
            },
            "ssh_key": "/tmp/test-key",
            "ssh_known_hosts_file": "/tmp/test-known-hosts",
        }

        with mock.patch.object(
            machine_module.subprocess,
            "Popen",
            side_effect=[transient_process, successful_process],
        ) as popen_mock, mock.patch.object(
            machine_module.time, "sleep"
        ) as sleep_mock, mock.patch.object(
            machine_module, "_backoff_seconds", return_value=0.0
        ):
            targets = machine_module.validate_resume_ssh_reachability(config, [machine])

        self.assertEqual(targets, ["cloud0@192.0.2.11"])
        self.assertEqual(popen_mock.call_count, 2)
        sleep_mock.assert_called_once_with(0.0)

    def test_duplicate_guest_name_with_different_ips_is_rejected_before_probe(self):
        machines = self._machines()
        machines[1].endpoint_names = ["cloud0"]
        machines[0].process = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "duplicate guest name cloud0"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

        machines[0].process.assert_not_called()

    def test_duplicate_complete_guest_pair_is_rejected_before_probe(self):
        machines = self._machines()
        machines[1].endpoint_names = ["cloud0"]
        machines[1].endpoint_ips = ["192.0.2.11"]
        machines[0].process = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "duplicate managed guest pair cloud0@192.0.2.11"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

        machines[0].process.assert_not_called()

    def test_duplicate_guest_ip_with_different_names_is_rejected_before_probe(self):
        machines = self._machines()
        machines[1].endpoint_ips = ["192.0.2.11"]
        machines[0].process = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "duplicate guest IP 192.0.2.11"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

        machines[0].process.assert_not_called()

    def test_category_name_ip_length_mismatch_is_rejected_before_probe(self):
        machines = self._machines()
        machines[0].cloud_ips = []
        machines[0].process = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "cloud topology length mismatch.*1 names, 0 IPs"):
            machine_module.validate_resume_ssh_reachability(self._config(), machines)

        machines[0].process.assert_not_called()

    def test_recorded_category_count_mismatch_is_rejected_before_probe(self):
        for recorded_count in (0, 2):
            with self.subTest(recorded_count=recorded_count):
                machines = self._machines()
                machines[0].clouds = recorded_count
                machines[0].process = mock.Mock()

                with self.assertRaisesRegex(RuntimeError, "cloud count mismatch for owner 0"):
                    machine_module.validate_resume_ssh_reachability(self._config(), machines)

                machines[0].process.assert_not_called()

    def test_configured_category_count_mismatch_is_rejected_before_probe(self):
        for configured_count in (1, 3):
            with self.subTest(configured_count=configured_count):
                machines = self._machines()
                machines[0].process = mock.Mock()

                with self.assertRaisesRegex(RuntimeError, "cloud_nodes count mismatch"):
                    machine_module.validate_resume_ssh_reachability(
                        self._config(cloud_nodes=configured_count),
                        machines,
                    )

                machines[0].process.assert_not_called()


class ResumeStateTests(unittest.TestCase):
    def _resume_config(self, base_path):
        module = {
            "id": "none-main",
            "type": "none",
            "assign_to": {"match": {"cluster": "cloud-1"}},
            "config": {},
            "selector_id": "sel_none_main",
            "resolved_vm_ids": [1],
            "scope_identities": [{"kind": "selector", "selector_id": "sel_none_main"}],
        }
        resource = {
            "vm_id": 1,
            "cluster_id": "cloud-1",
            "tier": "cloud",
            "index_in_cluster": 0,
            "tags": {"tier": "cloud", "cluster": "cloud-1"},
        }
        cluster = {
            "id": "cloud-1",
            "tier": "cloud",
            "resources": {"vms": {"count": 1, "spec": {"cores": 1}}},
        }
        run = {
            "targets": ["infrastructure", "software"],
            "registry_refresh": "missing",
            "prepare_for_resume": False,
        }
        provider = {
            "name": "qemu",
            "config": {
                "base_path": base_path,
                "cpu_pin": False,
                "external_physical_machines": [],
                "ip": {"prefix": "192.168", "middle": 100, "middle_base": 90},
                "netperf": False,
                "delete_on_exit": False,
            },
        }
        network = {"emulation": False, "wireless_preset": "4g", "overrides": {}}
        return {
            "config_format": "yaml",
            "ssh_key": "/tmp/id_rsa",
            "infrastructure": {
                "provider": "qemu",
                "base_path": base_path,
                "cloud_nodes": 1,
                "edge_nodes": 0,
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": run,
                "provider": provider,
                "software": {"modules": [module]},
                "infrastructure": {
                    "clusters": [cluster],
                    "network": network,
                    "resources": [resource],
                },
                "benchmark": {},
            },
            "normalized": {
                "schema_version": 1,
                "kind": "ContinuumNormalizedConfig",
                "run": run,
                "provider": provider,
                "software": {"modules": [module]},
                "infrastructure": {
                    "clusters": [cluster],
                    "network": network,
                    "resources": [resource],
                },
            },
            "planner_snapshot": {
                "software_execution_order": [],
                "software_plan_entries": [],
                "software_module_assignments": [
                    {
                        "id": "none-main",
                        "type": "none",
                        "selector_id": "sel_none_main",
                        "resolved_vm_ids": [1],
                        "resolved_resources": [resource],
                        "scope_identities": [
                            {"kind": "selector", "selector_id": "sel_none_main"}
                        ],
                    }
                ],
                "benchmark_stage_assignments": [],
            },
        }

    def test_save_state_writes_schema_v2_atomically(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = self._resume_config(tempdir)
            machine = Machine("local", True)

            state_path = infra_state.save_state(config, "infrastructure", [machine])

            self.assertEqual(state_path, str(pathlib.Path(tempdir) / ".continuum" / "state.json"))
            with open(state_path, "r", encoding="utf-8") as filep:
                payload = json.load(filep)

            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(payload["kind"], "ContinuumState")
            self.assertEqual(payload["phase_completed"], "infrastructure")
            self.assertTrue(payload["resume_contract"]["hash"].startswith("sha256:"))
            self.assertFalse(list((pathlib.Path(tempdir) / ".continuum").glob(".state.*.tmp")))

    def test_resume_rejects_non_integer_state_version_before_guest_access(self):
        """Reject malformed saved versions before rehydration or guest probing."""
        with tempfile.TemporaryDirectory() as tempdir:
            config = self._resume_config(tempdir)
            config["domains"]["run"]["targets"] = ["software"]
            path = pathlib.Path(
                infra_state.save_state(config, "infrastructure", [Machine("local", True)])
            )
            original = json.loads(path.read_text(encoding="utf-8"))
            with (
                mock.patch.object(infra_state.machine_utils, "gather_ssh"),
                mock.patch.object(infra_state.machine_utils, "gather_ips"),
            ):
                self.assertEqual(
                    infra_state.load_resume_state(config, "infrastructure")[0]["schema_version"],
                    2,
                )
            for label, version in (
                ("missing", None), ("null", None), ("string", "2"),
                ("boolean", True), ("float", 2.0), ("unsupported", 3),
            ):
                with self.subTest(case=label):
                    malformed = dict(original)
                    if label == "missing":
                        del malformed["schema_version"]
                    else:
                        malformed["schema_version"] = version
                    path.write_text(json.dumps(malformed), encoding="utf-8")
                    with (
                        mock.patch.object(infra_state.machine_utils, "gather_ssh") as gather_ssh,
                        mock.patch.object(infra_state.machine_utils, "gather_ips") as gather_ips,
                        self.assertRaisesRegex(ValueError, "State schema mismatch"),
                    ):
                        infra_state.load_resume_state(config, "infrastructure")
                    gather_ssh.assert_not_called()
                    gather_ips.assert_not_called()
                    self.assertEqual(json.loads(path.read_text(encoding="utf-8")), malformed)

    def test_load_resume_state_rejects_legacy_state_without_schema(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = self._resume_config(tempdir)
            state_dir = pathlib.Path(tempdir) / ".continuum"
            state_dir.mkdir(parents=True)
            (state_dir / "state.json").write_text(
                json.dumps({"phase_completed": "infrastructure"}),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError) as exc:
                infra_state.load_resume_state(config, "infrastructure")

            self.assertIn("State schema mismatch", str(exc.exception))

    def test_load_resume_state_rejects_contract_mismatch(self):
        with tempfile.TemporaryDirectory() as tempdir:
            config = self._resume_config(tempdir)
            machine = Machine("local", True)
            infra_state.save_state(config, "infrastructure", [machine])

            config["normalized"]["provider"]["config"]["ip"]["middle"] = 101

            with self.assertRaises(ValueError) as exc:
                infra_state.load_resume_state(config, "infrastructure")

            self.assertIn("Resume contract mismatch", str(exc.exception))

    @mock.patch("infrastructure.state.machine_utils.gather_ips")
    @mock.patch("infrastructure.state.machine_utils.gather_ssh")
    @mock.patch("infrastructure.state.validate_state_compatibility")
    @mock.patch("infrastructure.state.load_and_reconstruct")
    @mock.patch("infrastructure.state.state_file_path")
    def test_load_resume_state_success(
        self,
        mock_state_path,
        mock_load_and_reconstruct,
        mock_validate,
        mock_gather_ssh,
        mock_gather_ips,
    ):
        state_payload = {"phase_completed": "software", "ssh_key": "/tmp/id_rsa_state"}
        machines = [object()]
        config = {}

        mock_state_path.return_value = "/tmp/state.json"
        mock_load_and_reconstruct.return_value = (state_payload, machines)
        mock_validate.return_value = []

        loaded_state, loaded_machines = infra_state.load_resume_state(config, "software")

        self.assertEqual(loaded_state, state_payload)
        self.assertEqual(loaded_machines, machines)
        self.assertEqual(config["ssh_key"], "/tmp/id_rsa_state")
        mock_gather_ssh.assert_called_once_with(config, machines)
        mock_gather_ips.assert_called_once_with(config, machines)

    @mock.patch("infrastructure.state.validate_state_compatibility")
    @mock.patch("infrastructure.state.load_and_reconstruct")
    @mock.patch("infrastructure.state.state_file_path")
    def test_load_resume_state_fails_when_phase_too_early(
        self,
        mock_state_path,
        mock_load_and_reconstruct,
        mock_validate,
    ):
        state_payload = {"phase_completed": "infrastructure"}
        machines = [object()]

        mock_state_path.return_value = "/tmp/state.json"
        mock_load_and_reconstruct.return_value = (state_payload, machines)
        mock_validate.return_value = []

        with self.assertRaises(ValueError):
            infra_state.load_resume_state({}, "software")
