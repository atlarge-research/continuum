"""Offline tests for canonical QEMU guest identity."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from infrastructure import ansible
from infrastructure.machine import Machine
from infrastructure.qemu import qemu
from input.configuration.resolved_experiment import Resource, VmSpec, freeze
from modules.infrastructure.qemu.placement import Placement


def _placement(vm_id, owner, *, controller=False):
    tags = freeze({"role": "controller"} if controller else {})
    resource = Resource(vm_id, "cluster", "cloud", 0, VmSpec(1, 1.0, 1.0, 0.0, 0.0), tags)
    return Placement(resource, owner, ())


def _config(guest_middle=100, base_middle=90, postfix_upper=252):
    return {
        "username": "operator",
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
                qemu.start(_config(), [host], guests=(guest,))
        gather_ips.assert_not_called()

    def test_ansible_groups_follow_canonical_buckets_without_tier_count_config(self):
        """The explicit controller and its peers reach the existing Ansible inventory."""
        with tempfile.TemporaryDirectory() as temporary:
            host = Machine("local", True)
            config = _config()
            config.update(
                mode="endpoint",
                tmp_dir=temporary,
                ssh_key="/fixture/id_rsa",
                domains={"software": {"modules": [{"id": "none", "type": "none", "config": {}}]}},
            )
            config["infrastructure"]["base_path"] = temporary
            rows = (_placement(2, host.name, controller=True), _placement(1, host.name))
            with patch.object(qemu.config_access, "infra_only", return_value=True):
                qemu.set_placement_ip_names(config, [host], rows)
                ansible.create_inventory_machine(config, [host], placement_backed=True)
                ansible.create_inventory_vm(config, [host], placement_backed=True)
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
