"""Fresh owned QEMU networking joins the pure link plan to guest transport."""

# pylint: disable=protected-access

import json
import os
from pathlib import Path
import select
import socket
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from infrastructure.directed_links import EndpointPair, LinkProfile, plan_static_links
from modules.infrastructure.qemu import directed_links as runtime
from tests.unit.test_directed_links import _fixture, _network


class QemuDirectedLinksTests(unittest.TestCase):
    """Check effective guest scope, preflight ordering and owned process cleanup."""

    def launch(self, root, tiers=("cloud", "endpoint"), pairs=()):
        """Build an exact ordinary or paired endpoint link allocation."""
        resources, guests = _fixture(tiers)
        links = plan_static_links(_network(), resources, guests, endpoint_pairs=pairs)
        owner = Mock()
        launch = SimpleNamespace(owner=owner, links=links, config={
            "qemu_netperf": False, "infrastructure": {"base_path": str(root)},
        })
        deployment = SimpleNamespace(allocations=guests, bindings=(), ssh_key=root / "key",
                                     known_hosts=root / "known_hosts")
        return launch, deployment

    def transport(self, launch, *, wrong_route=False, foreign_qdisc=False, fail_tc=False):
        """Replace the guest SSH boundary with deterministic ip/tc outcomes."""
        def process(_config, argv, *, ssh, timeout_seconds):
            self.assertGreater(timeout_seconds, 0)
            guest = next(link.source for link in launch.links if link.source.ip in ssh)
            if argv[:4] == ["ip", "-j", "route", "get"]:
                source = "10.9.9.9" if wrong_route else guest.ip
                output = [{"dev": "ens2", "prefsrc": source}]
            elif argv[:4] == ["tc", "-j", "qdisc", "show"]:
                output = [{"kind": "htb" if foreign_qdisc else "fq_codel", "root": True}]
            elif argv[0] == "sudo":
                return [([], ["tc failure"] if fail_tc else [])]
            else:
                output = []
            return [([json.dumps(output)], [])]
        launch.owner.process.side_effect = process

    def test_ordinary_4g_executes_both_directions_and_binds_evidence(self):
        """Both configured directions execute and retain allocation identities."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            self.transport(launch)
            path = runtime.apply(launch, deployment)
            report = json.loads(path.read_text())
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["allocations"], [vars(guest) for guest in deployment.allocations])
        self.assertEqual(len(report["links"]), 2)
        effects = [call for call in launch.owner.process.call_args_list
                   if call.args[1][0] == "sudo"]
        self.assertTrue(effects)
        self.assertEqual({call.kwargs["ssh"].split("@")[1] for call in effects},
                         {guest.ip for guest in deployment.allocations})

    def test_all_routes_and_default_qdiscs_checked_before_any_tc_mutation(self):
        """A bad route or foreign qdisc cannot result in partial shaping."""
        for options in ({"wrong_route": True}, {"foreign_qdisc": True}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as temporary:
                launch, deployment = self.launch(Path(temporary))
                self.transport(launch, **options)
                with self.assertRaises(ValueError):
                    runtime.apply(launch, deployment)
                self.assertFalse(any(call.args[1][0] == "sudo"
                                     for call in launch.owner.process.call_args_list))
                path = Path(temporary) / ".continuum/network_validation.json"
                report = json.loads(path.read_text())
                self.assertEqual(report["status"], "failed")

    def test_asymmetric_pairs_keep_exact_peer_destinations(self):
        """Explicit peers never create a rule on an unrelated endpoint."""
        pair = EndpointPair(1, 2, LinkProfile(7, 0, 5), LinkProfile(11, 0, 12))
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary), ("endpoint",) * 3, (pair,))
            self.transport(launch)
            report = json.loads(runtime.apply(launch, deployment).read_text())
        self.assertEqual([link["profile"]["delay_ms"] for link in report["links"]], [7, 11])
        self.assertEqual(set(report["interfaces"]), {"1", "2"})

    def test_late_route_and_multi_interface_failures_precede_mutation(self):
        """Inspect every direction before issuing the first shaping command."""
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous), tempfile.TemporaryDirectory() as temporary:
                launch, deployment = self.launch(Path(temporary), ("cloud", "edge", "endpoint"))
                self.transport(launch)
                transport = launch.owner.process.side_effect
                count = 0

                def changed(config, argv, *, _transport=transport, _ambiguous=ambiguous, **kwargs):
                    nonlocal count
                    result = _transport(config, argv, **kwargs)
                    if argv[:4] == ["ip", "-j", "route", "get"]:
                        count += 1
                        if count == (6 if _ambiguous else 2):
                            rows = json.loads(result[0][0][0])
                            if _ambiguous:
                                rows.append(rows[0])
                            else:
                                rows[0]["dev"] = "ens3"
                            return [([json.dumps(rows)], [])]
                    return result

                launch.owner.process.side_effect = changed
                with self.assertRaises(ValueError):
                    runtime.apply(launch, deployment)
                self.assertFalse(any(call.args[1][0] == "sudo"
                                     for call in launch.owner.process.call_args_list))

    def test_command_failure_is_preserved_and_stops_execution(self):
        """Failed shaping retains the failing command's stderr."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            self.transport(launch, fail_tc=True)
            with self.assertRaisesRegex(RuntimeError, "tc failure"):
                runtime.apply(launch, deployment)
            path = Path(temporary) / ".continuum/network_validation.json"
            report = json.loads(path.read_text())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["commands"][-1]["stderr"], ["tc failure"])

    def test_focal_native_class_and_filter_text_is_retained_without_inferring_equality(self):
        """Focal tc returns class text even with -j; raw observations remain inspectable."""
        class_text = (
            "class htb 1:1 root leaf 10: prio 0 rate 7210Kbit ceil 7210Kbit "
            "burst 1598b cburst 1598b"
        )
        filter_text = "filter parent 1: protocol ip pref 1 u32 chain 0"
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            self.transport(launch)
            transport = launch.owner.process.side_effect

            def native(config, argv, **kwargs):
                if argv[0] == "tc" and "class" in argv:
                    return [([class_text], [])]
                if argv[0] == "tc" and "filter" in argv:
                    return [([filter_text], [])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = native
            report = json.loads(runtime.apply(launch, deployment).read_text())
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["effective_tc_comparison"], "not_performed")
        for observed in report["effective_tc"].values():
            self.assertEqual(observed["class"], {"format": "text", "raw": class_text})
            self.assertEqual(observed["filter"], {"format": "text", "raw": filter_text})
            self.assertEqual(observed["qdisc"]["format"], "json")
            self.assertEqual(observed["qdisc"]["data"], [{"kind": "fq_codel", "root": True}])
            self.assertEqual(json.loads(observed["qdisc"]["raw"]), observed["qdisc"]["data"])

    def test_route_and_stock_qdisc_text_still_fail_before_mutation(self):
        """Compatibility for readback cannot relax the route or stock-qdisc safety gate."""
        for target in ("route", "qdisc"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                launch, deployment = self.launch(Path(temporary))
                self.transport(launch)
                transport = launch.owner.process.side_effect

                def text(config, argv, *, _target=target, _transport=transport, **kwargs):
                    if _target in argv:
                        return [(["plain native text"], [])]
                    return _transport(config, argv, **kwargs)

                launch.owner.process.side_effect = text
                with self.assertRaises(json.JSONDecodeError):
                    runtime.apply(launch, deployment)
                path = Path(temporary) / ".continuum/network_validation.json"
                report = json.loads(path.read_text())
                self.assertEqual(report["status"], "failed")
                self.assertFalse(any(row["argv"][0] == "sudo" for row in report["commands"]))

    def test_probe_failure_closes_only_servers_started_for_exact_pair(self):
        """A partial probe failure closes each admitted netserver."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            launch.config["qemu_netperf"] = True
            self.transport(launch)
            transport = launch.owner.process.side_effect

            def fail_probe(config, argv, **kwargs):
                if argv[0] == "netperf":
                    return [(["partial output"], ["probe failed"])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = fail_probe
            servers = []

            def start(_deployment, guest, _budget, _records):
                server = Mock()
                server.guest = guest
                servers.append(server)
                return server

            with patch.object(runtime, "_Netserver", side_effect=start):
                with self.assertRaisesRegex(RuntimeError, "probe failed"):
                    runtime.apply(launch, deployment)
            self.assertEqual({server.guest.vm_id for server in servers}, {1, 2})
            for server in servers:
                server.close.assert_called_once_with()
            path = Path(temporary) / ".continuum/network_validation.json"
            report = json.loads(path.read_text())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["probes"]), 4)

    def test_netperf_keeps_roundtrip_units_and_forward_rate_separate(self):
        """TCP_RR measures RTT; TCP_STREAM is a separate measured forward rate."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            launch.config["qemu_netperf"] = True
            self.transport(launch)
            transport = launch.owner.process.side_effect

            def probes(config, argv, **kwargs):
                if argv[0] == "netperf":
                    return [(["1,90000,100000,1,2,3,4,5" if "TCP_RR" in argv
                              else "6.5"], [])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = probes
            with patch.object(runtime, "_Netserver") as server:
                report = json.loads(runtime.apply(launch, deployment).read_text())
            self.assertEqual(server.call_count, 2)
        self.assertEqual([row["value"] for row in report["measurements"]], [90, 6.5, 90, 6.5])
        self.assertEqual(report["measurements"][0]["probe"]["configured_added_rtt_ms"], 90)
        self.assertEqual(report["measurements"][1]["probe"]["configured_rate_mbps"], 7.21)

    def test_foreground_supervisor_cleans_owned_server_on_stop_and_disconnect(self):
        """Exercise real child ownership and cleanup without SSH or physical guests."""
        executable = '''#!/usr/bin/python3
import socket,sys,time
listener=socket.socket()
listener.bind((sys.argv[sys.argv.index("-L")+1],int(sys.argv[sys.argv.index("-p")+1])))
listener.listen()
while True:
    time.sleep(.1)
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "netserver").write_text(executable)
            (root / "netserver").chmod(0o700)
            for message in (b"stop\n", b""):
                with self.subTest(message=message), socket.socket() as allocation:
                    allocation.bind(("127.0.0.1", 0))
                    port = allocation.getsockname()[1]
                    allocation.close()
                    with subprocess.Popen(
                        ["/usr/bin/python3", "-I", "-c", runtime._SERVER,
                         "127.0.0.1", str(port), "10"],
                        env={"PATH": str(root)}, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    ) as supervisor:
                        self.assertTrue(select.select([supervisor.stdout], [], [], 6)[0])
                        ready = json.loads(supervisor.stdout.readline())
                        self.assertTrue(ready["ready"])
                        self.assertGreater(int(ready["start_ticks"]), 0)
                        output, errors = supervisor.communicate(message, timeout=5)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(ready["pid"], 0)
                    if message:
                        self.assertEqual(supervisor.returncode, 0, errors)
                        self.assertEqual(json.loads(output), {"stopped": True})
                    else:
                        self.assertNotEqual(supervisor.returncode, 0)
                        self.assertIn(b"lease disconnected", errors)
