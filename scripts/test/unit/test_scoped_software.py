"""Offline tests for exact guest software scope and Kubernetes readiness."""

from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

from infrastructure.ansible import AnsibleRunner, scoped_ssh_options
from infrastructure.machine import Machine
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.software.phase_execution import execute_software
from resource_manager.kubernetes.kubernetes import check_scoped_nodes
from resource_manager.owned_plan import build_plan
from scripts.test.unit import test_owned_plan


class ScopedSoftwareTests(unittest.TestCase):
    def setUp(self):
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        self.experiment = fixture.experiment
        self.plan = build_plan(self.experiment)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = self.root / "key"
        self.known_hosts = self.root / "known hosts"
        self.guests = tuple(
            GuestBinding(
                vm.vm_id, "local", "runner", f"{vm.tier}{vm.vm_id}_runner",
                str(UUID(int=vm.vm_id)), f"192.168.100.{vm.vm_id + 1}",
                self.root / "overlay", self.root / "seed",
            )
            for vm in self.experiment.infrastructure.resources
        )
        self.runner = Mock(spec=AnsibleRunner)
        self.inventories = []

        def capture(playbook, inventory, aliases, known_hosts):
            self.assertEqual(inventory.stat().st_mode & 0o777, 0o600)
            self.inventories.append((playbook, json.loads(inventory.read_bytes()), aliases))
            ssh_options = scoped_ssh_options(known_hosts)
            self.assertIn("StrictHostKeyChecking=yes", ssh_options)
            self.assertIn(f'UserKnownHostsFile="{self.known_hosts}"', ssh_options)
            self.assertIn("GlobalKnownHostsFile=/dev/null", ssh_options)
            self.assertIn("UpdateHostKeys=no", ssh_options)

        self.runner.run_scoped_playbook.side_effect = capture
        self.runner.run_command.return_value = (
            [json.dumps({"items": [
                node(guest.name.replace("_", ""), guest.ip) for guest in self.guests[:2]
            ]})],
            [],
        )

    def execute(self, plan=None, guests=None):
        execute_software(
            self.experiment, self.plan if plan is None else plan,
            self.guests if guests is None else guests,
            self.runner, ssh_key=self.key, known_hosts=self.known_hosts,
            invocation_dir=self.root,
        )

    def test_exact_scoped_inventories_and_controller_readiness(self):
        self.execute()
        kube, endpoints = self.inventories
        self.assertEqual(kube[2], ("vm_1", "vm_2"))
        self.assertEqual(endpoints[2], ("vm_3", "vm_4"))
        self.assertEqual(list(kube[1]["all"]["children"]["cloudcontroller"]["hosts"]), ["vm_1"])
        self.assertEqual(list(kube[1]["all"]["children"]["clouds"]["hosts"]), ["vm_2"])
        self.assertEqual(list(endpoints[1]["all"]["children"]["endpoints"]["hosts"]),
                         ["vm_3", "vm_4"])
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIn("kubectl", self.runner.run_command.call_args.args[0])
        self.assertIn("-F", self.runner.run_command.call_args.args[0])

    def test_bad_later_action_is_rejected_before_first_ansible_call(self):
        software = self.plan.phases[1]
        endpoint = software.actions[1]
        for changes in ({"vm_ids": (1,)}, {"extra_vars": {"ansible_host": "other"}}):
            with self.subTest(changes=changes):
                tampered = replace(endpoint, action=replace(endpoint.action, **changes))
                phase = replace(software, actions=(software.actions[0], tampered))
                plan = replace(self.plan, phases=(self.plan.phases[0], phase, self.plan.phases[2]))
                with self.assertRaises(ValueError):
                    self.execute(plan=plan)
                self.runner.run_scoped_playbook.assert_not_called()

    def test_duplicate_admitted_guest_identity_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.execute(guests=(self.guests[0], *self.guests))
        self.runner.run_scoped_playbook.assert_not_called()

    def test_missing_selected_module_is_rejected_before_execution(self):
        software = replace(self.plan.phases[1], actions=self.plan.phases[1].actions[:1])
        plan = replace(self.plan, phases=(self.plan.phases[0], software, self.plan.phases[2]))
        with self.assertRaisesRegex(ValueError, "every selected module"):
            self.execute(plan=plan)
        self.runner.run_scoped_playbook.assert_not_called()

    def test_failed_play_removes_only_its_local_join_artifacts(self):
        unrelated = self.root / "preserve"
        unrelated.write_text("other invocation", encoding="utf-8")

        def failed(_playbook, inventory, _aliases, _known_hosts):
            (inventory.parent / "join-command.txt").write_text("private", encoding="utf-8")
            raise RuntimeError("Ansible failed")

        self.runner.run_scoped_playbook.side_effect = failed
        with self.assertRaisesRegex(RuntimeError, "Ansible failed"):
            self.execute()
        self.assertEqual(list(self.root.iterdir()), [unrelated])
        self.runner.run_scoped_playbook.assert_called_once()

    def test_readiness_retries_only_bounded_ssh_commands_and_fails(self):
        self.runner.run_command.return_value = ([], ["Command timed out after 30.000s"])
        with patch("resource_manager.kubernetes.kubernetes.time.sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "did not become Ready"):
                self.execute()
        self.assertEqual(self.runner.run_command.call_count, 5)
        self.assertEqual(sleep.call_count, 4)
        for call in self.runner.run_command.call_args_list:
            self.assertEqual(call.kwargs, {"check": False, "timeout_seconds": 30})
        self.runner.run_scoped_playbook.assert_called_once()


class ScopedAnsibleCommandTests(unittest.TestCase):
    def test_optional_deadline_terminates_a_real_local_command(self):
        runner = object.__new__(AnsibleRunner)
        runner.config = {}
        runner.default_env = {}
        runner._executor = Machine("local", True)
        command = [sys.executable, "-c", "import time; time.sleep(3)"]
        _, errors = runner.run_command(command, check=False, timeout_seconds=0.05)
        self.assertTrue(any("Command timed out" in line for line in errors))

    def test_scoped_argv_limits_hosts_and_filters_inherited_ansible_environment(self):
        runner = object.__new__(AnsibleRunner)
        runner.ansible_playbook_bin = "ansible-playbook"
        runner.repo_root = str(Path(__file__).resolve().parents[3])
        runner.config = {}
        runner.default_env = {"ANSIBLE_CONFIG": str(Path(runner.repo_root) / "ansible.cfg")}
        runner._executor = Mock()
        runner._executor.process.return_value = [(["PLAY RECAP", "vm_1 : ok=1 failed=0"], [])]
        inventory = Path("/tmp/private/inventory.json")
        with patch.dict("os.environ", {"ANSIBLE_SSH_ARGS": "unsafe", "ANSIBLE_INVENTORY": "bad"}):
            runner.run_scoped_playbook(
                "playbooks/resource_manager/endpoint_install.yml", inventory, ("vm_1",),
                Path("/tmp/private/known_hosts"),
            )
        _, argv = runner._executor.process.call_args.args
        env = runner._executor.process.call_args.kwargs["env"]
        self.assertEqual(argv[1:5], ["-i", str(inventory), "--limit", "vm_1"])
        self.assertEqual(env["ANSIBLE_HOST_KEY_CHECKING"], "True")
        self.assertNotIn("ANSIBLE_INVENTORY", env)
        self.assertNotIn("unsafe", env["ANSIBLE_SSH_ARGS"])


def node(name, ip, ready="True"):
    return {
        "metadata": {"name": name},
        "status": {
            "addresses": [{"type": "InternalIP", "address": ip}],
            "conditions": [{"type": "Ready", "status": ready}],
        },
    }


class ScopedReadinessTests(unittest.TestCase):
    def test_requires_exact_unique_ready_nodes_and_internal_ips(self):
        expected = {"cloud1": "192.168.100.2", "cloud2": "192.168.100.3"}
        first = node("cloud1", expected["cloud1"])
        second = node("cloud2", expected["cloud2"])
        check_scoped_nodes({"items": [second, first]}, expected)
        for rows in (
            [first], [first, first], [first, second, node("extra", "192.168.100.4")],
            [first, node("cloud2", "192.168.100.4")],
            [first, node("cloud2", expected["cloud2"], "False")],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_scoped_nodes({"items": rows}, expected)


class ScopedJoinRoleTests(unittest.TestCase):
    def test_join_secrets_use_private_paths_and_only_an_explicit_local_delegate(self):
        root = Path(__file__).resolve().parents[3] / "roles/resource_manager"
        controller, worker = [
            next(task for task in yaml.safe_load((root / role / "tasks/main.yml").read_bytes())
                 if task.get("no_log") is True)
            for role in ("k8s_control_plane", "k8s_worker_join")
        ]
        local = controller["block"][1]
        self.assertEqual(local["delegate_to"], "localhost")
        self.assertIs(local["become"], False)
        self.assertEqual(local["ansible.builtin.copy"]["mode"], "0600")
        self.assertEqual(worker["block"][0]["ansible.builtin.copy"]["mode"], "0600")
        cleanup = worker["always"][0]["ansible.builtin.file"]
        self.assertEqual(cleanup, {"path": "{{ continuum_scoped_join_file }}", "state": "absent"})
