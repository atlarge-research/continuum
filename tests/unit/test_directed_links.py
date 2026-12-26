"""Offline fixtures for explicit guest link and netperf planning."""

from dataclasses import replace
import unittest

from infrastructure.directed_links import (
    DirectedLink, EndpointPair, LinkProfile, NetperfObservation, collect_observations,
    plan_netperf, plan_static_links, render_tc,
)
from input.configuration.resolved_experiment import Network, Resource, VmSpec, freeze
from input.configuration.replay_inputs import BUILTIN_TRACE_PAIRS
from modules.infrastructure.qemu.deployment_state import GuestAllocation


def _fixture(tiers):
    resources = tuple(
        Resource(vm_id, f"group-{vm_id}", tier, 0, VmSpec(1, 1.0, 1.0, 0.0, 0.0), freeze({}))
        for vm_id, tier in enumerate(tiers, start=1)
    )
    guests = tuple(
        GuestAllocation(vm.vm_id, "local", f"{vm.tier}{vm.vm_id}", f"192.168.100.{vm.vm_id}")
        for vm in resources
    )
    return resources, guests


def _network(*, enabled=True, preset="4g", **overrides):
    return Network(enabled, preset, freeze(overrides))


class DirectedLinksTests(unittest.TestCase):
    """Check deterministic direction, exact guest scope and measured units."""

    def test_replay_keeps_core_profiles_separate_from_cellular_trace_capacity(self):
        """All admitted trace pairs use core shaping without a static 4g/5g rate cap."""
        resources, guests = _fixture(("cloud", "edge", "endpoint"))
        for preset, pair in BUILTIN_TRACE_PAIRS.items():
            for location, delay in (('', 0), ('eu_central_1', 3.125),
                                    ('eu_west_3', 7.5), ('us_east_1', 45)):
                with self.subTest(preset=preset, location=location):
                    settings = replace(_network(preset=preset, cloud_location=location,
                                                edge_location='base_edge'), trace_pair=pair)
                    links = plan_static_links(settings, resources, guests)
                    profiles = {(row.source.vm_id, row.target.vm_id): row.profile
                                for row in links}
                    self.assertEqual(profiles[1, 3],
                                     LinkProfile(delay, 0 if not location else .01,
                                                 1000 if not location else 10000))
                    self.assertEqual(profiles[3, 1], profiles[1, 3])
                    self.assertEqual(profiles[2, 3], LinkProfile(0, 0, 1000))
                    self.assertEqual(profiles[1, 2], LinkProfile(7.5, 2.5, 1000))

    def test_custom_replay_retains_numeric_core_override_precedence(self):
        """Explicit core settings override a selected location independently of trace bytes."""
        resources, guests = _fixture(("cloud", "edge", "endpoint"))
        settings = replace(_network(preset='custom_mahimahi', cloud_location='us_east_1',
                                    edge_location='aws_vodafone_edge',
                                    cloud_endpoint_latency_avg=12,
                                    cloud_endpoint_latency_var=2,
                                    cloud_endpoint_throughput=500),
                           trace_pair=next(iter(BUILTIN_TRACE_PAIRS.values())))
        profiles = {(row.source.vm_id, row.target.vm_id): row.profile
                    for row in plan_static_links(settings, resources, guests)}
        self.assertEqual(profiles[1, 3], LinkProfile(12, 2, 500))
        self.assertEqual(profiles[2, 3], LinkProfile(.07, .01, 10000))

    def test_replay_rejects_unknown_core_locations(self):
        """Misspelled locations cannot silently become zero-delay replay plans."""
        resources, guests = _fixture(("cloud", "endpoint"))
        for key in ('cloud_location', 'edge_location'):
            settings = replace(_network(preset='custom_mahimahi', **{key: 'typo'}),
                               trace_pair=next(iter(BUILTIN_TRACE_PAIRS.values())))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                plan_static_links(settings, resources, guests)

    def test_ordinary_4g_profiles_overrides_and_legacy_sentinel(self):
        """Preserve the existing static values and explicit override precedence."""
        resources, guests = _fixture(("cloud", "endpoint", "edge"))
        config = _network(cloud_endpoint_throughput=7.5, cloud_endpoint_latency_avg=-1)
        links = plan_static_links(config, resources[::-1], guests[::-1])
        self.assertEqual(links, plan_static_links(config, resources, guests))
        profiles = {(link.source.vm_id, link.target.vm_id): link.profile for link in links}
        self.assertEqual(profiles[1, 2], LinkProfile(45, 5, 7.5))
        self.assertEqual(profiles[2, 1], profiles[1, 2])
        self.assertEqual(profiles[2, 3], LinkProfile(7.5, 2.5, 7.21))
        self.assertEqual(len(links), 6)

    def test_mist_pairs_are_asymmetric_and_never_expand_to_unrelated_endpoints(self):
        """Apply only the explicit one-to-one peer relationships."""
        resources, guests = _fixture(("endpoint",) * 5)
        forward, reverse = LinkProfile(7.5, 1, 10), LinkProfile(21, 0, 6)
        pairs = (EndpointPair(4, 2, reverse, forward), EndpointPair(3, 1, forward, reverse))
        links = plan_static_links(_network(), resources, guests, endpoint_pairs=pairs)
        self.assertEqual(
            [(link.source.vm_id, link.target.vm_id, link.profile) for link in links],
            [(1, 3, reverse), (2, 4, forward), (3, 1, forward), (4, 2, reverse)],
        )
        commands = render_tc(links, {vm_id: "enp1s0" for vm_id in range(1, 5)})
        self.assertEqual(tuple(commands), (1, 2, 3, 4))
        self.assertIn("192.168.100.3/32", commands[1][2])
        self.assertNotIn("distribution", commands[1][-1])
        self.assertIn("enp1s0", commands[3][0])
        self.assertEqual(sum("root" in argv for argv in commands[3]), 1)

    def test_ordinary_destinations_share_aggregate_class_only_within_target_tier(self):
        """Preserve the legacy aggregate cap and exact filters for each target."""
        resources, guests = _fixture(("cloud", "endpoint", "edge", "endpoint"))
        settings = _network(
            cloud_edge_latency_avg=45, cloud_edge_latency_var=5, cloud_edge_throughput=7.21,
        )
        links = plan_static_links(settings, resources, guests)
        source = tuple(link for link in links if link.source.vm_id == 1)
        rendered = render_tc(source, {1: "ens2"})[1]
        classes = [argv[argv.index("classid") + 1] for argv in rendered if "classid" in argv]
        filters = {
            argv[-1]: argv[argv.index("flowid") + 1] for argv in rendered if "flowid" in argv
        }
        self.assertEqual(len(classes), 2)
        self.assertEqual(set(filters), {f"{guest.ip}/32" for guest in guests[1:]})
        self.assertEqual(filters[f"{guests[1].ip}/32"], filters[f"{guests[3].ip}/32"])
        self.assertNotEqual(filters[f"{guests[1].ip}/32"], filters[f"{guests[2].ip}/32"])

    def test_tc_class_limit_counts_classes_and_not_target_filters(self):
        """Many ordinary destinations with the same tier and profile share one class."""
        _, guests = _fixture(("cloud", "endpoint"))
        source = guests[0]
        profile = LinkProfile(1, 0, 1)
        links = tuple(
            DirectedLink(
                source,
                replace(guests[1], vm_id=index + 2, ip=f"10.1.{index // 256}.{index % 256}"),
                profile,
                ordinary_target_tier="endpoint",
            )
            for index in range(1000)
        )
        rendered = render_tc(links, {1: "ens2"})[1]
        self.assertEqual(sum("classid" in argv for argv in rendered), 1)
        self.assertEqual(sum("flowid" in argv for argv in rendered), 1000)

    def test_invalid_or_ambiguous_scope_and_profiles_fail(self):
        """Reject bad join keys, invalid scopes and inputs tc cannot represent."""
        resources, guests = _fixture(("endpoint", "endpoint", "cloud"))
        profile = LinkProfile(1, 0, 1)
        for pairs in (
            (EndpointPair(1, 1, profile, profile),),
            (EndpointPair(1, 3, profile, profile),),
            (EndpointPair(1, 2, profile, profile), EndpointPair(2, 1, profile, profile)),
        ):
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                plan_static_links(_network(), resources, guests, endpoint_pairs=pairs)
        for allocations in (guests[:-1], (guests[0], replace(guests[1], ip=guests[0].ip), guests[2])):
            with self.subTest(allocations=allocations), self.assertRaises(ValueError):
                plan_static_links(_network(), resources, allocations)
        for values in ((0, 1, 1), (1, 0, 0), (1, 0, 1e-10), (1, 0, 1e100), (float("nan"), 0, 1)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                LinkProfile(*values)
        with self.assertRaisesRegex(ValueError, "static"):
            plan_static_links(_network(preset="4g_us_verizon_mahimahi"), resources, guests)

    def test_tc_renderer_rejects_handle_overflow(self):
        """The legacy ordinal convention permits at most 999 distinct classes."""
        _, guests = _fixture(("cloud", "endpoint"))
        source = guests[0]
        links = tuple(
            DirectedLink(
                source,
                replace(guests[1], vm_id=index + 2, ip=f"10.1.{index // 256}.{index % 256}"),
                LinkProfile(1, 0, index + 1),
            )
            for index in range(1000)
        )
        with self.assertRaisesRegex(ValueError, "999"):
            render_tc(links, {1: "ens2"})

    def test_netperf_probes_every_mixed_tier_direction_in_vm_order(self):
        """Each nonself direction gets one latency and one throughput probe."""
        resources, guests = _fixture(("cloud", "cloud", "edge", "edge", "endpoint"))
        links = plan_static_links(_network(), resources[::-1], guests[::-1])
        pairs = [(a, b) for a in guests for b in guests if a != b]
        self.assertEqual([(link.source, link.target) for link in links], pairs)
        probes = plan_netperf(links[::-1])
        self.assertEqual(
            [(p.source_vm_id, p.target_vm_id, p.metric, p.argv[2]) for p in probes],
            [(a.vm_id, b.vm_id, metric, b.ip)
             for a, b in pairs for metric in ("rtt", "throughput")],
        )

    def test_netperf_uses_reverse_delay_and_keeps_measured_rate_separate(self):
        """Normalize measured TCP_RR microseconds and retain raw observation identity."""
        resources, guests = _fixture(("endpoint", "endpoint"))
        pair = EndpointPair(1, 2, LinkProfile(7, 0, 5), LinkProfile(11, 0, 12))
        links = plan_static_links(_network(), resources, guests, endpoint_pairs=(pair,))
        probes = plan_netperf(links, directions=((1, 2),))
        self.assertEqual([probe.metric for probe in probes], ["rtt", "throughput"])
        self.assertEqual(probes[0].configured_added_rtt_ms, 18)
        self.assertEqual(probes[1].configured_rate_mbps, 5)
        self.assertEqual(probes[0].argv[2], guests[1].ip)
        observations = (
            NetperfObservation(1, 2, "rtt", 0, "1000,12000,22000,300,4,9000,18000,21000", ""),
            NetperfObservation(1, 2, "throughput", 0, "TCP STREAM TEST\nThroughput\n1 2 3 4 4.25", ""),
        )
        results = collect_observations(probes, observations[::-1])
        self.assertEqual([(row.value, row.unit) for row in results], [(12.0, "ms"), (4.25, "Mbps")])
        for invalid in (
            observations[:-1], (*observations, observations[0]),
            (replace(observations[0], returncode=1), observations[1]),
            (replace(observations[0], stdout="not a metric"), observations[1]),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                collect_observations(probes, invalid)

    def test_disabled_shaping_preserves_probe_scope_without_expectations(self):
        """Unshaped data carries no latency or throughput expectations."""
        resources, guests = _fixture(("cloud", "endpoint"))
        links = plan_static_links(_network(enabled=False, preset="dynamic"), resources, guests)
        self.assertEqual(len(links), 2)
        self.assertEqual(render_tc(links, {}), {})
        self.assertTrue(all(
            probe.configured_added_rtt_ms is None and probe.configured_rate_mbps is None
            for probe in plan_netperf(links)
        ))

    def test_netperf_rejects_numeric_tails_without_the_expected_banner_and_heading(self):
        """Accept the two known report formats and refuse unrelated numeric rows."""
        resources, guests = _fixture(("cloud", "cloud"))
        probes = plan_netperf(plan_static_links(_network(), resources, guests),
                              directions=((1, 2),))
        rtt_row = "1000,12000,22000,300,4,9000,18000,21000"
        stream_row = "1 2 3 4 4.25"
        rtt_heading = "Minimum Mean Maximum Stddev Transaction p50 p90 p99"
        rtt = NetperfObservation(
            1, 2, "rtt", 0, f"TCP REQUEST/RESPONSE TEST\n{rtt_heading}\n{rtt_row}", "",
        )
        stream = NetperfObservation(
            1, 2, "throughput", 0, f"TCP STREAM TEST\nThroughput\n{stream_row}", "",
        )
        self.assertEqual(probes[1].configured_rate_mbps, 1000)
        self.assertEqual([row.value for row in collect_observations(probes, (rtt, stream))],
                         [12.0, 4.25])
        for changed in (
            replace(rtt, stdout=f"unrelated benchmark\n{rtt_row}"),
            replace(rtt, stdout=f"TCP REQUEST/RESPONSE TEST\nother output\n{rtt_row}"),
            replace(rtt, stdout=f"{rtt.stdout}\n{rtt_row}"),
            replace(stream, stdout=f"TCP STREAM TEST\nother output\n{stream_row}"),
            replace(stream, stdout=f"{stream.stdout}\n{stream_row}"),
            replace(stream, stderr="netperf failed"),
            replace(stream, stdout="0"),
            replace(stream, stdout="-1"),
            replace(stream, stdout="1e999"),
        ):
            rows = (changed, stream) if changed.metric == "rtt" else (rtt, changed)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                collect_observations(probes, rows)
