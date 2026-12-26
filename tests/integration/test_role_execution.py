"""Exercise role execution and collision handling with local Ansible fixtures."""

from pathlib import Path
from copy import deepcopy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
class QemuBaseImageExecutionTests(unittest.TestCase):
    """Execute the role in a disposable local slot with strict, inert disk tools."""

    def _fixture(self, root, failure="", *, source=None):
        slot = root / "slot"
        images = slot / ".continuum/images"
        images.mkdir(parents=True)
        backing = source or "ubuntu2004.qcow2"
        (images / backing).write_bytes(b"backing")
        for name in ("base", "first", "second"):
            (slot / f".continuum/user_data_{name}.yml").write_bytes(b"user-data")
            (slot / f".continuum/network_config_{name}.yml").write_bytes(b"network")
        binaries = root / "bin"
        binaries.mkdir()
        log = root / "calls.jsonl"
        script = """#!%s
import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
images = Path(os.environ["TEST_SLOT"]) / ".continuum/images"
if tool == "qemu-img" and args[0] in ("convert", "resize"):
    disk = images / os.environ["TEST_SOURCE"]
    if args[0] == "convert":
        assert args == ["convert", "-O", "qcow2", str(images / "ubuntu2004.img"), str(disk)]
    else:
        assert args == ["resize", str(disk), "+8G"] and disk.exists()
elif tool == "qemu-img":
    disk = Path(args[-1])
    backing = os.environ["TEST_SOURCE"] if disk.stem == "base" else str(images / "base.qcow2")
    assert args == ["create", "-f", "qcow2", "-F", "qcow2", "-b", backing,
                    str(images / (disk.stem + ".qcow2"))], args
elif tool == "cloud-localds":
    name = Path(args[2]).stem.removeprefix("user_data_")
    assert args == ["--network-config", str(images.parent / f"network_config_{name}.yml"),
                    str(images / f"user_data_{name}.img"),
                    str(images.parent / f"user_data_{name}.yml")], args
    assert Path(args[1]).is_file() and Path(args[3]).is_file()
elif tool == "setfacl":
    target = Path(args[-1])
    access = "r--" if target.name == os.environ["TEST_SOURCE"] else "rw-"
    acl = f"u::{access},u:operator:r--,u:libvirt-qemu:{access},g::---,m::{access},o::---"
    assert args == ["--set", acl, "--", str(target)], args
    assert target.parent == images and target.is_file(), args
else:
    raise AssertionError(tool)
with open(os.environ["TEST_CALLS"], "a") as filep:
    filep.write(json.dumps([tool, args]) + "\\n")
if tool == os.environ.get("TEST_FAILURE"):
    print("simulated " + tool + " failure", file=sys.stderr)
    sys.exit(7)
if tool != "setfacl" and args[0] != "resize":
    target = Path(args[-1] if tool == "qemu-img" else args[2])
    target.write_bytes(tool.encode())
    target.chmod(0o600)
""" % sys.executable
        for name in ("qemu-img", "cloud-localds", "setfacl", "curl"):
            binary = binaries / name
            binary.write_text(script, encoding="utf-8")
            binary.chmod(0o700)
        play = root / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "become": False,
            "vars": {"base_path": str(slot), "image_name": "base", "username": "operator",
                     "ansible_python_interpreter": sys.executable,
                     **({"qemu_base_source_name": source} if source else {})},
            "environment": {
                "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "TEST_SLOT": str(slot), "TEST_CALLS": str(log), "TEST_FAILURE": failure,
                "TEST_SOURCE": backing,
            },
            "roles": ["qemu_base_image"],
        }]), encoding="utf-8")
        env = dict(os.environ)
        config = root / "ansible.cfg"
        config.write_text("[defaults]\n", encoding="utf-8")
        env.update({
            "ANSIBLE_CONFIG": str(config), "ANSIBLE_BECOME": "False",
            "ANSIBLE_ROLES_PATH": str(Path(__file__).resolve().parents[2] / "roles/infrastructure"),
            "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
            "ANSIBLE_REMOTE_TMP": str(root / "ansible-remote"),
            "ANSIBLE_NOCOLOR": "1",
        })
        return images, log, play, env

    def _run(self, play, env):
        return subprocess.run(
            [shutil.which("ansible-playbook"), "-i", "localhost,", str(play)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            timeout=60, check=False,
        )

    def test_only_new_disks_receive_mode_and_acl_initialization(self):
        with tempfile.TemporaryDirectory() as tempdir:
            images, log, play, env = self._fixture(Path(tempdir))
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            disks = [images / "base.qcow2", images / "user_data_base.img"]
            for disk in disks:
                self.assertEqual(disk.stat().st_mode & 0o777, 0o600)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([call[0] for call in calls],
                             ["qemu-img", "setfacl", "cloud-localds", "setfacl"])
            self.assertEqual([Path(calls[i][1][-1]) for i in (1, 3)], disks)
            for disk, mode in zip(disks, (0o640, 0o600)):
                disk.chmod(mode)
            before = [(disk.read_bytes(), disk.stat()) for disk in disks]
            log.write_text("")
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(log.read_text(), "")
            for disk, (contents, metadata) in zip(disks, before):
                self.assertEqual(disk.read_bytes(), contents)
                after = disk.stat()
                self.assertEqual((after.st_uid, after.st_gid, after.st_mode),
                                 (metadata.st_uid, metadata.st_gid, metadata.st_mode))

    def test_each_workload_gets_its_own_network_and_user_data(self):
        """The fixture pairs each overlay with its own address and guest credentials."""
        with tempfile.TemporaryDirectory() as tempdir:
            images, log, play, env = self._fixture(Path(tempdir))
            (images / "base.qcow2").write_bytes(b"base")
            data = yaml.safe_load(play.read_text())
            data[0]["roles"] = ["qemu_vm_image"]
            data[0]["vars"].update(base_image_name="base", vm_nodes=["first", "second"])
            play.write_text(yaml.safe_dump(data))
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([args[2] for tool, args in calls if tool == "cloud-localds"],
                             [str(images / f"user_data_{n}.img") for n in ("first", "second")])

            # Retain one overlay and the other VM's seed on a partial retry.
            (images / "first.qcow2").unlink()
            (images / "user_data_second.img").unlink()
            log.write_text("")
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([Path(args[-1]).name for tool, args in calls if tool == "setfacl"],
                             ["first.qcow2", "user_data_second.img"])

    def test_os_access_follows_resize_and_skips_a_warm_peer(self):
        """Use only a local download and fake disk tools, then reject a pinned collision."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            images, log, play, env = self._fixture(root)
            disk = images / "ubuntu2004.qcow2"
            disk.unlink()
            source = root / "input"
            source.write_bytes(b"fixture")
            data = yaml.safe_load(play.read_text())
            data[0]["roles"] = ["qemu_os_image"]
            data[0]["vars"]["qemu_os_image_source_url"] = source.as_uri()
            play.write_text(yaml.safe_dump(data))
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual([(tool, args[0]) for tool, args in
                              map(json.loads, log.read_text().splitlines())], [
                ("qemu-img", "convert"), ("qemu-img", "resize"), ("setfacl", "--set")])
            marker = images / ".ubuntu2004.qcow2_resized"
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
            before = disk.stat().st_ctime_ns, marker.stat().st_ctime_ns
            source.unlink()
            log.write_text("")
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            data[0]["vars"]["qemu_os_image_source_sha256"] = "1" * 64
            play.write_text(yaml.safe_dump(data))
            result = self._run(play, env)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("pinned", result.stdout)
            self.assertEqual(log.read_text(), "")
            self.assertEqual((disk.stat().st_ctime_ns, marker.stat().st_ctime_ns), before)

    def test_jammy_base_names_its_same_directory_source(self):
        """The tool fixture checks the dated OS basename against its exact argv."""
        with tempfile.TemporaryDirectory() as tempdir:
            _, log, play, env = self._fixture(Path(tempdir), source="ubuntu2204-20261020.qcow2")
            result = self._run(play, env)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(json.loads(log.read_text().splitlines()[0])[0], "qemu-img")

    def test_role_rejects_nonlocal_image_names_before_creating_disks(self):
        """Reject path traversal, absolute paths and QEMU protocols before tool use."""
        for key, name in (("image_name", "../base"), ("qemu_base_source_name", "/os.qcow2"),
                          ("qemu_base_source_name", "file:os.qcow2")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tempdir:
                _, log, play, env = self._fixture(Path(tempdir))
                data = yaml.safe_load(play.read_text())
                data[0]["vars"][key] = name
                play.write_text(yaml.safe_dump(data))
                result = self._run(play, env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("QCOW2 backing filename", result.stdout)
                self.assertFalse(log.exists())

    def test_creation_failures_report_original_operation_and_numeric_context(self):
        for failure in ("qemu-img", "cloud-localds", "setfacl"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tempdir:
                images, _log, play, env = self._fixture(Path(tempdir), failure)
                result = self._run(play, env)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                for token in ("simulated " + failure + " failure", str(images),
                              "uid", "gid", "mode", "operator", "ACL"):
                    self.assertIn(token, result.stdout)
                if failure == "cloud-localds":
                    self.assertEqual((images / "base.qcow2").stat().st_mode & 0o777, 0o600)


class DockerInstallExecutionTests(unittest.TestCase):
    """Check retry and failure behavior with a local apt action."""

    def _run_install_policy(self, root, scenario):
        """Run the real task retry policy with an inert apt-action boundary."""
        task_path = (Path(__file__).resolve().parents[2]
                     / "roles/resource_manager/docker_setup/tasks/main.yml")
        task = next(task for task in yaml.safe_load(task_path.read_text(encoding="utf-8"))
                    if task.get("name") == "Install docker engine package")
        production_retries = task.get("retries", 0)
        production_delay = task.get("delay", 0)
        task.pop("ansible.builtin.apt")
        calls = root / "calls"
        boundary = root / "inert_apt.py"
        boundary.write_text(r'''import sys
from pathlib import Path

calls = Path(sys.argv[1])
scenario = sys.argv[2]
attempt = int(calls.read_text()) + 1 if calls.exists() else 1
calls.write_text(str(attempt))
lock = ("E: Could not get lock /var/lib/dpkg/lock-frontend. "
        "It is held by process 2513 (unattended-upgr)\n"
        "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend), "
        "is another process using it?")
if scenario == "success" or (scenario in ("lock_once", "split_once") and attempt > 1):
    print("inert installation succeeded")
    raise SystemExit(0)
owner, frontend = lock.split("\n")
waiting = "Waiting for cache lock: " + owner.removeprefix("E: ") + "...\n"
if scenario.startswith("split_"):
    stdout = {
        "split_empty": "",
        "split_other": waiting + waiting.replace("unattended-upgr", "apt-get"),
        "split_path": waiting.replace("/var/lib/dpkg/lock-frontend", "/var/lib/apt/lists/lock"),
        "split_mixed": waiting + "E: Permission denied\n",
    }.get(scenario, waiting * 3)
    sys.stdout.write(stdout)
    sys.stderr.write(frontend + "\n")
    if scenario == "split_stderr":
        sys.stderr.write("E: Permission denied\n")
    raise SystemExit(1 if scenario == "split_rc" else 100)
errors = {
    "lock_once": (100, lock),
    "persistent_lock": (100, lock),
    "unrelated": (100, "E: Unable to locate package missing-docker"),
    "wrong_rc": (1, lock),
    "mixed_error": (100, lock + "\nE: Permission denied"),
    "other_holder": (100, lock.replace("unattended-upgr", "apt-get")),
    "other_path": (100, lock.replace("/var/lib/dpkg/lock-frontend", "/var/lib/apt/lists/lock")),
}
code, message = errors[scenario]
sys.stderr.write(message + "\n")
raise SystemExit(code)
''', encoding="utf-8")
        task["ansible.builtin.command"] = {
            "argv": [sys.executable, str(boundary), str(calls), scenario],
            "strip_empty_ends": False,
        }
        # Accelerate only timing/budget; retain the actual register/until policy.
        task["retries"] = min(production_retries, 5 if scenario.startswith("split_") else 2)
        task["delay"] = 0
        play = root / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "become": False, "vars": {"ansible_python_interpreter": sys.executable},
            "tasks": [task],
        }]), encoding="utf-8")
        config = root / "ansible.cfg"
        config.write_text("[defaults]\n", encoding="utf-8")
        env = dict(os.environ)
        env.pop("ANSIBLE_LOG_PATH", None)
        env.update({
            "ANSIBLE_CONFIG": str(config), "ANSIBLE_BECOME": "False",
            "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
            "ANSIBLE_REMOTE_TMP": str(root / "ansible-remote"),
            "ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1",
        })
        result = subprocess.run(
            [shutil.which("ansible-playbook"), "-i", "localhost,", str(play)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            timeout=60, check=False,
        )
        self.assertTrue(calls.is_file(), result.stdout)
        return result, int(calls.read_text()), production_retries, production_delay

    @unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
    def test_docker_install_retries_observed_updater_lock_then_succeeds(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, calls, retries, delay = self._run_install_policy(Path(temporary), "lock_once")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(calls, 2)
            self.assertGreater(retries, 0)
            self.assertLessEqual(retries, 30)
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 10)

    @unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
    def test_docker_install_retries_when_apt_reports_lock_owner_on_stdout(self):
        """APT can report the lock holder only in the wait messages on stdout."""
        with tempfile.TemporaryDirectory() as temporary:
            result, calls, _, _ = self._run_install_policy(Path(temporary), "split_once")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(calls, 2, result.stdout)

    @unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
    def test_docker_install_success_does_not_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, calls, _retries, _delay = self._run_install_policy(Path(temporary), "success")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(calls, 1)

    @unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
    def test_docker_install_preserves_fatal_errors_and_bounds_lock_retries(self):
        """Stop on ambiguous diagnostics and bound retries of a persistent updater lock."""
        cases = (
            ("persistent_lock", 3, 100, "Could not get lock"),
            ("split_persistent", 5, 100, "Unable to acquire"),
            ("split_empty", 1, 100, "Unable to acquire"),
            ("split_rc", 1, 1, "Unable to acquire"),
            ("split_other", 1, 100, "apt-get"),
            ("split_path", 1, 100, "/var/lib/apt/lists/lock"),
            ("split_mixed", 1, 100, "Permission denied"),
            ("split_stderr", 1, 100, "Permission denied"),
            ("unrelated", 1, 100, "Unable to locate package"),
            ("wrong_rc", 1, 1, "Could not get lock"),
            ("mixed_error", 1, 100, "Permission denied"),
            ("other_holder", 1, 100, "apt-get"),
            ("other_path", 1, 100, "/var/lib/apt/lists/lock"),
        )
        for scenario, expected_calls, rc, diagnostic in cases:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                result, calls, _retries, _delay = self._run_install_policy(
                    Path(temporary), scenario)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(calls, expected_calls, result.stdout)
                self.assertIn(diagnostic, result.stdout)
                self.assertRegex(result.stdout, r'(?:"rc"\s*:\s*|rc:\s*)' + str(rc) + r'\b')


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
class KubernetesObservabilityCollisionTests(unittest.TestCase):
    """Execute collision assertions with an inert command action, before any write task."""

    def test_each_outside_monitoring_rbac_collision_prevents_both_applies(self):
        from modules.software.observability.runtime import _guards
        from modules.software.observability.runtime_assets import SOURCE_OBJECTS

        repo = Path(__file__).resolve().parents[2]
        tasks = yaml.safe_load((repo / "roles/resource_manager/k8s_observability/tasks/main.yml").read_bytes())
        block = next(task["block"] for task in tasks
                     if task["name"] == "Check prepared monitoring cluster before any apply")
        stop = next(index for index, task in enumerate(block)
                    if task["name"] == "Refuse all existing cluster and outside-monitoring objects before either apply")
        collisions = (
            ("role.rbac.authorization.k8s.io/prometheus-k8s", "default"),
            ("role.rbac.authorization.k8s.io/prometheus-k8s", "kube-system"),
            ("rolebinding.rbac.authorization.k8s.io/prometheus-k8s", "default"),
            ("rolebinding.rbac.authorization.k8s.io/prometheus-k8s", "kube-system"),
            ("rolebinding.rbac.authorization.k8s.io/resource-metrics-auth-reader", "kube-system"),
        )
        for resource, namespace in collisions:
            with self.subTest(resource=resource, namespace=namespace), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                actions = root / "actions"
                actions.mkdir()
                trace = root / "trace.jsonl"
                sentinel = root / "unrelated"
                sentinel.write_bytes(b"preserve unrelated evidence")
                (actions / "inert_command.py").write_text('''
import json
from pathlib import Path
from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        args = self._task.args['argv']
        with Path(task_vars['trace']).open('a') as stream:
            stream.write(json.dumps(args) + '\\n')
        if 'version' in args:
            result = {'serverVersion': {'major': '1', 'minor': '27'}}
        elif 'nodes' in args:
            result = {'items': [{'metadata': {'name': name}, 'status': {
                'addresses': [{'type': 'InternalIP', 'address': address}],
                'conditions': [{'type': 'Ready', 'status': 'True'}]}}
                for name, address in task_vars['rm_k8s_observability_expected_nodes'].items()]}
        else:
            selected = args[args.index('--namespace') + 1] if '--namespace' in args else None
            result = {'metadata': {'name': 'preexisting'}} if (
                task_vars['collision_resource'] in args and selected == task_vars['collision_namespace']) else None
        return {'changed': False, 'rc': 0, 'stdout': json.dumps(result) if result else '', 'stderr': ''}
''', encoding="utf-8")
                config = root / "ansible.cfg"
                config.write_text("[defaults]\naction_plugins = " + str(actions) + "\n", encoding="utf-8")
                guard_tasks = deepcopy(block[:stop + 1])
                guard_tasks.append({"name": "Forbidden apply marker",
                                    "ansible.builtin.command": {"argv": ["kubectl", "apply", "FORBIDDEN"]}})
                for task in guard_tasks:
                    if "ansible.builtin.command" in task:
                        task["inert_command"] = task.pop("ansible.builtin.command")
                play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                         "become": False, "vars": {
                             "trace": str(trace), "collision_resource": resource,
                             "collision_namespace": namespace,
                             "rm_k8s_observability_path": "/run/continuum-observability-" + "a" * 32,
                             "rm_k8s_observability_expected_nodes": {"control": "192.0.2.1", "worker": "192.0.2.2"},
                             "rm_k8s_observability_absent_objects": _guards(SOURCE_OBJECTS),
                             "rm_k8s_observability_crds": [row["name"] for row in SOURCE_OBJECTS
                                                           if row["kind"] == "CustomResourceDefinition"],
                         }, "tasks": guard_tasks}]
                path = root / "play.yml"
                path.write_text(yaml.safe_dump(play, sort_keys=False), encoding="utf-8")
                environment = dict(os.environ, ANSIBLE_CONFIG=str(config), ANSIBLE_HOME=str(root / "home"),
                                   ANSIBLE_LOCAL_TEMP=str(root / "tmp"), ANSIBLE_NOCOLOR="1")
                result = subprocess.run([shutil.which("ansible-playbook"), "-i", "localhost,", str(path)],
                                        cwd=repo, env=environment, capture_output=True, text=True,
                                        check=False, timeout=30)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Refusing existing monitoring write target", result.stdout + result.stderr)
                calls = [json.loads(line) for line in trace.read_text().splitlines()]
                self.assertFalse(any("apply" in call for call in calls))
                self.assertEqual(sentinel.read_bytes(), b"preserve unrelated evidence")


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
class KubernetesObservabilityExecutionTests(unittest.TestCase):
    """Exercise the role policy without a cluster, sockets or shared Ansible state."""

    def _run_policy(self, root, scenario="success", external=None):
        repo_root = Path(__file__).resolve().parents[2]
        source = repo_root / "roles/resource_manager/k8s_observability/tasks/main.yml"
        tasks = [task for task in yaml.safe_load(source.read_text(encoding="utf-8"))
                 if task["name"] == "Verify Kubernetes observability readiness"]
        trace = root / "calls.jsonl"
        binaries = root / "bin"
        actions = root / "actions"
        for path in (binaries, actions, root / "home", root / "tmp", root / "cp"):
            path.mkdir()
        boundary = r'''#!PYTHON
import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
trace = Path(os.environ["OBS_TRACE"])
scenario = os.environ["OBS_SCENARIO"]
events = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
with trace.open("a") as out:
    out.write(json.dumps([tool, args, os.getpid()]) + "\n")
address = "192.0.2.2," + os.environ["OBS_EXTERNAL"] if os.environ["OBS_EXTERNAL"] else "127.0.0.1"
commands = {
    "100": "kubectl port-forward --namespace=monitoring --address=" + address + " svc/grafana 3000:3000",
    "200": "kubectl port-forward --namespace=monitoring --address=" + address + " svc/prometheus-k8s 9090:9090",
}
if tool == "kubectl":
    if "wait" in args and "prometheus/k8s" in args and scenario in ("wait_failure", "diagnostic_failure"):
        print("original Prometheus readiness permission denied", file=sys.stderr)
        sys.exit(7)
    if "get" in args and scenario == "diagnostic_failure":
        print("diagnostic API unavailable", file=sys.stderr)
        sys.exit(8)
    print("condition met" if "wait" in args else "inert monitoring status")
elif tool == "pgrep":
    if scenario in ("spawn", "bind_failure"):
        sys.exit(1)
    print("100\n200" + ("\n300" if scenario == "duplicates" else ""))
elif tool == "ps":
    pid = args[args.index("-p") + 1]
    command = commands.get(pid, commands["100"] if pid == "300" else "")
    for event in events:
        if event[0] == "nohup" and str(event[2]) == pid:
            command = " ".join(event[1])
    owner = os.getuid()
    if scenario == "wrong_owner":
        owner += 1
    if scenario == "near_match":
        command += " --not-the-same-command"
    if scenario in ("vanished", "bind_failure") or not command:
        sys.exit(1)
    if "uid=" in args:
        print(str(owner) + " " + command)
    else:
        print(command)
elif tool == "nohup":
    print("bind: address already in use" if scenario == "bind_failure" else "inert forwarding log", file=sys.stderr)
elif tool == "tail":
    if scenario == "diagnostic_failure":
        print("diagnostic log unavailable", file=sys.stderr)
        sys.exit(9)
    path = Path(args[-1])
    print(path.read_text() if path.exists() else "no earlier forwarding log")
else:
    raise AssertionError(tool)
'''.replace("#!PYTHON", "#!" + sys.executable)
        for name in ("kubectl", "pgrep", "ps", "nohup", "tail"):
            path = binaries / name
            path.write_text(boundary, encoding="utf-8")
            path.chmod(0o700)
        (actions / "inert_uri.py").write_text(r'''import json
from pathlib import Path
from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        variables = task_vars or {}
        trace = Path(variables["obs_trace"])
        args = self._task.args
        scenario = variables["obs_scenario"]
        events = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
        previous = sum(event[0] == "uri" and event[1]["url"] == args["url"] for event in events)
        with trace.open("a") as out:
            out.write(json.dumps(["uri", args]) + "\n")
        grafana = ":3000/" in args["url"]
        status = 503 if ((scenario == "transient" and previous == 0)
                         or (scenario == "prometheus_http" and not grafana)
                         or (scenario == "grafana_http" and grafana)) else 200
        database = "failing" if scenario == "grafana_database" else "ok"
        return {"changed": False, "url": args["url"], "status": status,
                "json": {"database": database},
                "content": "inert health response", "msg": "inert HTTP status %s" % status,
                "failed": status != 200}
''', encoding="utf-8")

        def isolate(entries):
            for task in entries:
                for section in ("block", "rescue", "always"):
                    isolate(task.get(section, []))
                if "ansible.builtin.uri" in task:
                    self.assertEqual(task["ansible.builtin.uri"]["timeout"], 5)
                    self.assertEqual(task["retries"], 12)
                    self.assertEqual(task["delay"], 5)
                    task["inert_uri"] = task.pop("ansible.builtin.uri")
                    task["delay"] = 0

        isolate(tasks)
        # Redirect only the role's guest-local forwarding logs into the fixture.
        tasks = yaml.safe_load(yaml.safe_dump(tasks).replace(
            "/var/log/continuum-observability", str(root / "forward-logs")))
        play = root / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "become": False,
            "vars": {
                "ansible_python_interpreter": sys.executable,
                "rm_k8s_observability_prepared_source": "" if external else "/prepared",
                "rm_k8s_observability_cloud_ip": "192.0.2.2",
                "rm_k8s_observability_cloud_ip_external": external or "192.0.2.3",
                "obs_trace": str(trace), "obs_scenario": scenario,
            },
            "environment": {
                "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "OBS_TRACE": str(trace), "OBS_SCENARIO": scenario, "OBS_EXTERNAL": external or "",
            },
            "tasks": tasks,
        }]), encoding="utf-8")
        config = root / "ansible.cfg"
        config.write_text("[defaults]\n", encoding="utf-8")
        env = {
            "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
            "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_CACHE_HOME": str(root / "cache"),
            "ANSIBLE_CONFIG": str(config), "ANSIBLE_BECOME": "False",
            "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
            "ANSIBLE_REMOTE_TMP": str(root / "ansible-remote"),
            "ANSIBLE_SSH_CONTROL_PATH_DIR": str(root / "cp"),
            "ANSIBLE_ACTION_PLUGINS": str(actions),
            "ANSIBLE_LOG_PATH": str(root / "ansible.log"),
            "ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1",
        }
        ansible = Path(sys.executable).with_name("ansible-playbook")
        result = subprocess.run(
            [str(ansible) if ansible.exists() else shutil.which("ansible-playbook"),
             "-i", "localhost,", str(play)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            timeout=60, check=False,
        )
        self.assertTrue(trace.exists(), result.stdout)
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        return result, events

    def test_prometheus_wait_failure_cannot_report_success(self):
        """Missing Prometheus readiness must fail before forwarding or HTTP checks."""
        with tempfile.TemporaryDirectory() as temporary:
            result, events = self._run_policy(Path(temporary), "wait_failure")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("original Prometheus readiness permission denied", result.stdout)
            self.assertFalse(any(event[0] in ("nohup", "uri") for event in events))

    def test_readiness_checks_both_replicas_and_distinct_service_addresses(self):
        """Success requires each workload and each advertised health address."""
        for external, expected_urls in ((None, 2), ("192.0.2.2", 2), ("192.0.2.3", 4)):
            with self.subTest(external=external), tempfile.TemporaryDirectory() as temporary:
                result, events = self._run_policy(Path(temporary), external=external)
                self.assertEqual(result.returncode, 0, result.stdout)
                waits = [event[1] for event in events if event[0] == "kubectl"
                         and "wait" in event[1]]
                self.assertEqual(len(waits), 2)
                self.assertIn("deployment/grafana", waits[0])
                self.assertIn("prometheus/k8s", waits[1])
                self.assertIn("--for=jsonpath={.status.availableReplicas}=2", waits[1])
                self.assertIn("--timeout=20m", waits[1])
                probes = [event[1] for event in events if event[0] == "uri"]
                self.assertEqual(len(probes), expected_urls)
                self.assertEqual(len({probe["url"] for probe in probes}), expected_urls)
                if external is None:
                    self.assertEqual({probe["url"] for probe in probes}, {
                        "http://127.0.0.1:3000/api/health", "http://127.0.0.1:9090/-/ready"})
                for probe in probes:
                    self.assertFalse(probe["use_proxy"])
                    self.assertEqual(probe["follow_redirects"], "none")
                self.assertFalse(any(event[0] == "nohup" for event in events))

    def test_http_failures_exhaust_attempt_budget_and_preserve_diagnostics(self):
        """HTTP success cannot substitute for a healthy Grafana database."""
        for scenario in ("grafana_http", "grafana_database", "prometheus_http"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                result, events = self._run_policy(Path(temporary), scenario)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                probes = [event[1]["url"] for event in events if event[0] == "uri"]
                self.assertEqual(max(probes.count(url) for url in set(probes)), 13)
                self.assertIn("inert health response", result.stdout)
                self.assertTrue(any(event[0] == "tail" for event in events))

    def test_transient_health_failure_retries_then_succeeds(self):
        """Each service's independent policy retries a transient 503 once."""
        with tempfile.TemporaryDirectory() as temporary:
            result, events = self._run_policy(Path(temporary), "transient")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(sum(event[0] == "uri" for event in events), 4)

    def test_forward_identity_failures_cannot_be_hidden_by_healthy_http(self):
        """Reject duplicates, other users, near matches and vanished processes."""
        for scenario in ("duplicates", "wrong_owner", "near_match", "vanished"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                result, events = self._run_policy(Path(temporary), scenario)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                if scenario == "duplicates":
                    self.assertFalse(any(event[0] == "uri" for event in events))
                else:
                    self.assertEqual(sum(event[0] == "uri" for event in events), 2)
                if scenario in ("wrong_owner", "near_match"):
                    self.assertEqual(sum(event[0] == "nohup" for event in events), 2)

    def test_new_forward_logs_are_private_and_bind_failures_are_retained(self):
        """Spawn only missing forwards and retain startup stderr for diagnosis."""
        for scenario in ("spawn", "bind_failure"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                logs = root / "forward-logs"
                logs.mkdir(mode=0o755)
                for name in ("grafana", "prometheus"):
                    (logs / (name + "-port-forward.log")).write_text("previous log\n")
                result, events = self._run_policy(root, scenario)
                if scenario == "spawn":
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertCountEqual([event[1] for event in events if event[0] == "nohup"], [
                        ["kubectl", "port-forward", "--namespace=monitoring",
                         "--address=127.0.0.1", "svc/grafana", "3000:3000"],
                        ["kubectl", "port-forward", "--namespace=monitoring",
                         "--address=127.0.0.1", "svc/prometheus-k8s", "9090:9090"],
                    ])
                else:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("bind: address already in use", result.stdout)
                self.assertEqual(logs.stat().st_mode & 0o777, 0o700)
                self.assertEqual(len(list(logs.glob("*.log"))), 2)
                for log in logs.glob("*.log"):
                    self.assertEqual(log.stat().st_mode & 0o777, 0o600)
                    self.assertTrue(log.read_text().startswith("previous log\n"))
                    self.assertGreater(len(log.read_text()), len("previous log\n"))

    def test_diagnostic_failures_do_not_replace_original_error(self):
        """Unavailable API/log diagnostics cannot erase the readiness failure."""
        with tempfile.TemporaryDirectory() as temporary:
            result, _events = self._run_policy(Path(temporary), "diagnostic_failure")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("original Prometheus readiness permission denied", result.stdout)
            self.assertIn("diagnostic API unavailable", result.stdout)
            self.assertIn("diagnostic log unavailable", result.stdout)


class BenchmarkLaunchExecutionTests(unittest.TestCase):
    """Run the actual Job deployment tasks against a recording kubectl."""

    @unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
    def test_owned_job_role_applies_only_current_files_with_pod_labels(self):
        """Run the actual role against inert kubectl, leaving a stale file untouched."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            jobs = root / "jobs"
            jobs.mkdir()
            stale = jobs / "job-99.yaml"
            stale.write_text("unrelated retained manifest", encoding="utf-8")
            binary = root / "kubectl"
            calls = root / "calls.jsonl"
            binary.write_text("#!%s\n" % sys.executable + '''import json
import os
import sys
with open(os.environ["TEST_CALLS"], "a", encoding="utf-8") as output:
    output.write(json.dumps(sys.argv[1:]) + "\\n")
print("job.batch/test created")
''', encoding="utf-8")
            binary.chmod(0o700)
            labels = {"continuum.io/benchmark-owner": "owner",
                      "continuum.io/benchmark-execution": "execution"}
            play = root / "play.yml"
            play.write_text(yaml.safe_dump([{
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "become": False,
                "vars": {"ansible_python_interpreter": sys.executable,
                         "app_name": "image-classification", "image": "worker:subscriber",
                         "replicas": 2, "app_k8s_job_deploy_layout": "one_file_per_job",
                         "app_k8s_job_deploy_apply": True,
                         "app_k8s_job_deploy_labels": labels,
                         "app_k8s_job_deploy_jobs_dir": str(jobs),
                         "app_k8s_job_deploy_job_template_path": str(root / "template.yaml")},
                "environment": {"PATH": str(root) + os.pathsep + os.environ["PATH"],
                                "TEST_CALLS": str(calls)},
                "roles": ["k8s_job_deploy"],
            }]), encoding="utf-8")
            config = root / "ansible.cfg"
            config.write_text("[defaults]\n", encoding="utf-8")
            env = dict(os.environ)
            env.pop("ANSIBLE_LOG_PATH", None)
            env.update({"ANSIBLE_CONFIG": str(config), "ANSIBLE_BECOME": "False",
                        "ANSIBLE_ROLES_PATH": str(Path(__file__).resolve().parents[2]
                                                  / "roles/application"),
                        "ANSIBLE_LOCAL_TEMP": str(root / "ansible-local"),
                        "ANSIBLE_REMOTE_TMP": str(root / "ansible-remote")})
            result = subprocess.run(
                [shutil.which("ansible-playbook"), "-i", "localhost,", str(play)], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                timeout=60, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [
                ["--namespace=default", "apply", "-f", str(jobs / "job-1.yaml")],
                ["--namespace=default", "apply", "-f", str(jobs / "job-2.yaml")],
            ])
            for index in (1, 2):
                job = yaml.safe_load((jobs / ("job-%d.yaml" % index)).read_text())
                self.assertEqual(job["metadata"]["labels"], labels)
                self.assertEqual(job["spec"]["template"]["metadata"]["labels"], labels)
            self.assertEqual(stale.read_text(), "unrelated retained manifest")
