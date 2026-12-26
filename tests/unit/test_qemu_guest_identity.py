"""Offline tests for canonical QEMU guest identity."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from infrastructure import ansible, orchestration_schema
from infrastructure.machine import Machine
from infrastructure.qemu import qemu
from input.configuration.resolved_experiment import (
    ModuleSelection, Resource, Selector, VmSpec, freeze,
)
from modules.infrastructure.qemu.placement import Placement
from modules.software.kubeedge.descriptor import DESCRIPTOR as KUBEEDGE


def _placement(vm_id, owner, *, controller=False, tier="cloud"):
    tags = freeze({"role": "controller"} if controller else {})
    resource = Resource(vm_id, "cluster", tier, 0, VmSpec(1, 1.0, 1.0, 0.0, 0.0), tags)
    return Placement(resource, owner, ())


def _config(guest_middle=100, base_middle=90, postfix_upper=252):
    return {
        "username": "operator",
        "canonical_orchestrator": None,
        "postfixIP_lower": 2,
        "postfixIP_upper": postfix_upper,
        "infrastructure": {
            "prefixIP": "192.168",
            "middleIP": guest_middle,
            "middleIP_base": base_middle,
        },
    }


class QemuGuestIdentityTests(unittest.TestCase):
    """Check stable resource identity and transactional assignment."""

    def test_invalid_vm_limits_fail_before_mutating_owner_or_starting_qemu(self):
        """Fail before recording identities or preparing infrastructure."""
        host = Machine("local", True)
        good = _placement(1, host.name)
        bad_spec = replace(good.resource.spec, cpu_quota=1e-20)
        bad = replace(good, resource=replace(good.resource, vm_id=2, spec=bad_spec))
        with patch.object(qemu.config_access, "infra_only", return_value=True):
            with self.assertRaisesRegex(ValueError, "VM 2.*quota"):
                qemu.set_placement_ip_names(_config(), [host], (good, bad))
        self.assertEqual(host.cloud_names, [])
        self.assertEqual(host.base_ips, [])
        with patch.object(qemu.m, "gather_ips") as gather_ips:
            guest = qemu.Guest(bad, "cloud2_operator", "192.168.100.2")
            with self.assertRaisesRegex(ValueError, "VM 2.*quota"):
                qemu.start(
                    dict(_config(), qemu_base_recipes={}, prefetch_image_requirements=[]),
                    [host], guests=(guest,), fresh_workspace=True,
                    bridge_gateway=("br0", "192.168.0.1"),
                )
        gather_ips.assert_not_called()

    def test_incomplete_launch_rejects_before_host_effects(self):
        """Neither unpinned access nor legacy bridge discovery can start a guest."""
        host = Machine("local", True)
        guest = qemu.Guest(_placement(1, host.name), "cloud1_test", "192.168.100.2")
        network = ("br0", "192.168.0.1")
        for guests, bridge, fresh, pinned in (
            ((), network, True, True),
            ((guest,), None, True, True),
            ((guest,), ("br0", ""), True, True),
            ((guest,), network, False, True),
            ((guest,), network, True, False),
        ):
            with (
                self.subTest(guests=guests, bridge=bridge, fresh=fresh, pinned=pinned),
                patch.object(qemu.ansible, "admit_physical_python") as admit,
                self.assertRaises(ValueError),
            ):
                qemu.start(
                    dict(_config(), ssh_pinned_host_keys=pinned, qemu_base_recipes={},
                         prefetch_image_requirements=[]), [host], guests=guests,
                    bridge_gateway=bridge, fresh_workspace=fresh,
                )
            admit.assert_not_called()

    def test_ansible_groups_follow_canonical_buckets_without_tier_count_config(self):
        """The explicit controller and its peers reach the existing Ansible inventory."""
        with tempfile.TemporaryDirectory() as temporary:
            host = Machine("local", True)
            config = _config()
            config.update(
                mode="endpoint",
                tmp_dir=temporary,
                ssh_key="/fixture/id_rsa",
                ssh_pinned_host_keys=True, ssh_known_hosts_file=f"{temporary}/known_hosts",
                domains={"software": {"modules": [{"id": "none", "type": "none", "config": {}}]}},
            )
            config["infrastructure"]["base_path"] = temporary
            rows = (_placement(2, host.name, controller=True), _placement(1, host.name))
            with patch.object(qemu.config_access, "infra_only", return_value=True):
                qemu.set_placement_ip_names(config, [host], rows)
                ansible.create_inventory_machine(config, [host])
                ansible.create_inventory_vm(config, [host])
            inventory = (Path(temporary) / "inventory_vms").read_text(encoding="utf-8")
            self.assertIn("[cloudcontroller]\ncloud_controller_operator ", inventory)
            self.assertIn("[clouds]\ncloud1_operator ", inventory)
            self.assertNotIn("[endpoints]", inventory)

    def test_explicit_controller_and_stable_vm_ids_populate_owner_buckets(self):
        """Group and name each guest directly from its placement."""
        local = Machine("local", True)
        worker = Machine("user@worker", False)
        rows = (_placement(8, local.name, controller=True), _placement(4, worker.name),
                _placement(5, local.name))
        with patch.object(qemu.config_access, "infra_only", return_value=True):
            guests = qemu.set_placement_ip_names(_config(), [local, worker], rows)
        self.assertEqual([(guest.name, guest.ip) for guest in guests], [
            ("cloud_controller_operator", "192.168.100.2"),
            ("cloud4_operator", "192.168.100.3"),
            ("cloud5_operator", "192.168.100.4"),
        ])
        self.assertEqual([guest.placement for guest in guests], list(rows))
        self.assertEqual(local.cloud_controller_names, ["cloud_controller_operator"])
        self.assertEqual(local.cloud_names, ["cloud5_operator"])
        self.assertEqual(worker.cloud_ips_internal, ["192.168.100.3"])
        self.assertEqual(
            orchestration_schema.tier_vm_nodes_by_host((local, worker), "cloud"),
            {"localhost": ["cloud_controller_operator", "cloud5_operator"],
             "userworker": ["cloud4_operator"]},
        )
        self.assertEqual(worker.base_names, ["base1_operator"])

    def test_detects_base_guest_address_collision_before_applying_rows(self):
        """An overlapping pool fails before any host metadata changes."""
        host = Machine("local", True)
        with patch.object(qemu.config_access, "infra_only", return_value=True):
            with self.assertRaisesRegex(ValueError, "duplicate.*192.168.100.2"):
                qemu.set_placement_ip_names(_config(base_middle=100), [host],
                                            (_placement(1, host.name),))
        self.assertEqual(host.cloud_names, [])
        self.assertEqual(host.base_ips, [])
        self.assertEqual(host.clouds, 0)

    def test_rejects_stale_machine_metadata(self):
        """Retrying against populated mutable buckets cannot duplicate identities."""
        host = Machine("local", True)
        host.base_names.append("previous")
        with self.assertRaisesRegex(ValueError, "local.*populated"):
            qemu.set_placement_ip_names(_config(), [host], (_placement(1, host.name),))
        self.assertEqual(host.cloud_names, [])
        self.assertEqual(host.base_names, ["previous"])

    def test_rejects_address_overflow_without_mutation(self):
        """A wrapped address may not leave the configured IPv4 subnet."""
        host = Machine("local", True)
        rows = (_placement(1, host.name), _placement(2, host.name))
        with patch.object(qemu.config_access, "infra_only", return_value=True):
            with self.assertRaisesRegex(ValueError, "IPv4.*256"):
                qemu.set_placement_ip_names(_config(guest_middle=255, postfix_upper=3),
                                            [host], rows)
        self.assertEqual(host.cloud_names, [])


class QemuTierTests(unittest.TestCase):
    """Use a valid login that contains all three tier tokens on two hosts."""

    login = "op_edge_endpoint_base_cloud"
    alias = f"{login}workera"
    cloud = f"base_cloud_kubeedge_np1_mm0_0_{login}"
    edge = f"base_edge_kubeedge_np1_mm0_0_{login}"
    endpoint = f"base_endpoint_np1_mm0_0_{login}"
    remote_edge = f"base_edge_kubeedge_np1_mm0_1_{login}"

    def setUp(self):
        local = Machine("local", True)
        peer = Machine(f"{self.login}@worker-a", False)
        self.owners = (local, peer)
        rows = (
            _placement(1, local.name, controller=True),
            _placement(2, local.name, tier="edge"),
            _placement(3, local.name, tier="endpoint"),
            _placement(4, peer.name, tier="edge"),
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _config()
        self.config.update(
            username=self.login, mode="edge", tmp_dir=str(self.root), ssh_key="/fixture/id_rsa",
            ssh_pinned_host_keys=True, ssh_known_hosts_file=str(self.root / "known_hosts"),
            canonical_orchestrator=ModuleSelection(
                "cluster", KUBEEDGE, Selector("hosts", ()), (1, 2, 4), freeze({}), freeze({}),
            ),
            domains={
                "run": {"targets": ["infrastructure", "software"]},
                "software": {"modules": [{"id": "cluster", "type": "kubeedge", "config": {}}]},
            },
        )
        self.config["infrastructure"]["base_path"] = str(self.root)
        qemu.set_placement_ip_names(self.config, self.owners, rows)

    def test_owner_and_guest_inventories_bind_the_same_tier(self):
        """Neither an account name nor the KubeEdge label can override the base tier."""
        ansible.create_inventory_machine(self.config, self.owners)
        ansible.create_inventory_vm(self.config, self.owners)
        physical = (self.root / "inventory").read_text(encoding="utf-8")
        self.assertCountEqual(
            [(line.split()[0], field) for line in physical.splitlines()
             for field in line.split()[1:] if field.startswith("base_")],
            [("localhost", f"base_cloud={self.cloud}"), ("localhost", f"base_edge={self.edge}"),
             (self.alias, f"base_edge={self.remote_edge}"),
             ("localhost", f"base_endpoint={self.endpoint}")],
        )
        guests = (self.root / "inventory_vms").read_text(encoding="utf-8")
        for tier, names in (("cloud", [self.cloud]), ("edge", [self.edge, self.remote_edge]),
                            ("endpoint", [self.endpoint])):
            section = guests.split(f"[base_{tier}]\n")[1].split("\n\n")[0]
            self.assertEqual([line.split()[0] for line in section.splitlines()], names)

    def test_missing_endpoint_base_cannot_borrow_a_cloud_slot(self):
        """Fail before launch even when both remaining base names contain endpoint."""
        local, _peer = self.owners
        self.assertEqual(local.base_names.pop(), self.endpoint)
        local.base_ips.pop()
        with self.assertRaisesRegex(ValueError, "endpoint.*local"):
            ansible.create_inventory_machine(self.config, self.owners)

    def test_fresh_overlay_playbook_receives_each_owners_guests_and_bases(self):
        """Create only the assigned overlays, including a controller without cloud workers."""
        runner = Mock()
        runner.run_playbook.return_value = ([], [])
        with (
            patch.object(qemu, "os_image"),
            patch.object(qemu, "base_image"),
            patch.object(qemu, "_remove_seed_yaml") as retire,
            patch.object(qemu, "launch_vms") as launch,
        ):
            qemu.start_vms(self.config, self.owners, runner)
        self.assertEqual(retire.call_count, len(self.owners))
        launch.assert_called_once_with(self.config, self.owners)
        login, alias = self.login, self.alias
        runner.run_playbook.assert_called_once_with(
            "playbooks/infrastructure/qemu_create_vms.yml", inventory="machine",
            extra_vars={
                "cloud_vm_nodes_by_host": {
                    "localhost": [f"cloud_controller_{login}"], alias: [],
                },
                "cloud_base_image_by_host": {"localhost": self.cloud, alias: ""},
                "edge_vm_nodes_by_host": {"localhost": [f"edge2_{login}"],
                                          alias: [f"edge4_{login}"]},
                "edge_base_image_by_host": {"localhost": self.edge, alias: self.remote_edge},
                "endpoint_vm_nodes_by_host": {"localhost": [f"endpoint3_{login}"], alias: []},
                "endpoint_base_image_by_host": {"localhost": self.endpoint, alias: ""},
            },
        )
