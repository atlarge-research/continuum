"""Unit tests for orchestration schema helper mappings."""

import unittest
from types import SimpleNamespace

from infrastructure import orchestration_schema


class OrchestrationSchemaTests(unittest.TestCase):
    def test_guest_login_name_shortens_long_names_deterministically(self):
        node_name = "base_cloud_kubernetes_np1_mm0_0_continuum-smoke"

        derived = orchestration_schema.guest_login_name(node_name)

        self.assertLessEqual(len(derived), 32)
        self.assertEqual(derived, orchestration_schema.guest_login_name(node_name))
        self.assertNotEqual(
            derived,
            orchestration_schema.guest_login_name(node_name + "_other"),
        )

    def test_base_images_by_host_returns_raw_names_for_selected_normalized_identities(self):
        machine = SimpleNamespace(
            is_local=True,
            name_sanitized="local",
            base_names=[
                "base0_matthijs",
                "base_cloud_kubernetes_0_matthijs",
                "base_cloud_kubernetes_1_matthijs",
            ],
        )

        result = orchestration_schema.base_images_by_host(
            [machine],
            ["base", "base_cloud_kubernetes"],
        )

        self.assertEqual(
            result,
            {
                "localhost": [
                    "base0_matthijs",
                    "base_cloud_kubernetes_0_matthijs",
                    "base_cloud_kubernetes_1_matthijs",
                ]
            },
        )

    def test_base_tier_is_the_leading_token_pair(self):
        """Neither the orchestrator nor the account suffix may choose a different tier."""
        for name, tier in (
            ("base_cloud", "cloud"),
            ("base_edge_kubeedge_np1_mm0", "edge"),
            ("base_endpoint_np1_mm0_0_op_base_cloud", "endpoint"),
            ("base0_op_base_edge", None),
            ("base_cloudy_operator", None),
        ):
            with self.subTest(name=name):
                self.assertEqual(orchestration_schema.tier_from_base_name(name), tier)

    def test_generic_base_only_backs_occupied_tiers(self):
        """A generic base can serve multiple tiers but cannot create extra assignments."""
        machine = SimpleNamespace(
            is_local=True, base_names=["base0_op_edge_endpoint_base_cloud"],
            cloud_controller=1, clouds=0, edges=1, endpoints=0,
        )
        for tier in ("cloud", "edge", "endpoint"):
            with self.subTest(tier=tier):
                expected = "" if tier == "endpoint" else machine.base_names[0]
                self.assertEqual(
                    orchestration_schema.tier_base_image_by_host([machine], tier),
                    {"localhost": expected},
                )
        machine.base_names = ["base_cloud_kubeedge_np1_mm0_0_op"]
        self.assertEqual(
            orchestration_schema.tier_base_image_by_host([machine], "edge"), {"localhost": ""},
        )

    def test_unknown_tier_refuses_both_node_and_base_mappings(self):
        """An unknown tier must not yield an empty map for the overlay playbook."""
        host = SimpleNamespace(is_local=True)
        for mapping in (orchestration_schema.tier_vm_nodes_by_host,
                        orchestration_schema.tier_base_image_by_host):
            with self.subTest(mapping=mapping.__name__), self.assertRaisesRegex(
                ValueError, "Unknown VM tier"
            ):
                mapping([host], "mist")

    def test_tier_base_image_by_host_falls_back_to_single_legacy_base_name(self):
        machine = SimpleNamespace(
            is_local=True,
            name_sanitized="local",
            base_names=["base0_matthijs"],
            cloud_controller=0,
            clouds=1,
            edges=0,
            endpoints=0,
        )

        result = orchestration_schema.tier_base_image_by_host([machine], "cloud")

        self.assertEqual(result, {"localhost": "base0_matthijs"})


if __name__ == "__main__":
    unittest.main()
