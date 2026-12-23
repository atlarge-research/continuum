"""Unit tests for network emulation helpers."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from infrastructure import network


class NetworkHelpersTests(unittest.TestCase):
    """Check the arguments consumed by the directed link runtime and the archive writer."""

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

    def test_network_record_write_raises_clear_error(self):
        with tempfile.TemporaryDirectory() as tempdir:
            results_path = (
                Path(tempdir)
                / ".continuum"
                / "logs"
                / "network_validation"
                / "netperf_results_2026-05-21_15:30:42.ndjson"
            )
            artifact_file = mock.Mock()
            artifact_file.write.side_effect = OSError("disk full")

            with self.assertRaises(RuntimeError) as raised:
                network._write_network_record(  # pylint: disable=protected-access
                    artifact_file, str(results_path), {"value": 1}
                )

            self.assertIn(str(results_path), str(raised.exception))
            self.assertIn("disk full", str(raised.exception))
            self.assertIsInstance(raised.exception.__cause__, OSError)


if __name__ == "__main__":
    unittest.main()
