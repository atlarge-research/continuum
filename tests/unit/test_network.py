"""Unit tests for network emulation helpers."""

import unittest

from infrastructure import network


class NetworkHelpersTests(unittest.TestCase):
    """Check the arguments consumed by the directed link runtime."""

    def test_default_4g_profiles(self):
        """With no overrides, preserve the five default tier profiles."""
        cloud, edge, cloud_edge, cloud_endpoint, edge_endpoint = network.tc_values("4g", {})

        self.assertEqual(cloud, [0, 0, 1000])
        self.assertEqual(edge, [7.5, 2.5, 1000])
        self.assertEqual(cloud_edge, [7.5, 2.5, 1000])
        self.assertEqual(cloud_endpoint, [45, 5, 7.21])
        self.assertEqual(edge_endpoint, [7.5, 2.5, 7.21])

    def test_filters_share_the_observed_interface_and_only_their_class(self):
        """Use the observed interface for every command and each exact peer filter."""
        targets = ["10.0.0.2/32", "10.0.0.3/32"]
        commands = network.generate_tc_commands([45, 5, 7.21], targets, 1, interface="enp6s0")
        self.assertEqual(commands[0][:7], ["sudo", "tc", "qdisc", "add", "dev", "enp6s0", "root"])
        self.assertTrue(all(command[5] == "enp6s0" for command in commands))
        filters = [command for command in commands if command[2] == "filter"]
        self.assertEqual([command[-1] for command in filters], targets)
        self.assertTrue(all(command[command.index("flowid") + 1] == "1:1" for command in filters))


if __name__ == "__main__":
    unittest.main()
