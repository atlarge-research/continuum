"""Public explicit endpoint-pair intent, binding and reproducibility contracts."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from infrastructure.directed_links import plan_netperf, plan_static_links
from input.configuration.infrastructure_schema_validation import validate_network
from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_experiment import SourceIdentity
from input.configuration.resolved_lock import load_lock, prepare_lock, write_lock
from modules.infrastructure.qemu.deployment_state import GuestAllocation


def _intent():
    return {
        "run": {"targets": ["infrastructure"]},
        "infrastructure": {
            "clusters": [
                {"id": "workers", "tier": "endpoint", "resources": {"vms": {
                    "count": 1, "spec": {"cores": 2, "memory_gb": 4},
                }}},
                {"id": "senders", "tier": "endpoint", "resources": {"vms": {
                    "count": 1, "spec": {"cores": 1, "memory_gb": 1},
                }}},
            ],
            "network": {"emulation": True},
        },
    }


def _pair(first=1, second=2):
    return {
        "first_vm_id": first,
        "second_vm_id": second,
        "forward": {"delay_ms": 7.5, "jitter_ms": 0, "rate_mbps": 7.5},
        "reverse": {"delay_ms": 12, "jitter_ms": 1, "rate_mbps": 5},
    }


def _resolve(intent):
    sources = tuple(
        SourceIdentity(Path(f"/tmp/endpoint-pair-{role}.yaml"), "0" * 64)
        for role in ("experiment", "environment", "software")
    )
    return resolve_documents(
        intent,
        {"provider": {"name": "qemu", "config": {"base_path": "/tmp/endpoint-pair"}}},
        {"software": {"modules": []}},
        sources,
    )


class EndpointPairConfigurationTests(unittest.TestCase):
    """Reject ambiguous pairs before effects and lock their directed meaning."""

    def setUp(self):
        self.intent = _intent()
        self.network = self.intent["infrastructure"]["network"]
        self.network["endpoint_pairs"] = [_pair()]

    def test_pair_binds_sorted_vm_ids_and_distinct_specs_to_asymmetric_link_plan(self):
        """Two differently sized endpoint groups retain the explicit directional settings."""
        resolved = _resolve(self.intent)
        resources = resolved.infrastructure.resources
        self.assertEqual(
            [(vm.vm_id, vm.cluster_id, vm.spec.cores, vm.spec.memory_gb) for vm in resources],
            [(1, "senders", 1, 1.0), (2, "workers", 2, 4.0)],
        )
        pairs = resolved.infrastructure.network.endpoint_pairs
        guests = tuple(
            GuestAllocation(vm.vm_id, "local", f"endpoint{vm.vm_id}",
                            f"192.168.100.{vm.vm_id}") for vm in resources
        )
        links = plan_static_links(resolved.infrastructure.network, resources, guests,
                                  endpoint_pairs=pairs)
        self.assertEqual(
            [(row.source.vm_id, row.target.vm_id, row.profile.delay_ms, row.profile.rate_mbps)
             for row in links],
            [(1, 2, 7.5, 7.5), (2, 1, 12, 5)],
        )
        probes = plan_netperf(links)
        self.assertEqual([probe.configured_added_rtt_ms for probe in probes[::2]], [19.5, 19.5])
        with self.assertRaises(FrozenInstanceError):
            pairs[0].first_vm_id = 9

    def test_pair_order_is_canonical_without_reversing_direction(self):
        """Reordering declarations cannot change locked intent or reverse a profile."""
        for cluster in self.intent["infrastructure"]["clusters"]:
            cluster["resources"]["vms"]["count"] = 2
        self.network["endpoint_pairs"] = [_pair(4, 2), _pair(3, 1)]
        first = _resolve(self.intent)
        self.network["endpoint_pairs"].reverse()
        second = _resolve(self.intent)
        self.assertEqual(first, second)
        pairs = first.infrastructure.network.endpoint_pairs
        self.assertEqual([(pair.first_vm_id, pair.second_vm_id) for pair in pairs],
                         [(3, 1), (4, 2)])
        self.assertEqual((pairs[0].forward.delay_ms, pairs[0].reverse.delay_ms), (7.5, 12))
        self.assertEqual(prepare_lock(first).serialized, prepare_lock(second).serialized)

    def test_invalid_pair_structure_and_vm_bindings_are_rejected(self):
        """Reject partial, ambiguous, reused, missing and non-endpoint VM identities."""
        invalid_pairs = [
            None, {}, "1:2", [None], [{}],
            [{**_pair(), "unexpected": True}],
            [{key: value for key, value in _pair().items() if key != "reverse"}],
            [{**_pair(), "forward": None}],
            [{**_pair(), "reverse": {"delay_ms": 1, "rate_mbps": 1}}],
            [{**_pair(), "forward": {**_pair()["forward"], "unknown": 1}}],
            [_pair(True, 2)], [_pair(1.0, 2)], [_pair(0, 2)], [_pair(-1, 2)],
            [_pair(1, 1)], [_pair(1, 3)], [_pair(), _pair(2, 1)],
        ]
        for pairs in invalid_pairs:
            with self.subTest(pairs=pairs):
                self.network["endpoint_pairs"] = pairs
                with self.assertRaisesRegex(ValueError, "infrastructure.network.endpoint_pairs"):
                    _resolve(self.intent)
        self.network["endpoint_pairs"] = [_pair()]
        self.intent["infrastructure"]["clusters"][0]["tier"] = "cloud"
        with self.assertRaisesRegex(ValueError, "endpoint"):
            _resolve(self.intent)

    def test_invalid_static_profile_numbers_are_rejected(self):
        """Reject unrepresentable netem/HTB values in either direction before effects."""
        invalid = {
            "delay_ms": [True, "1", None, float("nan"), float("inf"), 10**400,
                         -1, 1e-10, 1e20],
            "jitter_ms": [False, "0", -1, 1e-10, float("inf")],
            "rate_mbps": [True, "5", 0, -1, 1e-10, float("nan"), 1e30],
        }
        for direction in ("forward", "reverse"):
            for key, values in invalid.items():
                for value in values:
                    with self.subTest(direction=direction, key=key, value=value):
                        pair = _pair()
                        pair[direction][key] = value
                        self.network["endpoint_pairs"] = [pair]
                        with self.assertRaisesRegex(
                            ValueError, "infrastructure.network.endpoint_pairs"
                        ):
                            _resolve(self.intent)
        pair = _pair()
        pair["forward"].update(delay_ms=0, jitter_ms=1)
        self.network["endpoint_pairs"] = [pair]
        with self.assertRaisesRegex(ValueError, "jitter"):
            _resolve(self.intent)

    def test_pairs_allow_same_cluster_specs_and_zero_delay_with_disabled_emulation(self):
        """Distinct specs are a pilot choice; disabled emulation retains only probe scope."""
        cluster = self.intent["infrastructure"]["clusters"][0]
        cluster["resources"]["vms"]["count"] = 2
        self.intent["infrastructure"]["clusters"] = [cluster]
        self.network["endpoint_pairs"][0]["forward"].update(delay_ms=0, jitter_ms=0)
        self.network["emulation"] = False
        resolved = _resolve(self.intent)
        guests = tuple(
            GuestAllocation(vm.vm_id, "local", f"endpoint{vm.vm_id}",
                            f"192.168.100.{vm.vm_id}")
            for vm in resolved.infrastructure.resources
        )
        links = plan_static_links(
            resolved.infrastructure.network, resolved.infrastructure.resources, guests,
            endpoint_pairs=resolved.infrastructure.network.endpoint_pairs,
        )
        self.assertEqual([(link.source.vm_id, link.target.vm_id) for link in links],
                         [(1, 2), (2, 1)])
        self.assertEqual([link.profile for link in links], [None, None])

    def test_lock_replays_pairs_and_direction_changes_invalidate_resume(self):
        """Replay preserves pair intent and detects independently altered lock settings."""
        original = _resolve(self.intent)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "lock.json"
            prepared = write_lock(path, original)
            replayed, _ = load_lock(path)
            self.assertEqual(replayed, original)
            self.assertEqual(prepare_lock(replayed).serialized, prepared.serialized)
            self.network["endpoint_pairs"][0]["reverse"]["delay_ms"] = 13
            changed = prepare_lock(_resolve(self.intent))
            self.assertNotEqual(changed.resume_fingerprint, prepared.resume_fingerprint)
            for malformed in (False, True):
                with self.subTest(malformed=malformed):
                    document = json.loads(prepared.serialized)
                    network = document["payload"]["settings"]["infrastructure"]["network"]
                    pair = network["endpoint_pairs"][0]
                    if malformed:
                        pair["second_vm_id"] = 1
                    else:
                        pair["forward"]["rate_mbps"] = 99
                    encoded = json.dumps(document["payload"], sort_keys=True,
                                         separators=(",", ":"))
                    document["payload_sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
                    path.write_text(json.dumps(document), encoding="utf-8")
                    with self.assertRaisesRegex(
                        ValueError, "endpoint_pairs" if malformed else "recomputed"
                    ):
                        load_lock(path)

    def test_omitted_and_empty_pairs_preserve_unpaired_lock_shape_and_bytes(self):
        """An empty pair declaration does not invalidate existing unpaired locks."""
        del self.network["endpoint_pairs"]
        without = prepare_lock(_resolve(self.intent))
        self.network["endpoint_pairs"] = []
        empty = prepare_lock(_resolve(self.intent))
        self.assertEqual(without.serialized, empty.serialized)
        network = json.loads(empty.serialized)["payload"]["settings"]["infrastructure"]["network"]
        self.assertEqual(network, {"emulation": True, "wireless_preset": "4g", "overrides": {}})

    def test_legacy_schema_rejects_pairs_instead_of_losing_requested_links(self):
        """The retired flat runtime cannot accept and then discard new paired intent."""
        with self.assertRaisesRegex(ValueError, "endpoint_pairs"):
            validate_network(deepcopy(self.network), Path("legacy.yaml"),
                             "infrastructure.network", set(), (), ())
