"""Offline tests for read-only QEMU host admission."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from infrastructure.machine import Machine
from modules.infrastructure.qemu.host_inventory import admit_hosts
from modules.infrastructure.qemu.placement import HostCapacity


def _reply(machine_id, siblings):
    return [([json.dumps({"machine_id": machine_id, "siblings": siblings})], [])]


class QemuHostInventoryTests(unittest.TestCase):
    """Check the effective allocation and verified-owner boundary."""

    def test_probe_intersects_affinity_with_online_cpus(self):
        """Run the transmitted probe against a synthetic Linux topology."""
        files = {
            "/etc/machine-id": "a" * 32,
            "/sys/devices/system/cpu/online": "2-3,17",
            "/sys/devices/system/cpu/cpu3/topology/thread_siblings_list": "3,12",
            "/sys/devices/system/cpu/cpu17/topology/thread_siblings_list": "17",
        }

        def run_probe(_config, command, *, timeout_seconds):
            self.assertGreater(timeout_seconds, 0)
            stdout = StringIO()
            with patch("os.sched_getaffinity", return_value={3, 12, 17}):
                with patch.object(Path, "read_text", autospec=True,
                                  side_effect=lambda path, **_: files[str(path)]):
                    with redirect_stdout(stdout):
                        exec(compile(command[2], "<qemu probe>", "exec"), {})
            return [([stdout.getvalue()], [])]

        host = Machine("local", True)
        with patch.object(host, "process_on_owner", side_effect=run_probe):
            self.assertEqual(admit_hosts({}, [host]), (HostCapacity("local", (3, 17)),))

    def test_sparse_affinity_representatives_follow_owner_order(self):
        """Use the lowest eligible thread even if its sibling is ineligible."""
        hosts = [Machine("local", True), Machine("user@worker", False)]
        replies = [
            _reply("a" * 32, {"19": [7, 19], "12": [12, 27], "27": [12, 27]}),
            _reply("b" * 32, {"6": [6, 14]}),
        ]
        with patch.object(Machine, "process_on_owner", side_effect=replies) as probe:
            capacities = admit_hosts({}, hosts)

        self.assertEqual(capacities, (HostCapacity("local", (12, 19)),
                                      HostCapacity("user@worker", (6,))))
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(probe.call_args.args[1][:2], ["/usr/bin/python3", "-c"])
        self.assertGreater(probe.call_args.kwargs["timeout_seconds"], 0)

    def test_rejects_duplicate_physical_host_across_local_and_ssh_alias(self):
        """Identical physical identities cannot double the reported capacity."""
        hosts = [Machine("local", True), Machine("other@alias", False)]
        with patch.object(Machine, "process_on_owner",
                          return_value=_reply("a" * 32, {"1": [1]})):
            with self.assertRaisesRegex(ValueError, "same physical host.*local.*other@alias"):
                admit_hosts({}, hosts)

    def test_rejects_duplicate_ansible_host_alias(self):
        """Distinct SSH names can collapse to the same Ansible inventory key."""
        hosts = [Machine("user@worker-a", False), Machine("user@workera", False)]
        with patch.object(Machine, "process_on_owner") as probe:
            with self.assertRaisesRegex(ValueError, "inventory.*alias"):
                admit_hosts({}, hosts)
        probe.assert_not_called()

    def test_rejects_inconsistent_sibling_sets(self):
        """Overlapping sibling sets cannot be counted as separate cores."""
        host = Machine("local", True)
        reply = _reply("a" * 32, {"7": [7, 19], "19": [19, 27]})
        with patch.object(Machine, "process_on_owner", return_value=reply):
            with self.assertRaisesRegex(ValueError, "local.*topology"):
                admit_hosts({}, [host])

    def test_probe_errors_fail_closed(self):
        """Output with a transport failure cannot admit the owner."""
        host = Machine("local", True)
        with patch.object(Machine, "process_on_owner", return_value=[([], ["failed"])]):
            with self.assertRaisesRegex(ValueError, "local.*failed"):
                admit_hosts({}, [host])
