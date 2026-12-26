"""Fresh owned QEMU networking joins the pure link plan to guest transport."""

# pylint: disable=protected-access

import json
from functools import partial
import os
from pathlib import Path
import select
import shlex
import socket
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from infrastructure.directed_links import EndpointPair, LinkProfile, plan_static_links
from infrastructure import machine as machine_module
from modules.infrastructure.qemu import directed_links as runtime
from tests.unit.test_directed_links import _fixture, _network
from tests.unit.test_tc_policy import native_fixture


class QemuDirectedLinksTests(unittest.TestCase):
    """Check effective guest scope, preflight ordering and owned process cleanup."""

    def test_guest_transport_preserves_literal_observer_operands(self):
        """OpenSSH's remote shell receives the complete Python source as one operand."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = self.launch(root)
            launch.owner = machine_module.Machine('local', True)
            launch.config.update(ssh_key=str(root / 'key'), ssh_pinned_host_keys=True,
                                 ssh_known_hosts_file=str(root / 'known_hosts'))
            report = {'commands': []}
            command = runtime._command(launch, deployment, report)
            for argv in (['python3', '-I', '-c', runtime._TC_SOURCE, 'ens2'],
                         ['ip', '-j', 'route', 'get', '192.0.2.3'],
                         ['sudo', '-n', 'tc', 'qdisc', 'show', 'dev', 'ens2']):
                with self.subTest(program=argv[0]), patch.object(
                        machine_module, '_run_bounded_command', return_value=[(['{}'], [])]
                ) as execute:
                    command(1, argv)
                    final = execute.call_args.args[0]
                    destination = final.index('--') + 1
                    self.assertEqual(shlex.split(' '.join(final[destination + 1:])), argv)
                    self.assertEqual(execute.call_args.args[-1], 30)
                    self.assertIn('StrictHostKeyChecking=yes', final)
                    self.assertEqual(report['commands'][-1]['argv'], argv)

    def test_retained_network_observes_unchanged_policy_without_reapplying_it(self):
        """A same-plan retained check preserves its baseline and performs no tc mutation."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = self.launch(root)
            self.transport(launch)
            prior = runtime.apply(launch, deployment)
            raw = prior.read_bytes()
            launch.owner.process.reset_mock()
            output = root / "retained-network.json"
            verified = runtime.verify_retained(launch, deployment, raw, output)
            report = json.loads(verified.read_bytes())
            self.assertEqual(prior.read_bytes(), raw)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["effective_tc_comparison"], "passed_selected_policy_fields")
            self.assertEqual(report["retained_tc_comparison"],
                             "prior_observations_except_htb_packet_counter")
            self.assertTrue(launch.owner.process.called)
            self.assertFalse(any(call.args[1][0] == "sudo"
                                 for call in launch.owner.process.call_args_list))

    def test_retained_changed_route_or_tc_keeps_failed_receipt_and_never_repairs(self):
        """Mismatch fails before probes; the original baseline bytes are immutable."""
        for changed in ("route", "tc"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                launch, deployment = self.launch(root)
                self.transport(launch)
                prior = runtime.apply(launch, deployment)
                raw = prior.read_bytes()
                self.transport(launch, wrong_route=changed == "route",
                               foreign_qdisc=changed == "tc")
                launch.owner.process.reset_mock()
                output = root / "failed-network.json"
                with patch.object(runtime, "_Netserver") as server, self.assertRaises(ValueError):
                    runtime.verify_retained(launch, deployment, raw, output)
                server.assert_not_called()
                self.assertEqual(json.loads(output.read_bytes())["status"], "failed")
                self.assertEqual(prior.read_bytes(), raw)
                self.assertFalse(any(call.args[1][0] == "sudo"
                                     for call in launch.owner.process.call_args_list))

    def test_retained_gateway_change_with_same_source_and_interface_is_rejected(self):
        """A route may still use ens2 while its selected next hop has changed."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = self.launch(root)
            self.transport(launch)
            raw = runtime.apply(launch, deployment).read_bytes()
            transport = launch.owner.process.side_effect

            def changed(config, argv, **kwargs):
                result = transport(config, argv, **kwargs)
                if argv[:4] == ["ip", "-j", "route", "get"]:
                    rows = json.loads(result[0][0][0])
                    rows[0]["gateway"] = "10.9.9.1"
                    return [([json.dumps(rows)], [])]
                return result

            launch.owner.process.side_effect = changed
            output = root / "changed-route.json"
            with patch.object(runtime, "_Netserver") as server, self.assertRaises(ValueError):
                runtime.verify_retained(launch, deployment, raw, output)
            server.assert_not_called()
            self.assertEqual(json.loads(output.read_bytes())["status"], "failed")

    def test_retained_malformed_or_other_guest_baseline_precedes_guest_commands(self):
        """Authentication by the caller does not relax exact local plan and guest binding."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = self.launch(root)
            self.transport(launch)
            prior = runtime.apply(launch, deployment)
            altered = json.loads(prior.read_bytes())
            altered["allocations"][0]["ip"] = "10.9.9.9"
            duplicate = json.loads(prior.read_bytes())
            route = next(row for row in duplicate["commands"] if row["argv"][0] == "ip")
            duplicate["commands"].append(route)
            missing = json.loads(prior.read_bytes())
            first = next(index for index, row in enumerate(missing["commands"])
                         if row["argv"][0] == "ip")
            missing["commands"].pop(first)
            baselines = (b"{}\n", *(runtime.canonical_json(value) + b"\n"
                                     for value in (altered, duplicate, missing)))
            for ordinal, raw in enumerate(baselines):
                launch.owner.process.reset_mock()
                with self.subTest(ordinal=ordinal), self.assertRaises(ValueError):
                    runtime.verify_retained(launch, deployment, raw,
                                            root / f"failed-{ordinal}.json")
                launch.owner.process.assert_not_called()

    def test_retained_output_cannot_overwrite_or_alias_the_prior_report(self):
        """No retained verification may replace the workspace's immutable seed snapshot."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = self.launch(root)
            self.transport(launch)
            prior = runtime.apply(launch, deployment)
            raw = prior.read_bytes()
            alias = root / "alias.json"
            alias.symlink_to(prior)
            for output in (prior, alias):
                with self.subTest(output=output), self.assertRaises((ValueError, FileExistsError)):
                    runtime.verify_retained(launch, deployment, raw, output)
            self.assertEqual(prior.read_bytes(), raw)

    def test_retained_ignores_only_htb_packet_counter_and_preserves_both_values(self):
        """Runtime counters can advance; r2q, queue length, parents and rates cannot change."""
        for change, allowed in (({"direct_packets_stat": 999}, True),
                                ({"direct_packets_stat": True}, False),
                                ({"direct_packets_stat": -1}, False), ("missing", False),
                                ({"direct_qlen": 999}, False), ({"r2q": 11}, False)):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                launch, deployment = self.launch(root)
                self.transport(launch)
                prior = json.loads(runtime.apply(launch, deployment).read_bytes())
                rows = json.loads(json.dumps(prior['effective_tc']['1']['qdisc']['data']))
                for observed in prior["effective_tc"].values():
                    observed["qdisc"] = {"format": "json", "raw": json.dumps(rows),
                                         "data": json.loads(json.dumps(rows))}
                transport = launch.owner.process.side_effect

                def current(config, argv, *, selected_change, expected_rows,
                            original_transport, **kwargs):
                    if argv[:3] == ["tc", "-j", "qdisc"]:
                        actual = json.loads(json.dumps(expected_rows))
                        if selected_change == "missing":
                            actual[0]["options"].pop("direct_packets_stat")
                        else:
                            actual[0]["options"].update(selected_change)
                        return [([json.dumps(actual)], [])]
                    return original_transport(config, argv, **kwargs)

                launch.owner.process.side_effect = partial(
                    current, selected_change=change, expected_rows=rows,
                    original_transport=transport)
                output = root / "retained-network.json"
                if allowed:
                    runtime.verify_retained(launch, deployment,
                                            runtime.canonical_json(prior) + b"\n", output)
                    report = json.loads(output.read_bytes())
                    self.assertTrue(report["ignored_tc_counters"])
                    self.assertTrue(all(row["prior"] == 7 and row["current"] == 999
                                        for row in report["ignored_tc_counters"]))
                    self.assertEqual(report["effective_tc"]["1"]["qdisc"]["data"][0]
                                     ["options"]["direct_packets_stat"], 999)
                else:
                    with self.assertRaises(ValueError):
                        runtime.verify_retained(launch, deployment,
                                                runtime.canonical_json(prior) + b"\n", output)

    def test_retained_probe_failure_stops_every_owned_netserver_and_keeps_policy(self):
        """Requested fresh probes reuse owned leases; failure never calls tc repair."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = self.launch(root)
            self.transport(launch)
            prior = runtime.apply(launch, deployment)
            raw = prior.read_bytes()
            # Exercise the probe executor independently of same-config coordinator admission.
            launch.config["qemu_netperf"] = True
            transport = launch.owner.process.side_effect

            def failure(config, argv, **kwargs):
                if argv[0] == "netperf":
                    return [([], ["probe failed"])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = failure
            output = root / "failed-probes.json"
            with patch.object(runtime, "_Netserver") as server, \
                 self.assertRaisesRegex(RuntimeError, "probe failed"):
                runtime.verify_retained(launch, deployment, raw, output)
            self.assertEqual(server.call_count, 2)
            self.assertEqual(server.return_value.close.call_count, 2)
            self.assertEqual(prior.read_bytes(), raw)
            self.assertEqual(json.loads(output.read_bytes())["status"], "failed")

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
        shaped = set()
        commands = runtime.render_tc(launch.links, {link.source.vm_id: 'ens2'
                                                   for link in launch.links})

        def process(_config, argv, *, ssh, timeout_seconds):
            self.assertGreater(timeout_seconds, 0)
            guest = next(link.source for link in launch.links if link.source.ip in ssh)
            if argv[:4] == ["ip", "-j", "route", "get"]:
                source = "10.9.9.9" if wrong_route else guest.ip
                output = [{"dev": "ens2", "prefsrc": source}]
            elif argv[:4] == ["tc", "-j", "qdisc", "show"]:
                output = [{"kind": "htb" if foreign_qdisc else "fq_codel", "root": True}]
                if guest.vm_id in shaped:
                    output = native_fixture(commands[guest.vm_id])[2]
            elif argv[0] == "sudo":
                shaped.add(guest.vm_id)
                return [([], ["tc failure"] if fail_tc else [])]
            elif argv[:3] == ['python3', '-I', '-c']:
                output = native_fixture(commands[guest.vm_id])[0]
            elif argv[:3] == ['tc', 'filter', 'show']:
                return [([native_fixture(commands[guest.vm_id])[1]], [])]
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

    def test_kernel_policy_failure_preserves_raw_observation_before_probes(self):
        """A wrong native rate cannot receive a comparison pass or start measurement."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            launch.config['qemu_netperf'] = True
            self.transport(launch)
            transport = launch.owner.process.side_effect

            def wrong(config, argv, **kwargs):
                result = transport(config, argv, **kwargs)
                if argv[:3] == ['python3', '-I', '-c']:
                    observed = json.loads(result[0][0][0])
                    observed['class'] = []
                    return [([json.dumps(observed)], [])]
                return result

            launch.owner.process.side_effect = wrong
            with patch.object(runtime, '_Netserver') as server, self.assertRaises(ValueError):
                runtime.apply(launch, deployment)
            server.assert_not_called()
            report = json.loads((Path(temporary) / '.continuum/network_validation.json').read_bytes())
            self.assertEqual(report['status'], 'failed')
            self.assertEqual(report['effective_tc_comparison'], 'not_performed')
            self.assertEqual(report['native_tc']['1']['data']['class'], [])
            self.assertEqual(json.loads(report['native_tc']['1']['raw']),
                             report['native_tc']['1']['data'])

    def test_focal_class_text_is_retained_with_exact_binary_policy_comparison(self):
        """Lossy class text remains inspectable; exact fields come from the kernel dump."""
        class_text = (
            "class htb 1:1 root leaf 10: prio 0 rate 7210Kbit ceil 7210Kbit "
            "burst 1598b cburst 1598b"
        )
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            self.transport(launch)
            transport = launch.owner.process.side_effect

            def native(config, argv, **kwargs):
                if argv[0] == "tc" and "class" in argv:
                    return [([class_text], [])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = native
            report = json.loads(runtime.apply(launch, deployment).read_text())
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["effective_tc_comparison"], "passed_selected_policy_fields")
        for observed in report["effective_tc"].values():
            self.assertEqual(observed["class"], {"format": "text", "raw": class_text})
            self.assertEqual(observed["filter"]["format"], "text")
            self.assertIn("match ", observed["filter"]["raw"])
            self.assertEqual(observed["qdisc"]["format"], "json")
            self.assertEqual(observed["qdisc"]["data"][0]["kind"], "htb")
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

    def test_replay_listener_override_preserves_ordinary_probe_destinations(self):
        """Only the selected endpoint listener follows the replay DNAT destination."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            for overrides in (None, {2: '10.0.0.1'}):
                seen = {}

                # Bind this iteration's mutable observation sink for the synchronous callback.
                # pylint: disable-next=dangerous-default-value
                def start(_deployment, guest, _budget, records, bindings=seen, **options):
                    bindings[guest.vm_id] = options.get('listener_address', guest.ip)
                    records.append({'vm_id': guest.vm_id,
                                    'listener_address': bindings[guest.vm_id]})
                    return Mock()

                def command(_vm_id, argv, timeout=30):
                    del timeout
                    self.assertNotIn('10.0.0.1', argv)
                    raise RuntimeError('stop after selecting both listeners')

                report = {}
                with (patch.object(runtime, '_Netserver', side_effect=start),
                      self.assertRaisesRegex(RuntimeError, 'stop after')):
                    runtime._measure(launch, deployment, report, command,
                                     listener_addresses=overrides)
                self.assertEqual(seen[1], deployment.allocations[0].ip)
                self.assertEqual(seen[2], overrides[2] if overrides
                                 else deployment.allocations[1].ip)

    def test_netserver_command_and_receipt_use_selected_listener_address(self):
        """The SSH supervisor receives the same binding recorded for review."""
        with tempfile.TemporaryDirectory() as temporary:
            _launch, deployment = self.launch(Path(temporary))
            guest = deployment.allocations[0]
            for selected in (None, '10.0.0.1'):
                header = iter(b'{"pid":123,"start_ticks":"456","ready":true}\n')
                records = []
                with (patch.object(runtime.subprocess, 'Popen') as start,
                      patch.object(runtime.select, 'select', return_value=([1], [], [])),
                      patch.object(runtime.os, 'read',
                                   side_effect=lambda *_, stream=header: bytes([next(stream)]))):
                    runtime._Netserver(deployment, guest, 30, records, listener_address=selected)
                address = guest.ip if selected is None else selected
                self.assertEqual(shlex.split(start.call_args.args[0][-1])[-3:],
                                 [address, '12865', '30'])
                self.assertEqual(records[0]['listener_address'], address)

    def test_netperf_keeps_roundtrip_units_and_forward_rate_separate(self):
        """Record native reports and scalar replies with the correct direction and units."""
        latency_lines = [
            "MIGRATED TCP REQUEST/RESPONSE TEST from 0.0.0.0 port 0",
            "Minimum Mean Maximum Stddev Transaction 50th 90th 99th",
            "Latency Latency Latency Latency Rate Percentile Percentile Percentile",
            "Microseconds Microseconds Microseconds Microseconds Tran/s Latency Latency Latency",
            "74503 91700.29 193985 12030.85 10.700 91666 99000 108888",
        ]
        throughput_lines = [
            "MIGRATED TCP STREAM TEST from 0.0.0.0 port 0",
            "Recv Send Send",
            "Socket Socket Message Elapsed",
            "Size Size Size Time Throughput",
            "bytes bytes bytes secs. 10^6bits/sec",
            "131072 16384 16384 13.30 6.24",
        ]
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            launch.config["qemu_netperf"] = True
            self.transport(launch)
            transport = launch.owner.process.side_effect

            def probes(config, argv, **kwargs):
                if argv[0] == "netperf":
                    if argv[2] == deployment.allocations[1].ip:
                        return [(latency_lines if "TCP_RR" in argv else throughput_lines, [])]
                    return [(["1,90000,100000,1,2,3,4,5" if "TCP_RR" in argv else "6.5"], [])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = probes
            with patch.object(runtime, "_Netserver") as server:
                report = json.loads(runtime.apply(launch, deployment).read_text())
            self.assertEqual(server.call_count, 2)
        rows = report["measurements"]
        self.assertEqual([row["value"] for row in rows], [91.70029, 6.24, 90, 6.5])
        self.assertEqual(rows[0]["observation"]["stdout"], "\n".join(latency_lines))
        self.assertEqual(rows[1]["observation"]["stdout"], "\n".join(throughput_lines))
        self.assertEqual(rows[0]["probe"]["configured_added_rtt_ms"], 90)
        self.assertEqual(rows[1]["probe"]["configured_rate_mbps"], 7.21)

    def test_link_setup_propagates_report_write_failure(self):
        """Do not return a successful link check when the report cannot be saved."""
        with tempfile.TemporaryDirectory() as temporary:
            launch, deployment = self.launch(Path(temporary))
            self.transport(launch)
            with patch.object(runtime, "write_private_receipt", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    runtime.apply(launch, deployment)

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
