"""Exercise release-specific endpoint pins and permanent missing-package rejection."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from modules.software.endpoint_runtime import runtime

_ROOT = Path(__file__).resolve().parents[2]
_SIBLING = Path(sys.executable).with_name("ansible-playbook")
_ANSIBLE = str(_SIBLING) if _SIBLING.is_file() else shutil.which("ansible-playbook")


class EndpointMosquittoTests(unittest.TestCase):
    """Pin the guest release, independently of the physical host distribution."""

    @unittest.skipUnless(_ANSIBLE, "ansible-playbook is required")
    def test_real_ansible_selects_release_pin_and_stops_before_unavailable_install(self):
        """Use the actual defaults/tasks with inert local package/service operations."""
        scenarios = (("20.04", True, None, "1.6.9-1"),
                     ("22.04", True, None, "2.0.11-1ubuntu1.2"),
                     ("22.04", False, None, "2.0.11-1ubuntu1.2"),
                     ("22.04", True, "explicit-test-pin", "explicit-test-pin"))
        for release, available, override, expected in scenarios:
            with self.subTest(release=release, available=available, override=override), \
                 tempfile.TemporaryDirectory(prefix="continuum-mosquitto-test-") as temporary:
                root = Path(temporary)
                calls, installed = root / "calls.json", root / "installed"
                listener, service = root / "continuum.conf", root / "service-state"
                fake_cache = root / "apt-cache"
                fake_cache.write_text("#!" + sys.executable + "\n"
                    "import json,sys\nfrom pathlib import Path\n"
                    f"Path({str(calls)!r}).write_text(json.dumps(sys.argv[1:]))\n"
                    + ("print('Package: mosquitto')\n" if available else
                       "print('E: No packages found',file=sys.stderr)\nraise SystemExit(100)\n"))
                fake_cache.chmod(0o700)
                tasks = yaml.safe_load((_ROOT / "roles/resource_manager/mosquitto/tasks/main.yml")
                                       .read_bytes())
                selected = []
                for task in tasks:
                    if "ansible.builtin.systemd" in task:
                        operation = task.pop("ansible.builtin.systemd")
                        task["ansible.builtin.copy"] = {
                            "dest": str(service), "content": operation["state"], "mode": "0600"}
                    elif "ansible.builtin.apt" in task:
                        operation = task.pop("ansible.builtin.apt")
                        task["ansible.builtin.copy"] = {
                            "dest": str(installed if "name" in operation else root / "cache"),
                            "content": "inert package operation", "mode": "0600"}
                    elif "ansible.builtin.copy" in task:
                        operation = task["ansible.builtin.copy"]
                        self.assertEqual(operation["dest"], "/etc/mosquitto/conf.d/continuum.conf")
                        operation.update(dest=str(listener), owner=str(os.geteuid()),
                                         group=str(os.getegid()))
                    if "ansible.builtin.command" in task:
                        task["ansible.builtin.command"]["argv"][0] = str(fake_cache)
                    selected.append(task)
                playbook = root / "playbook.yaml"
                playbook.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False,
                    "become": False,
                    "vars": {"ansible_python_interpreter": sys.executable,
                             "ansible_facts": {"distribution_version": release}},
                    "vars_files": [str(_ROOT
                        / "roles/resource_manager/mosquitto/defaults/main.yml")],
                    "tasks": selected}]))
                argv = [_ANSIBLE, "-i", "localhost,", "-c", "local", str(playbook)]
                if override:
                    argv.extend(("--extra-vars", json.dumps({"rm_mosquitto_version": override})))
                env = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
                       "ANSIBLE_NOCOLOR": "1", "ANSIBLE_FORCE_COLOR": "0",
                       "ANSIBLE_STDOUT_CALLBACK": "default"}
                result = subprocess.run(argv, env=env, capture_output=True, timeout=60, check=False)
                self.assertEqual(result.returncode == 0, available,
                                 (result.stdout + result.stderr).decode(errors="replace"))
                self.assertEqual(json.loads(calls.read_text()), ["show", "mosquitto=" + expected])
                self.assertEqual(installed.exists(), available)
                self.assertEqual(listener.exists(), available)
                self.assertEqual(service.exists(), available)
                if available:
                    self.assertEqual([line for line in listener.read_text().splitlines()
                                      if line and not line.startswith("#")],
                                     ["listener 1883 0.0.0.0", "allow_anonymous true"])
                    self.assertEqual(service.read_text(), "restarted")
                    repeated = subprocess.run(argv, env=env, capture_output=True,
                                              timeout=60, check=False)
                    self.assertEqual(repeated.returncode, 0,
                                     (repeated.stdout + repeated.stderr).decode(errors="replace"))
                    self.assertEqual(service.read_text(), "started")

    def test_retained_pin_comes_from_authenticated_prior_guest_release(self):
        """A Jammy guest never passes by presenting the otherwise valid Focal broker pin."""
        guest = SimpleNamespace(vm_id=1, name="endpoint1_matthijs")
        context = SimpleNamespace(targets=((SimpleNamespace(tier="endpoint"), guest),))
        for release, observed, accepted in (("20.04", "1.6.9-1", True),
            ("22.04", "2.0.11-1ubuntu1.2", True), ("22.04", "1.6.9-1", False)):
            prior = SimpleNamespace(prior=SimpleNamespace(experiment=SimpleNamespace(
                provider=SimpleNamespace(config={"guest_release": release}))))

            def query(_context, _guest, arguments, version=observed, **_kwargs):
                if arguments[0] == "systemctl":
                    return ["active" if arguments[1] == "is-active" else "enabled"]
                if arguments[0] == "dpkg-query":
                    return [version]
                return [json.dumps({"ID": "owned-daemon", "OSType": "linux",
                    "Architecture": "amd64", "Name": guest.name.replace("_", "")})]

            with self.subTest(release=release, observed=observed), \
                 patch.object(runtime, "retained_query", side_effect=query):
                if accepted:
                    runtime.verify_retained(context, prior)
                else:
                    with self.assertRaisesRegex(ValueError, "Mosquitto package differs"):
                        runtime.verify_retained(context, prior)
