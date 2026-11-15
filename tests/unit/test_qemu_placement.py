"""Offline tests for per-VM QEMU placement."""

import unittest

from input.configuration.resolved_experiment import Resource, VmSpec, freeze
from modules.infrastructure.qemu.placement import HostCapacity, place_resources


def _resource(vm_id, cluster_id, tier, spec, *, controller=False):
    tags = {"tier": tier, "cluster": cluster_id}
    if controller:
        tags["role"] = "controller"
    return Resource(vm_id, cluster_id, tier, 0, spec, freeze(tags))


_SMALL = VmSpec(1, 1.0, 0.5, 100.0, 50.0)
_LARGE = VmSpec(2, 4.0, 0.75, 300.0, 120.0)
_FIRST = HostCapacity("first", (12, 1, 8))
_SECOND = HostCapacity("second", (24, 8, 2, 16))


class QemuPlacementTests(unittest.TestCase):
    """Placement keeps resource identity and owner-local CPU accounting."""

    def test_explicit_owner_map_overrides_balance_without_changing_vm_identity(self):
        """The operator selects owners; source/tier ordering remains deterministic."""
        resources = (_resource(2, 'endpoint', 'endpoint', _SMALL),
                     _resource(1, 'cloud', 'cloud', _LARGE, controller=True))
        rows = place_resources(resources, (_FIRST, _SECOND), cpu_pin=False,
                               owner_by_vm={1: 'second', 2: 'first'})
        self.assertEqual([(row.resource.vm_id, row.owner_id, row.cpu_pins) for row in rows],
                         [(1, 'second', ()), (2, 'first', ())])
        self.assertEqual(rows[0].resource, resources[1])

    def test_explicit_pins_use_only_selected_owner_and_fail_on_its_exhaustion(self):
        """An unselected owner's free cores cannot replace the requested placement."""
        resources = (_resource(1, 'cloud', 'cloud', _LARGE, controller=True),
                     _resource(2, 'endpoint', 'endpoint', _SMALL))
        rows = place_resources(resources, (_FIRST, _SECOND), cpu_pin=True,
                               owner_by_vm={1: 'second', 2: 'second'})
        self.assertEqual([row.cpu_pins for row in rows], [(2, 8), (16,)])
        with self.assertRaisesRegex(ValueError, 'VM 1.*first.*CPU'):
            place_resources(resources, (HostCapacity('first', (1,)), _SECOND), cpu_pin=True,
                            owner_by_vm={1: 'first', 2: 'second'})

    def test_explicit_owner_map_requires_exact_valid_vm_and_owner_sets(self):
        """Missing/extra/boolean IDs and unknown owners fail before returning placements."""
        resources = (_resource(1, 'cloud', 'cloud', _SMALL),)
        for mapping in ({}, {2: 'first'}, {1: 'first', 2: 'first'}, {True: 'first'},
                        {'1': 'first'}, {1: 'unknown'}, {1: []}, []):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                place_resources(resources, (_FIRST, _SECOND), cpu_pin=False,
                                owner_by_vm=mapping)

    def test_place_preserves_vm_specs_and_orders_resources_by_tier_role_and_id(self):
        """A later controller ID takes precedence over other cloud IDs."""
        controller = _resource(7, "control", "cloud", _LARGE, controller=True)
        cloud_small = _resource(4, "small", "cloud", _SMALL)
        cloud_large = _resource(5, "large", "cloud", _LARGE)
        edge = _resource(3, "edge", "edge", _SMALL)
        endpoint = _resource(2, "endpoint", "endpoint", _SMALL)

        rows = place_resources(
            (edge, cloud_large, endpoint, controller, cloud_small),
            (_FIRST, _SECOND),
            cpu_pin=False,
        )

        self.assertEqual(
            tuple(row.resource for row in rows),
            (controller, cloud_small, cloud_large, edge, endpoint),
        )
        self.assertEqual(rows[0].owner_id, "first")

    def test_unpinned_uses_pre_assignment_utilization_and_allows_oversubscription(self):
        """Host input order breaks ties even when owners sort in reverse."""
        specs = (_LARGE, VmSpec(4, 8.0, 1.0, 0.0, 0.0), _LARGE, _SMALL, _LARGE)
        resources = tuple(
            _resource(index, f"cloud-{index}", "cloud", spec)
            for index, spec in enumerate(specs, start=1)
        )
        hosts = (HostCapacity("z-first", (0, 2)), HostCapacity("a-second", (0, 1, 4, 8)))

        rows = place_resources(resources, hosts, cpu_pin=False)

        self.assertEqual(
            [row.owner_id for row in rows],
            ["z-first", "a-second", "z-first", "a-second", "a-second"],
        )
        self.assertEqual([row.cpu_pins for row in rows], [()] * 5)

    def test_pinned_uses_sparse_cpu_ids_without_backfilling_previous_host(self):
        """CPU IDs can repeat across hosts and stay disjoint within one host."""
        resources = (
            _resource(1, "cloud", "cloud", _LARGE),
            _resource(2, "edge", "edge", _SMALL),
            _resource(3, "control", "cloud", _LARGE, controller=True),
            _resource(4, "endpoint", "endpoint", _SMALL),
        )

        rows = place_resources(resources, (_FIRST, _SECOND), cpu_pin=True)

        self.assertEqual(
            [(row.resource.vm_id, row.owner_id, row.cpu_pins) for row in rows],
            [
                (3, "first", (1, 8)),
                (1, "second", (2, 8)),
                (2, "second", (16,)),
                (4, "second", (24,)),
            ],
        )

    def test_pinned_controller_must_fit_first_host(self):
        """A larger later host cannot take over for the controller."""
        controller = _resource(5, "control", "cloud", _LARGE, controller=True)
        hosts = (HostCapacity("first", (7,)), _SECOND)

        with self.assertRaisesRegex(ValueError, "controller.*5.*first"):
            place_resources((controller,), hosts, cpu_pin=True)

    def test_pinned_exhaustion_identifies_vm(self):
        """The failure identifies the resource and required CPU count."""
        resources = (
            _resource(1, "cloud", "cloud", _LARGE),
            _resource(2, "edge", "edge", _LARGE),
        )

        with self.assertRaisesRegex(ValueError, "VM 2.*2.*CPU"):
            place_resources(resources, (_FIRST,), cpu_pin=True)

    def test_invalid_host_capacity_or_identity(self):
        """Invalid host inventories fail before calculating utilization."""
        resource = _resource(1, "cloud", "cloud", _SMALL)
        cases = (
            ((), "host"),
            ((_FIRST, HostCapacity("first", (2,))), "duplicate.*first"),
            ((HostCapacity("", (1,)),), "owner"),
            ((HostCapacity("first", ()),), "CPU"),
            ((HostCapacity("first", (1, 1)),), "duplicate.*CPU"),
            ((HostCapacity("first", (-1,)),), "CPU"),
            ((HostCapacity("first", (True,)),), "CPU"),
        )

        for hosts, message in cases:
            with self.subTest(hosts=hosts), self.assertRaisesRegex(ValueError, message):
                place_resources((resource,), hosts, cpu_pin=False)

    def test_invalid_resource_identity_or_controller(self):
        """Placement rejects inconsistent resource identities and roles."""
        cloud = _resource(1, "cloud", "cloud", _SMALL)
        controller = _resource(2, "control", "cloud", _SMALL, controller=True)
        cases = (
            ((cloud, _resource(1, "edge", "edge", _SMALL)), "duplicate.*VM.*1"),
            ((_resource(0, "cloud", "cloud", _SMALL),), "VM ID"),
            ((_resource(1, "cloud", "other", _SMALL),), "tier"),
            ((_resource(1, "cloud", "cloud", VmSpec(0, 1.0, 1.0, 0.0, 0.0)),), "cores"),
            (
                (controller, _resource(3, "other", "cloud", _SMALL, controller=True)),
                "controller",
            ),
            ((_resource(3, "edge", "edge", _SMALL, controller=True),), "cloud"),
        )

        for resources, message in cases:
            with self.subTest(resources=resources), self.assertRaisesRegex(ValueError, message):
                place_resources(resources, (_FIRST,), cpu_pin=False)
