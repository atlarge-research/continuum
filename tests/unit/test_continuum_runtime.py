"""Runtime target selection and infrastructure inventory generation."""

import pathlib
import tempfile
import unittest
from unittest import mock

from infrastructure import ansible as infrastructure_ansible
from infrastructure import orchestration_schema
from input.configuration import runtime_phase_targets


class RuntimeTargetResolutionTests(unittest.TestCase):
    def test_canonical_infrastructure_only_groups_use_the_parsed_base_tier(self):
        from tests.unit.test_qemu_runtime import _experiment
        from modules.infrastructure.qemu import runtime
        from modules.infrastructure.qemu.placement import HostCapacity
        with tempfile.TemporaryDirectory() as directory:
            launch = runtime.plan(
                _experiment(pathlib.Path(directory) / "allocation"),
                (HostCapacity("local", (1, 2)),), repo_root=pathlib.Path(__file__).resolve().parents[2],
                username="edge_cloud_operator",
            )
            pathlib.Path(launch.config["tmp_dir"]).mkdir(parents=True)
            infrastructure_ansible.create_inventory_vm(
                launch.config, (launch.owner,), placement_backed=True,
            )
            inventory = (pathlib.Path(launch.config["tmp_dir"]) / "inventory_vms").read_text()
            self.assertIn("[base_cloud]", inventory)
            self.assertNotIn("[base_edge]", inventory)
            self.assertNotIn("kubeversion", inventory)

    def test_resolve_targets_infrastructure_only(self):
        config = {"domains": {"run": {"targets": ["infrastructure"]}}}
        self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), (True, False, False))

    def test_resolve_targets_software_only_without_infrastructure(self):
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {"run": {"targets": ["software"]}},
        }
        self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), (False, True, False))

    def test_resolve_targets_application_supported(self):
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {"run": {"targets": ["application"]}},
        }
        self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), (False, False, True))

    def test_resolve_targets_rejects_fresh_application_without_software(self):
        for targets in (
            ["infrastructure", "application"],
            ["application", "infrastructure"],
        ):
            with self.subTest(targets=targets):
                config = {"domains": {"run": {"targets": targets}}}
                with self.assertRaisesRegex(
                    ValueError,
                    r"domains\.run\.targets: fresh application execution requires the software phase",
                ):
                    runtime_phase_targets.resolve_runtime_targets(config)

    def test_resolve_targets_preserves_valid_fresh_and_resume_combinations(self):
        cases = (
            (["infrastructure"], (True, False, False)),
            (["infrastructure", "software"], (True, True, False)),
            (["infrastructure", "software", "application"], (True, True, True)),
            (["software"], (False, True, False)),
            (["software", "application"], (False, True, True)),
            (["application"], (False, False, True)),
        )
        for targets, expected in cases:
            with self.subTest(targets=targets):
                config = {
                    "infrastructure": {"provider": "qemu"},
                    "domains": {"run": {"targets": targets}},
                }
                self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), expected)

    def test_resolve_targets_allows_only_qemu_resume_but_accepts_fresh_runs(self):
        for provider_name in ("aws", "gcp", "baremetal"):
            with self.subTest(provider=provider_name, mode="resume"):
                config = {
                    "infrastructure": {"provider": provider_name},
                    "domains": {"run": {"targets": ["software"]}},
                }
                with self.assertRaisesRegex(
                    ValueError, "does not support run.targets that skip infrastructure"
                ):
                    runtime_phase_targets.resolve_runtime_targets(config)

            with self.subTest(provider=provider_name, mode="fresh"):
                config["domains"]["run"]["targets"] = ["infrastructure", "software"]
                self.assertEqual(
                    runtime_phase_targets.resolve_runtime_targets(config),
                    (True, True, False),
                )

        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {"run": {"targets": ["application"]}},
        }
        self.assertEqual(
            runtime_phase_targets.resolve_runtime_targets(config),
            (False, False, True),
        )

    def test_required_completed_phase_for_resume(self):
        self.assertIsNone(runtime_phase_targets.required_state_phase_for_targets(True, False, False))
        self.assertEqual(
            runtime_phase_targets.required_state_phase_for_targets(False, True, False),
            "infrastructure",
        )
        self.assertEqual(
            runtime_phase_targets.required_state_phase_for_targets(False, False, True),
            "software",
        )


class InfrastructureInventoryTests(unittest.TestCase):
    """Cover generated inventory groups, guest login names and defaults."""

    def test_create_inventory_vm_infra_only_cloud_does_not_require_kube_version(self):
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "infra-only",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=["10.0.0.10"],
            cloud_controller_ips=["192.168.122.10"],
            cloud_controller_names=["cloudcontroller0"],
            cloud_names=[],
            cloud_ips=[],
            edge_names=[],
            edge_ips=[],
            endpoint_names=[],
            endpoint_ips=[],
            base_ips=[],
            base_names=[],
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("continuum_home=/tmp/continuum-smoke/.continuum", written)
        self.assertIn("kubeversion=1.27.0", written)

    def test_create_inventory_vm_infra_only_cloud_allows_missing_controller_vm(self):
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "infra-only",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=[],
            cloud_controller_ips=[],
            cloud_controller_names=[],
            cloud_names=["cloud0"],
            cloud_ips=["192.168.122.10"],
            edge_names=[],
            edge_ips=[],
            endpoint_names=[],
            endpoint_ips=[],
            base_ips=[],
            base_names=[],
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("[clouds]", written)
        self.assertIn("cloud0 ansible_connection=ssh", written)

    def test_create_inventory_vm_infra_only_cloud_maps_generic_base_into_base_cloud(self):
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 1,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=["10.0.0.10"],
            cloud_controller_ips=["192.168.122.10"],
            cloud_controller_names=["cloudcontroller0"],
            cloud_names=["cloud0"],
            cloud_ips=["192.168.122.11"],
            edge_names=[],
            edge_ips=[],
            endpoint_names=["endpoint0"],
            endpoint_ips=["192.168.122.12"],
            base_ips=["192.168.90.2"],
            base_names=["base0_continuum-smoke"],
            cloud_controller=1,
            clouds=1,
            edges=0,
            endpoints=1,
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("[base_cloud]", written)
        self.assertIn(
            "base0_continuum-smoke ansible_connection=ssh ansible_host=192.168.90.2",
            written,
        )
        self.assertIn("kubeversion=1.27.0", written)

    def test_create_inventory_vm_shortens_long_base_login_user(self):
        long_base_name = "base_cloud_kubernetes_np1_mm0_0_continuum-smoke"
        expected_user = orchestration_schema.guest_login_name(long_base_name)
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": {"targets": ["software"]},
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
        machine = mock.Mock(
            cloud_controller_ips_internal=["10.0.0.10"],
            cloud_controller_ips=["192.168.122.10"],
            cloud_controller_names=["cloudcontroller0"],
            cloud_names=["cloud0"],
            cloud_ips=["192.168.122.11"],
            edge_names=[],
            edge_ips=[],
            endpoint_names=[],
            endpoint_ips=[],
            base_ips=["192.168.90.2"],
            base_names=[long_base_name],
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("continuum_repo_root=", written)
        self.assertIn("continuum_resource_manager_type=kubernetes", written)
        self.assertIn(
            "%s ansible_connection=ssh ansible_host=192.168.90.2 ansible_user=%s username=%s"
            % (long_base_name, expected_user, expected_user),
            written,
        )

    def test_generate_group_vars_infra_only_cloud_uses_default_kube_version(self):
        config = {
            "mode": "cloud",
            "username": "tester",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "infra-only",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=[],
            cloud_controller_ips=[],
        )

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.object(infrastructure_ansible, "_write_group_vars") as write_mock:
                infrastructure_ansible.generate_group_vars(config, [machine], tempdir)

        all_vars = write_mock.call_args_list[0].args[1]
        self.assertEqual(all_vars["continuum_kubeversion"], "1.27.0")


if __name__ == "__main__":
    unittest.main()
