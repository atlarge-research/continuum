"""Execute Knative collision guards locally, before any cluster or guest writes."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

import yaml

from modules.software.knative.runtime_assets import SOURCE


_SIBLING_ANSIBLE = Path(sys.executable).with_name("ansible-playbook")
_ANSIBLE = str(_SIBLING_ANSIBLE) if _SIBLING_ANSIBLE.is_file() else shutil.which("ansible-playbook")
_ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(_ANSIBLE, "ansible-playbook is required")
class KnativeInstallCollisionTests(unittest.TestCase):
    """Use real Ansible loops/assertions/rescue with inert local kubectl responses."""

    @staticmethod
    def _forbid_guest_filesystem(tasks, replacement=None):
        """Make a misplaced guest-destination operation fail without touching /run."""
        for task in tasks:
            for section in ("block", "rescue", "always"):
                KnativeInstallCollisionTests._forbid_guest_filesystem(
                    task.get(section, ()), replacement)
            for module in ("stat", "file", "copy"):
                key = "ansible.builtin." + module
                arguments = task.get(key, {})
                destination = arguments.get("path", arguments.get("dest", ""))
                if destination.startswith("{{ continuum_knative_remote }}"):
                    if replacement is not None:
                        field = "path" if "path" in arguments else "dest"
                        arguments[field] = str(replacement) + destination.removeprefix(
                            "{{ continuum_knative_remote }}")
                        continue
                    task.pop(key)
                    task["ansible.builtin.command"] = {
                        "argv": ["kubectl", "forbidden-filesystem", task["name"]],
                    }

    def _run_collision(self, scenario, expected_task=None):
        self.assertNotEqual(os.geteuid(), 0, "These local execution tests require a normal user")
        with tempfile.TemporaryDirectory(prefix="continuum-knative-collision-") as temporary:
            root = Path(temporary)
            binaries, evidence = root / "bin", root / "evidence"
            binaries.mkdir()
            evidence.mkdir(mode=0o700)
            calls = root / "calls.jsonl"
            startup = scenario.startswith("startup")
            for directory in ("crds", "manifests", "certificates"):
                prepared = root / "prepared" / directory
                prepared.mkdir(parents=True)
                (prepared / "fixture.yaml").write_text("kind: List\nitems: []\n")
            kubectl = binaries / "kubectl"
            kubectl.write_text("#!" + sys.executable + r'''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path(os.environ["KNATIVE_TEST_CALLS"]).open("a") as stream:
    stream.write(json.dumps(args) + "\n")
if args == ["--request-timeout=10s", "version", "-o", "json"]:
    print(json.dumps({key: {"gitVersion": "v1.35.0"}
                      for key in ("clientVersion", "serverVersion")}))
elif args == ["--request-timeout=10s", "get", "nodes", "-o", "json"]:
    print(json.dumps({"items": [{"metadata": {"name": name}, "status": {
        "addresses": [{"type": "InternalIP", "address": address}],
        "nodeInfo": {"systemUUID": identity},
        "conditions": [{"type": "Ready", "status": "True"}],
    }} for name, address, identity in (
        ("controller", "192.0.2.1", "00000000-0000-0000-0000-000000000001"),
        ("worker", "192.0.2.2", "00000000-0000-0000-0000-000000000002"),
    )]}))
elif (args[:3] == ["--request-timeout=10s", "get", "namespace"]
      and args[4:] == ["--ignore-not-found", "-o", "name"]):
    if os.environ["KNATIVE_TEST_SCENARIO"] == "namespace" and args[3] == "knative-serving":
        print("namespace/knative-serving")
elif (args[:2] == ["--request-timeout=10s", "get"]
      and args[3:] == ["--ignore-not-found", "-o", "name"]):
    if (os.environ["KNATIVE_TEST_SCENARIO"] == "cluster"
        and args[2] == os.environ["KNATIVE_TEST_CLUSTER_TARGET"]):
        print(args[2])
elif args[:2] == ["--request-timeout=30s", "apply"]:
    print("fixture objects applied")
elif args[:2] == ["--request-timeout=30s", "wait"]:
    if ("deployment/webhook" in args
        and os.environ["KNATIVE_TEST_SCENARIO"] == "startup-failed"):
        print("fixture webhook unavailable", file=sys.stderr)
        raise SystemExit(1)
    print("fixture condition met")
else:
    print("Forbidden local test operation: " + repr(args), file=sys.stderr)
    raise SystemExit(91)
''', encoding="utf-8")
            kubectl.chmod(0o700)
            inventory = SOURCE["objects"]
            guards = [kind.lower() + ("." + group if group else "") + "/" + name
                      for group, kind, namespace, name in inventory
                      if not namespace and kind != "Namespace"]
            collision = next(guard for guard in guards if guard.startswith("clusterrole."))
            remote = Path("/run/continuum-knative-" + uuid4().hex)
            self.assertFalse(remote.exists())
            play, = yaml.safe_load(
                (_ROOT / "modules/software/knative/install.yml").read_bytes()
            )
            self._forbid_guest_filesystem(play["tasks"], root / "guest" if startup else None)
            play.update({
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "become": False,
                "vars": {
                    "ansible_become": False, "ansible_connection": "local",
                    "ansible_python_interpreter": sys.executable,
                    "continuum_knative_remote": str(remote),
                    "continuum_knative_prepared": str(root / "prepared"),
                    "continuum_knative_evidence": str(evidence),
                    "continuum_knative_namespaces": ["knative-serving", "kourier-system"],
                    "continuum_knative_cluster_guards": [collision] if startup else guards,
                    "continuum_knative_crds": ["fixture"] if startup else [
                        name for _group, kind, _namespace, name in inventory
                        if kind == "CustomResourceDefinition"],
                    "continuum_knative_expected_nodes": {
                        "controller": "192.0.2.1", "worker": "192.0.2.2",
                    },
                    "continuum_knative_expected_uuids": {
                        "controller": "00000000-0000-0000-0000-000000000001",
                        "worker": "00000000-0000-0000-0000-000000000002",
                    },
                },
            })
            play["environment"].update({
                "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "KNATIVE_TEST_CALLS": str(calls), "KNATIVE_TEST_SCENARIO": scenario,
                "KNATIVE_TEST_CLUSTER_TARGET": collision,
            })
            source = root / "play.yml"
            source.write_text(yaml.safe_dump([play]), encoding="utf-8")
            config = root / "ansible.cfg"
            config.write_text("[defaults]\n", encoding="utf-8")
            environment = {
                "PATH": os.environ["PATH"], "HOME": str(root / "home"),
                "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE": "1",
                "ANSIBLE_CONFIG": str(config), "ANSIBLE_HOME": str(root / "ansible-home"),
                "ANSIBLE_BECOME": "False", "ANSIBLE_STDOUT_CALLBACK": "default",
                "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
                "ANSIBLE_REMOTE_TMP": str(root / "ansible-remote"), "ANSIBLE_NOCOLOR": "1",
            }
            result = subprocess.run(
                [_ANSIBLE, "-i", "localhost,", str(source)], env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                timeout=60, check=False,
            )
            proof = evidence / "installation-failure.json"
            trace = [json.loads(line) for line in calls.read_text().splitlines()]
            if startup:
                waits = [index for index, args in enumerate(trace) if "deployment/webhook" in args]
                certificates = [index for index, args in enumerate(trace)
                                if "apply" in args and args[-1].endswith("/certificates")]
                platform = [index for index, args in enumerate(trace)
                            if "apply" in args and args[-1].endswith("/manifests")]
                self.assertEqual(len(waits), 1, trace)
                self.assertEqual(len(platform), 1, trace)
                self.assertLess(platform[0], waits[0], trace)
                self.assertFalse((root / "guest").exists(), result.stdout)
                if scenario == "startup-ready":
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(len(certificates), 1, trace)
                    self.assertLess(waits[0], certificates[0], trace)
                    self.assertTrue((evidence / "apply-certificates.json").is_file())
                    self.assertFalse(proof.exists())
                    return
                self.assertEqual(certificates, [], trace)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertTrue(proof.is_file(), result.stdout)
            failure = json.loads(proof.read_bytes())
            self.assertEqual(failure["task"], expected_task, result.stdout)
            self.assertTrue(failure["result"]["failed"], failure)
            if startup:
                return
            self.assertFalse(any("apply" in argv for argv in trace), trace)
            self.assertFalse(any("forbidden-filesystem" in argv for argv in trace), trace)
            self.assertFalse(remote.exists())
            self.assertEqual(list(evidence.iterdir()), [proof])
            self.assertEqual(proof.stat().st_mode & 0o777, 0o600)
            namespace_reads = [argv for argv in trace if argv[1:3] == ["get", "namespace"]]
            self.assertEqual([argv[3] for argv in namespace_reads],
                             ["knative-serving", "kourier-system"])
            cluster_reads = [argv[2] for argv in trace
                             if argv[1] == "get" and argv[2] in guards]
            self.assertEqual(cluster_reads, guards if scenario == "cluster" else [])

    def test_existing_namespace_stops_before_any_apply_or_guest_staging(self):
        """Namespace adoption is refused by the real playbook before cluster/file writes."""
        self._run_collision("namespace", "Refuse existing Knative namespaces without adoption")

    def test_existing_cluster_object_stops_before_any_apply_or_guest_staging(self):
        """Every cluster guard is checked before an existing write target is refused."""
        self._run_collision(
            "cluster", "Refuse existing cluster-scoped write targets without adoption",
        )

    def test_webhook_readiness_precedes_certificate_application(self):
        """Run the actual install tasks with all filesystem effects inside the temporary case."""
        self._run_collision("startup-ready")

    def test_failed_webhook_wait_prevents_certificate_application(self):
        """Keep the native failure and remove only temporary staging after a failed wait."""
        self._run_collision("startup-failed", "Wait for the Knative admission webhook")
