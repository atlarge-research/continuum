"""Unit tests for QEMU configuration generation."""

from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

import yaml

from infrastructure.machine import Machine
from infrastructure.qemu import generate
from infrastructure.qemu import qemu
from input.configuration.resolved_experiment import Resource, VmSpec, freeze
from modules.infrastructure.qemu.placement import Placement


class QemuGeneratorTests(unittest.TestCase):
    """Validate rendered domain resources and cloud-init identity."""

    def test_generated_cpu_mode_for_workload_and_base_domains(self):
        """Ordinary guests expose a host model; Kata retains nested CPU passthrough."""
        cases = (
            ("none", {}, "host-model"),
            ("kube_kata", {"runtime": "kata-qemu"}, "host-passthrough"),
            ("kube_kata", {"runtime": "runc"}, "host-model"),
        )
        for orchestrator, options, expected_mode in cases:
            with self.subTest(orchestrator=orchestrator, options=options):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    ssh_key = root / "id_rsa"
                    ssh_key.with_suffix(".pub").write_text("ssh-rsa test-key\n", encoding="utf-8")
                    config = {
                        "tmp_dir": str(root),
                        "ssh_key": str(ssh_key),
                        "domains": {"software": {"modules": [
                            {"id": "main", "type": orchestrator, "config": options},
                        ]}},
                        "infrastructure": {"base_path": str(root)},
                    }
                    spec = VmSpec(1, 1.0, 1.0, 0.0, 0.0)
                    guest = qemu.Guest(
                        Placement(Resource(1, "cloud", "cloud", 0, spec, freeze({})), "local", ()),
                        "cloud1_operator", "192.0.2.2",
                    )
                    machine = Machine("local", True)
                    machine.base_names = ["base0_operator"]
                    machine.base_ips = ["192.0.2.3"]
                    generate.start(
                        config, [machine], guests=(guest,),
                        bridge_gateway=("virbr0", "192.0.2.1"),
                    )
                    for name in (guest.name, "base0_operator"):
                        with self.subTest(domain=name):
                            domain = ElementTree.parse(root / f"domain_{name}.xml")
                            cpus = domain.findall("cpu")
                            self.assertEqual(len(cpus), 1)
                            self.assertEqual(cpus[0].attrib, {"mode": expected_mode})

    def test_host_keys_pin_distinct_addresses_and_private_sources_are_ephemeral(self):
        """A base and workload get separate pins before either can start."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trust = root / "known_hosts"
            owner = Machine("local", True)
            owner.base_names = ["base0_operator"]
            owner.base_ips = ["192.0.2.3"]
            guest = SimpleNamespace(name="cloud1_operator", ip="192.0.2.2")

            def keygen(argv, **_kwargs):
                path = Path(argv[-1])
                path.write_text(f"private-{path.name}", encoding="ascii")
                path.with_suffix(".pub").write_text(
                    f"ssh-ed25519 public-{path.name} unused-comment", encoding="ascii",
                )

            with mock.patch.object(generate.subprocess, "run", side_effect=keygen):
                keys = generate.prepare_host_keys(
                    {"tmp_dir": str(root), "ssh_known_hosts_file": str(trust)}, [owner], [guest],
                )
            self.assertEqual(trust.read_text(encoding="ascii"),
                             "192.0.2.2 ssh-ed25519 public-0\n192.0.2.3 ssh-ed25519 public-1\n")
            self.assertEqual(trust.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(root.iterdir()), [trust])
            self.assertNotIn("private-", repr(keys))

    def test_pinned_seed_disables_password_and_embeds_only_its_own_host_key(self):
        """First boot applies the workload address and pinned keys with no password login."""
        key = generate.HostKey("synthetic private key\n", "ssh-ed25519 TEST")
        self.assertNotIn("synthetic private key", repr(key))
        data = yaml.safe_load(generate._render_user_data(
            "cloudoperator", "cloud_operator", "ssh-rsa authorized", host_key=key,
        ))
        self.assertEqual(data["ssh_keys"]["ed25519_private"], "synthetic private key\n")
        self.assertEqual(data["ssh_keys"]["ed25519_public"], "ssh-ed25519 TEST")
        self.assertTrue(data["ssh_deletekeys"])
        self.assertEqual(set(data["ssh_keys"]), {"ed25519_private", "ed25519_public"})
        self.assertNotIn("ssh_genkeytypes", data)
        self.assertEqual(data["users"][0]["ssh_authorized_keys"], ["ssh-rsa authorized"])
        self.assertEqual(data["users"][0]["homedir"], "/home/cloud_operator")
        self.assertTrue(data["users"][0]["lock_passwd"])
        self.assertFalse(data["ssh_pwauth"])
        self.assertTrue(data["disable_root"])
        self.assertNotIn("chpasswd", data)
        self.assertNotIn("write_files", data)
        self.assertNotIn("runcmd", data)

    def test_placement_preflight_rejects_unrenderable_limits_and_pins(self):
        """Invalid canonical settings fail with the affected VM and limit."""
        spec = VmSpec(2, 1.0, 1.0, 0.0, 0.0)
        resource = Resource(7, "cloud", "cloud", 0, spec, freeze({}))
        cases = (
            (replace(spec, cpu_quota=1e-20), (), "quota"),
            (replace(spec, cpu_quota=0.00999), (), "quota"),
            (replace(spec, cpu_quota=1e308), (), "quota"),
            (replace(spec, memory_gb=0.0), (), "memory"),
            (replace(spec, memory_gb=1e308), (), "memory"),
            (replace(spec, cores=0), (), "cores"),
            (replace(spec, cores=65536), (), "cores"),
            (spec, (4,), "pins"),
            (spec, (4, 4), "pins"),
            (spec, (4, -1), "pins"),
            (spec, (4, 16384), "pins"),
        )
        for vm_spec, pins, field in cases:
            with self.subTest(spec=vm_spec, pins=pins):
                row = Placement(replace(resource, spec=vm_spec), "local", pins)
                with self.assertRaisesRegex(ValueError, f"VM 7.*{field}"):
                    generate.validate_placements((row,))

    def test_preflight_rejects_pin_reuse_only_within_one_owner(self):
        """A CPU ID identifies a host-local core."""
        spec = VmSpec(1, 1.0, 0.0, 0.0, 0.0)
        first = Placement(Resource(1, "cloud", "cloud", 0, spec, freeze({})), "local", (4,))
        second = replace(first, resource=replace(first.resource, vm_id=2))
        with self.assertRaisesRegex(ValueError, "VM 2.*pins.*local"):
            generate.validate_placements((first, second), cpu_pin=True)
        generate.validate_placements((first, replace(second, owner_id="user@worker")),
                                     cpu_pin=True)
        with self.assertRaisesRegex(ValueError, "VM 1.*pins"):
            generate.validate_placements((replace(first, cpu_pins=()),), cpu_pin=True)

    def test_placement_backed_xml_renders_individual_same_tier_specs(self):
        """Use canonical CPU, memory, quota and disk limits per domain."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            ssh_key = root / "id_rsa"
            ssh_key.with_suffix(".pub").write_text("ssh-rsa test-key\n", encoding="utf-8")
            config = {
                "tmp_dir": str(root),
                "ssh_key": str(ssh_key),
                "domains": {
                    "software": {"modules": [{"id": "none", "type": "none", "config": {}}]}
                },
                "infrastructure": {"base_path": str(root)},
            }
            specs = (VmSpec(2, 0.1, 0.25, 1.25, 0.5), VmSpec(1, 1.5, 0.75, 0.0, 0.0))
            guest_names = ("cloud_controller_operator", "cloud9_operator")
            guests = tuple(
                qemu.Guest(
                    Placement(Resource(index, str(index), "cloud", 0, spec, freeze({})),
                              "local", pins),
                    name,
                    f"192.168.1.{index}",
                )
                for index, (name, spec, pins) in enumerate(
                    zip(guest_names, specs, ((4, 17), ())), start=8
                )
            )
            machine = Machine("local", True)
            machine.base_names.append("base0_operator")
            machine.base_ips.append("192.168.90.2")
            keys = {
                name: generate.HostKey(f"private-{name}", f"ssh-ed25519 key-{name}")
                for name in (*guest_names, "base0_operator")
            }
            with mock.patch.object(machine, "process", return_value=[(["1\n"], [])]):
                with mock.patch.object(generate, "_bridge_runtime_overrides",
                                       return_value=("virbr0", "192.168.1.1")):
                    generate.start(config, [machine], guests=guests, host_keys=keys)

            first, second, base = (
                ElementTree.parse(root / f"domain_{name}.xml")
                for name in (*guest_names, "base0_operator")
            )
            self.assertEqual(first.findtext("vcpu"), "2")
            self.assertEqual(first.findtext("memory"), "104858")
            self.assertEqual(first.findtext("cputune/quota"), "25000")
            self.assertEqual([node.attrib for node in first.findall("cputune/vcpupin")],
                             [{"vcpu": "0", "cpuset": "4"}, {"vcpu": "1", "cpuset": "17"}])
            self.assertEqual(first.findtext(".//iotune/read_bytes_sec"), "1250000")
            self.assertEqual(first.findtext(".//iotune/write_bytes_sec_max"), "500000")
            self.assertEqual(second.findtext("memory"), "1572864")
            self.assertEqual(second.findtext("cputune/quota"), "75000")
            self.assertEqual(second.findtext(".//iotune/read_bytes_sec"), "0")
            self.assertEqual(second.findall("cputune/vcpupin"), [])
            self.assertEqual(base.findtext("memory"), "1048576")
            seed = root / "user_data_cloud_controller_operator.yml"
            seed_contents = seed.read_text(encoding="utf-8")
            self.assertNotIn("192.168.1.8/16", seed_contents)
            for name, ip in zip((*guest_names, "base0_operator"),
                                ("192.168.1.8", "192.168.1.9", "192.168.90.2")):
                path = root / f"network_config_{name}.yml"
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                network = yaml.safe_load(path.read_text())
                self.assertEqual(set(network), {"version", "ethernets"})
                self.assertEqual(network["version"], 2)
                self.assertEqual(network["ethernets"], {"primary": {
                    "match": {"name": "e*"}, "dhcp4": False, "addresses": [ip + "/16"],
                    "routes": [{"to": "0.0.0.0/0", "via": "192.168.1.1"}],
                    "nameservers": {"addresses": ["1.1.1.1", "8.8.8.8"], "search": []},
                }})
            self.assertIn("private-cloud_controller_operator", seed_contents)
            self.assertNotIn("private-cloud9_operator", seed_contents)
            self.assertEqual(seed.stat().st_mode & 0o777, 0o600)

    def test_canonical_storage_limits_cannot_round_to_unlimited_or_overflow(self):
        """Reject values outside the representable nonzero libvirt range."""
        for limit in (0.0000001, 1_000_000_001.0):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "storage.*bytes"):
                generate._storage_bytes_per_second(limit)  # pylint: disable=protected-access

    def test_memory_gib_to_kib_rounds_up_only_when_needed(self):
        cases = (
            (0.5, 524288),
            (1.5, 1572864),
            (2.0, 2097152),
            (0.1, 104858),
            (1 / 1048576, 1),
            (104857 / 1048576, 104857),
        )

        for memory_gib, expected_kib in cases:
            with self.subTest(memory_gib=memory_gib):
                self.assertEqual(generate._memory_gib_to_kib(memory_gib), expected_kib)

    def test_generated_domain_xml_uses_integer_kib_memory(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            ssh_key = root / "id_rsa"
            ssh_key.with_suffix(".pub").write_text("ssh-rsa test-key\n", encoding="utf-8")
            config = {
                "tmp_dir": str(root),
                "ssh_key": str(ssh_key),
                "domains": {
                    "software": {
                        "modules": [
                            {"id": "none-main", "type": "none", "config": {}}
                        ]
                    }
                },
                "infrastructure": {
                    "base_path": str(root),
                    "cloud_cores": 1,
                    "edge_cores": 1,
                    "endpoint_cores": 1,
                    "cloud_memory": 0.1,
                    "edge_memory": 0.2,
                    "endpoint_memory": 0.3,
                    "cloud_quota": 1.0,
                    "edge_quota": 1.0,
                    "endpoint_quota": 1.0,
                    "cloud_read_speed": 0,
                    "cloud_write_speed": 0,
                    "edge_read_speed": 0,
                    "edge_write_speed": 0,
                    "endpoint_read_speed": 0,
                    "endpoint_write_speed": 0,
                    "cpu_pin": False,
                },
            }
            machine = SimpleNamespace(
                process=mock.Mock(return_value=[(["1\n"], [])]),
                cloud_controller_ips=["192.168.1.2"],
                cloud_ips=[],
                cloud_controller_names=["cloud0"],
                cloud_names=[],
                edge_ips=["192.168.1.3"],
                edge_names=["edge0"],
                endpoint_ips=["192.168.1.4"],
                endpoint_names=["endpoint0"],
                base_ips=[],
                base_names=[],
            )

            with mock.patch.object(
                generate,
                "_bridge_runtime_overrides",
                return_value=("virbr0", "192.168.1.1"),
            ):
                generate.start(config, [machine])

            expected = {
                "cloud0": 104858,
                "edge0": 209716,
                "endpoint0": 314573,
            }
            for name, memory_kib in expected.items():
                with self.subTest(name=name):
                    xml = (root / ("domain_%s.xml" % name)).read_text(encoding="utf-8")
                    self.assertIn("<memory>%s</memory>" % memory_kib, xml)


class QemuGatewayDetectionTests(unittest.TestCase):
    def test_extract_gateway_from_proc_net_route_decodes_default_gateway(self):
        lines = [
            "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n",
            "br0\t00000000\t6301A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n",
        ]

        gateway = qemu.generate._extract_gateway_from_proc_net_route(lines, "br0")

        self.assertEqual(gateway, "192.168.1.99")

    def test_find_bridge_gateway_falls_back_to_proc_net_route_for_br0(self):
        machine = mock.Mock()
        machine.process.side_effect = [
            [([], ["Cannot open netlink socket: Operation not permitted\n"])],
            [([], ["Cannot open netlink socket: Operation not permitted\n"])],
            [([], ["Cannot open netlink socket: Operation not permitted\n"])],
            [(
                [
                    "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n",
                    "br0\t00000000\t6301A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n",
                ],
                [],
            )],
        ]

        gateway = qemu.generate._find_bridge_gateway({}, machine, "br0")

        self.assertEqual(gateway, "192.168.1.99")

    def test_bridge_runtime_overrides_reads_environment(self):
        with mock.patch.dict(
            "os.environ",
            {
                "CONTINUUM_QEMU_BRIDGE_NAME": "br0",
                "CONTINUUM_QEMU_BRIDGE_GATEWAY": "192.168.1.99",
            },
            clear=False,
        ):
            bridge_name, gateway = qemu.generate._bridge_runtime_overrides()

        self.assertEqual(bridge_name, "br0")
        self.assertEqual(gateway, "192.168.1.99")


class QemuGatewayRenderingTests(unittest.TestCase):
    """Check gateway discovery when a caller has not supplied a bridge and gateway pair."""

    def render(self, root, bridge, probes):
        """Generate one explicit guest using only the supplied bridge and route outputs."""
        (root / "id.pub").write_text("ssh-rsa test-key\n", encoding="utf-8")
        config = {
            "tmp_dir": str(root),
            "ssh_key": str(root / "id"),
            "domains": {
                "software": {"modules": [{"id": "none", "type": "none", "config": {}}]}
            },
            "infrastructure": {"base_path": str(root)},
        }
        resource = Resource(1, "cloud", "cloud", 0, VmSpec(1, 1.0, 1.0, 0.0, 0.0), freeze({}))
        guest = qemu.Guest(Placement(resource, "local", ()), "cloud1_test", "192.0.2.2")
        machine = Machine("local", True)
        with (
            mock.patch.dict("os.environ", {"CONTINUUM_QEMU_BRIDGE_NAME": bridge}, clear=True),
            mock.patch.object(machine, "process", side_effect=[[(["1\n"], [])], *probes]),
        ):
            generate.start(config, [machine], guests=(guest,))

    def test_default_and_connected_routes_select_the_gateway_in_guest_data(self):
        """Select the default gateway or connected source, never the network address."""
        for bridge, route in (
            ("br0", "default via 192.0.2.1 dev br0 src 192.0.2.99"),
            ("virbr0", "192.0.2.0/24 dev virbr0 proto kernel scope link src 192.0.2.1"),
        ):
            with self.subTest(bridge=bridge), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.render(root, bridge, [[([route], [])]])
                data = (root / "network_config_cloud1_test.yml").read_text(encoding="utf-8")
                self.assertIn("via: 192.0.2.1\n", data)

    def test_missing_gateway_stops_before_rendering_any_guest_files(self):
        """A usable bridge alone cannot justify writing domain or cloud-init files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertLogs(level="ERROR") as logs, self.assertRaises(SystemExit) as stopped:
                self.render(root, "br0", [[([], [])] for _ in range(4)])
            self.assertEqual(stopped.exception.code, 1)
            self.assertIn("Could not find gateway address", "\n".join(logs.output))
            self.assertEqual(list(root.iterdir()), [root / "id.pub"])

    def test_legacy_user_data_leaves_networking_to_nocloud(self):
        """Unpinned guests get the login key with no fixed password or late Netplan edits."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.render(root, "br0", [[(["default via 192.0.2.1 dev br0"], [])]])
            rendered = yaml.safe_load((root / "user_data_cloud1_test.yml").read_bytes())
        self.assertNotIn("runcmd", rendered)
        self.assertNotIn("write_files", rendered)
        user, = rendered["users"]
        self.assertEqual(user["name"], "cloud1_test")
        self.assertTrue(user["lock_passwd"])
        self.assertFalse(rendered["ssh_pwauth"])
        self.assertTrue(rendered["disable_root"])
        self.assertEqual(user["ssh_authorized_keys"], ["ssh-rsa test-key"])
        self.assertNotIn("ssh_keys", rendered)
        self.assertNotIn("chpasswd", rendered)


if __name__ == "__main__":
    unittest.main()
