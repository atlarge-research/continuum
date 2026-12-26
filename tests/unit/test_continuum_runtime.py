"""Inventory generation for QEMU from real planned placements."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from infrastructure import ansible, orchestration_schema
from modules.infrastructure.qemu import runtime
from modules.infrastructure.qemu.placement import HostCapacity
from tests.unit.test_qemu_runtime import _experiment, _phase_launch


class InfrastructureInventoryTests(unittest.TestCase):
    """Cover generated groups, guest login names and scoped trust."""

    def inventory(self, launch):
        """Generate the same pinned VM inventory used during deployment."""
        with tempfile.TemporaryDirectory() as output:
            launch.config.update(tmp_dir=output, ssh_pinned_host_keys=True)
            ansible.create_inventory_vm(launch.config, (launch.owner,))
            return Path(output, "inventory_vms").read_text(encoding="utf-8")

    def test_shared_generic_base_stays_in_the_common_group(self):
        """A username containing tier names must not influence group assignment."""
        launch = runtime.plan(
            _experiment(Path("/allocation")), (HostCapacity("local", (1, 2)),),
            repo_root=Path(__file__).resolve().parents[2], username="edge_cloud_operator",
        )
        inventory = self.inventory(launch)
        self.assertIn("continuum_home=/allocation/.continuum", inventory)
        self.assertIn("[base]\nbase0_edge_cloud_operator ", inventory)
        self.assertEqual(inventory.split("[base_cloud]\n")[1], "")
        self.assertNotIn("[base_edge]", inventory)
        self.assertNotIn("kubeversion", inventory)

    def test_worker_without_controller(self):
        """Infrastructure without a controller still exposes assigned workers."""
        experiment = _experiment(Path("/allocation"))
        workers = experiment.infrastructure.resources[1:]
        experiment = replace(experiment, infrastructure=replace(
            experiment.infrastructure, resources=workers,
        ))
        launch = runtime.plan(
            experiment, (HostCapacity("local", (1, 2)),),
            repo_root=Path(__file__).resolve().parents[2], username="operator",
        )
        inventory = self.inventory(launch)
        self.assertIn(f"[clouds]\n{launch.owner.cloud_names[0]} ", inventory)
        self.assertNotIn("[cloudcontroller]", inventory)

    def test_unpinned_guest_inventory_is_not_written(self):
        """Require the deployment's SSH policy even if a known-hosts path is present."""
        launch = _phase_launch()
        with tempfile.TemporaryDirectory() as output:
            launch.config.update(tmp_dir=output, ssh_pinned_host_keys=False)
            with self.assertRaisesRegex(ValueError, "pinned guest SSH keys"):
                ansible.create_inventory_vm(launch.config, (launch.owner,))
            self.assertFalse(Path(output, "inventory_vms").exists())

    def test_software_inventory_uses_the_shortened_login_and_run_keys(self):
        """Keep the original host alias, guest login and pinned transport distinct."""
        launch = _phase_launch()
        inventory = self.inventory(launch)
        self.assertEqual(len(launch.owner.base_names), 1)
        name = launch.owner.base_names[0]
        login = orchestration_schema.guest_login_name(name)
        self.assertNotEqual(name, login)
        self.assertIn("continuum_resource_manager_type=kubernetes\n", inventory)
        self.assertIn(f"continuum_repo_root={launch.config['base']}\n", inventory)
        self.assertIn(
            f"[base_cloud]\n{name} ansible_connection=ssh ansible_host={launch.owner.base_ips[0]} "
            f"ansible_user={login} username={login}\n", inventory,
        )
        self.assertIn("StrictHostKeyChecking=yes", inventory)
        self.assertIn(launch.config["ssh_known_hosts_file"], inventory)
        self.assertNotIn("kubeversion", inventory)
