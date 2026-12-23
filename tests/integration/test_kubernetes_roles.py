"""Run endpoint, Kubernetes node and KubeEdge tasks on local fixtures."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from tests.unit.node_artifact_fixtures import ROLE, node_archive, node_checker


ROOT = Path(__file__).resolve().parents[2]
_SIBLING = Path(sys.executable).with_name("ansible-playbook")
_ANSIBLE = str(_SIBLING) if _SIBLING.is_file() else shutil.which("ansible-playbook")
CHECKER = node_checker()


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
                tasks = yaml.safe_load((ROOT / "roles/resource_manager/mosquitto/tasks/main.yml")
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
                    "vars_files": [str(ROOT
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


class NodeRoleTests(unittest.TestCase):
    """Exercise guest validation with the real node role on local files."""

    def test_legacy_override_requires_source_before_service_changes(self):
        """Keep all service and system file operations inert."""
        role = ROOT / "roles/resource_manager/k8s_binary_override"
        defaults = yaml.safe_load((role / "defaults/main.yml").read_bytes())
        self.assertNotIn("rm_k8s_binary_override_tarball_path", defaults)
        tasks = yaml.safe_load((role / "tasks/main.yml").read_bytes())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            guarded = []
            for task in tasks:
                copy = task.get("ansible.builtin.copy", {})
                if copy.get("src") == "{{ rm_k8s_binary_override_tarball_path }}":
                    copy["dest"] = str(root / "test.tar")
                    guarded.append({"ansible.builtin.copy": copy})
                else:
                    guarded.append({"ansible.builtin.fail": {"msg": "unexpected guest action"}})
            play = root / "test.yml"
            play.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False,
                "become": False, "connection": "local", "vars": defaults, "tasks": guarded}]))
            environment = {**os.environ, "ANSIBLE_STDOUT_CALLBACK": "default",
                           "ANSIBLE_BECOME": "False", "ANSIBLE_LOCAL_TEMP": str(root / "local")}
            result = subprocess.run([_ANSIBLE, "-i", "localhost,", str(play)], env=environment,
                                    capture_output=True, text=True, timeout=60, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rm_k8s_binary_override_tarball_path", result.stdout + result.stderr)
        self.assertNotIn("unexpected guest action", result.stdout + result.stderr)

    def test_real_local_ansible_elf_failure_precedes_stop_and_cleans_private_stage(self):
        """Reject invalid ELF sections, run cleanup and leave kubelet untouched."""
        manifest, option = node_archive(self)
        executable = Path(os.sys.executable).with_name("ansible-playbook")
        self.assertTrue(executable.is_file(), "Qualified environment must provide Ansible")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role_root = root / "roles/kubecontrol_node"
            shutil.copytree(ROLE, role_root)
            task_path = role_root / "tasks/main.yml"
            tasks = yaml.safe_load(task_path.read_text())
            marker = root / "STOP-WAS-REACHED"
            for task in tasks[2]["block"]:
                if "ansible.builtin.systemd" in task:
                    # Fail closed at either sentinel, even if a checker regression reaches it.
                    del task["ansible.builtin.systemd"]
                    task["ansible.builtin.command"] = {"argv": [str(os.sys.executable), "-c",
                        "from pathlib import Path; Path(" + repr(str(marker))
                        + ").touch(); raise SystemExit(1)"]}
            task_path.write_text(yaml.safe_dump(tasks, sort_keys=False))
            play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "become": False, "vars": {
                         "ansible_python_interpreter": os.sys.executable,
                         "ansible_remote_tmp": str(root / "remote"),
                         "rm_k8s_binary_override_tarball_path": option["archive"],
                         "rm_kubecontrol_node_archive_sha256": option["sha256"],
                         "rm_kubecontrol_node_manifest_sha256": option["manifest_sha256"],
                         "rm_kubecontrol_node_source_sha256": "a" * 64,
                         "rm_kubecontrol_node_expected_version": "v1.27.0",
                         "rm_kubecontrol_node_members_json": json.dumps({role:
                             manifest["node_members"]["kubernetes/node/bin/" + role]["sha256"]
                             for role in CHECKER.ROLES}),
                         "rm_kubecontrol_node_native_json": json.dumps(
                             manifest["native_requirements"]),
                     }, "roles": ["kubecontrol_node"]}]
            play_path = root / "play.yml"
            play_path.write_text(yaml.safe_dump(play))
            environment = {**os.environ, "ANSIBLE_ROLES_PATH": str(root / "roles"),
                           "ANSIBLE_LOCAL_TEMP": str(root / "local"),
                           "ANSIBLE_STDOUT_CALLBACK": "default",
                           "ANSIBLE_NOCOLOR": "1"}
            result = subprocess.run([str(executable), "-i", "localhost,", str(play_path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Invalid ELF section bounds", result.stdout + result.stderr)
            self.assertNotIn("TASK [kubecontrol_node : Stop kubelet", result.stdout)
            self.assertFalse(marker.exists())
            self.assertIn("Remove only this invocation", result.stdout)


class KubeEdgeRoleTests(unittest.TestCase):
    """Run the join, failure and token cleanup paths with inert local commands."""

    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with

    def test_real_ansible_join_preserves_status_and_does_not_reset_success(self):
        """Use Ansible's own templating with inert tools, never real reset or removal."""
        ansible = Path(sys.executable).with_name('ansible-playbook')
        if not ansible.is_file():
            self.skipTest('ansible-playbook beside test Python is required')
        tasks = yaml.safe_load((ROOT/'roles/resource_manager/kubeedge_edge_join/tasks/main.yml')
                               .read_bytes())
        join = next(row for row in tasks if row['name'] == 'Join edge node to CloudCore')
        join = {**join, 'args': {**join['args'], 'creates': str(self.root/'absent-config')},
                'environment': {'PATH': str(self.root/'join-tools'),
                                'CAPTURE': '{{ capture_file }}', 'JOIN_EXIT': '{{ join_exit }}'}}
        tools = self.root/'join-tools'
        tools.mkdir()
        (tools/'cat').symlink_to('/usr/bin/cat')
        for name in ('keadm', 'systemctl', 'rm', 'sleep'):
            fake = tools/name
            fake.write_text('#!'+sys.executable+'\nimport json,os,sys\n'
                'from pathlib import Path\n'
                'with open(os.environ["CAPTURE"],"a") as stream:\n'
                '    stream.write(json.dumps([Path(sys.argv[0]).name,*sys.argv[1:]])+"\\n")\n'
                'sys.exit(int(os.environ["JOIN_EXIT"]) if '
                'Path(sys.argv[0]).name=="keadm" and sys.argv[1]=="join" else 0)\n')
            fake.chmod(0o700)
        token = self.root/'join-token'
        token.write_text('test-only-token')
        (self.root/'join.cfg').write_text('[defaults]\nstdout_callback=default\n')
        for scoped in (False, True):
            for exit_code in (0, 7):
                with self.subTest(scoped=scoped, exit_code=exit_code):
                    captured = self.root/f'join-{scoped}-{exit_code}.jsonl'
                    variables = {'ansible_python_interpreter': sys.executable,
                        'continuum_scoped_kubeedge': scoped,
                        'continuum_kubeedge_image_repository': '127.0.0.1:5000',
                        'continuum_scoped_kubeedge_guest_token_file': str(token),
                        'rm_kubeedge_edge_join_continuum_home': str(self.root),
                        'rm_kubeedge_edge_join_cloud_ip': '192.0.2.1',
                        'rm_kubeedge_edge_join_kubeedge_version': '1.22.0',
                        'rm_kubeedge_edge_join_state': {'stat': {'exists': False}},
                        'capture_file': str(captured), 'join_exit': str(exit_code)}
                    play = [{'hosts': 'all', 'gather_facts': False, 'vars': variables,
                        'tasks': [join, {'name': 'Check actual shell status',
                            'ansible.builtin.assert': {'that':
                                f'rm_kubeedge_edge_join_result.rc == {exit_code}'}}]}]
                    path = self.root/'join.yml'
                    path.write_text(yaml.safe_dump(play))
                    result = subprocess.run([str(ansible), '-i', 'localhost,', '-c', 'local',
                        str(path)],capture_output=True,text=True,timeout=30,
                        env={**os.environ,'ANSIBLE_CONFIG':str(self.root/'join.cfg'),
                             'ANSIBLE_HOME':str(self.root/'join-home'),
                             'ANSIBLE_LOCAL_TEMP':str(self.root/'join-tmp')},check=False)
                    self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                    calls = [json.loads(line) for line in captured.read_text().splitlines()]
                    joins = [call for call in calls if call[:2] == ['keadm', 'join']]
                    self.assertEqual(len(joins), 1 if exit_code == 0 else 3)
                    self.assertTrue(all(not any(arg.startswith('rc=') for arg in call)
                                        for call in joins))
                    self.assertEqual(len(calls), 1 if exit_code == 0 else 11)

    def test_actual_cluster_playbook_cleans_tokens_after_each_role_failure(self):
        """Execute the real block/always flow with inert roles and local temporary files."""
        ansible = Path(sys.executable).with_name('ansible-playbook')
        if not ansible.is_file():
            self.skipTest('ansible-playbook beside test Python is required')
        for failure in ('none','cloud','edge'):
            with self.subTest(failure=failure):
                work = self.root/failure
                work.mkdir()
                local, guest = work/'local-token', work/'guest-token'
                flannel = work/'flannel.yaml'
                for role in ('kubeedge_cloudcore','kubeedge_edge_join'):
                    tasks = work/'roles'/role/'tasks'
                    tasks.mkdir(parents=True)
                    content = [{'name':'Create inert owned fixture files',
                                'ansible.builtin.copy':{'dest':str(path),
                                    'content':'test-only-token','mode':'0600'}}
                               for path in ((local,guest,flannel) if role.endswith('cloudcore')
                                            else (guest,))]
                    point = 'cloud' if role.endswith('cloudcore') else 'edge'
                    content.append({'name':'Controlled inert role outcome',
                        'ansible.builtin.assert':{'that':'failure_point != '+repr(point)}})
                    (tasks/'main.yml').write_text(yaml.safe_dump(content))
                playbook = work/'cluster.yml'
                playbook.write_bytes((ROOT/'modules/software/kubeedge/cluster.yml').read_bytes())
                inventory = {'all':{'vars':{
                    'ansible_connection':'local','ansible_become':False,
                    'ansible_python_interpreter':sys.executable,'failure_point':failure,
                    'continuum_scoped_kubeedge_token_file':str(local),
                    'continuum_scoped_kubeedge_guest_token_file':str(guest),
                    'continuum_scoped_flannel_path':str(flannel),
                },'children':{'cloudcontroller':{'hosts':{'controller':{}}},
                              'edges':{'hosts':{'edge':{}}}}}}
                (work/'inventory.yml').write_text(yaml.safe_dump(inventory))
                (work/'ansible.cfg').write_text(
                    '[defaults]\nroles_path='+str(work/'roles')+'\nstdout_callback=default\n')
                result = subprocess.run([str(ansible),'-i',str(work/'inventory.yml'),
                    '--forks','1',str(playbook)],capture_output=True,text=True,timeout=60,
                    env={**os.environ,'ANSIBLE_CONFIG':str(work/'ansible.cfg'),
                         'ANSIBLE_HOME':str(work/'ansible-home'),
                         'ANSIBLE_LOCAL_TEMP':str(work/'ansible-tmp')},check=False)
                self.assertEqual(result.returncode == 0,failure == 'none',
                                 result.stdout+'\n'+result.stderr)
                self.assertFalse(local.exists(),result.stdout)
                self.assertFalse(guest.exists(),result.stdout)
                self.assertFalse(flannel.exists(),result.stdout)

    def test_real_join_error_reporter_redacts_before_bounding_and_keeps_failures(self):
        """Actual Ansible output exposes useful errors without a full or truncated token."""
        ansible = Path(sys.executable).with_name('ansible-playbook')
        if not ansible.is_file():
            self.skipTest('ansible-playbook beside test Python is required')
        tasks = yaml.safe_load((ROOT/'roles/resource_manager/kubeedge_edge_join/tasks/main.yml')
                               .read_bytes())
        reporter = next(row for row in tasks
                        if row['name'] == 'Report a redacted KubeEdge join failure')
        secret = 'sensitive-token-'*60
        token = self.root/'reporter-token'
        token.write_text(secret+'\n')
        token.chmod(0o600)
        (self.root/'reporter.cfg').write_text('[defaults]\nstdout_callback=default\n')
        examples = (
            ({'rc':1,'stdout':secret+' join failure '+'x'*8000,
              'stderr':'actionable image error '+secret},False),
            ({'stdout':'missing status','stderr':''},False),
            ({'rc':0,'stdout':secret},True),
            ({'skipped':True},True),
        )
        for number,(result_value,succeeds) in enumerate(examples):
            with self.subTest(number=number):
                play = [{'name':'Exercise the real secret-safe reporter','hosts':'all',
                    'gather_facts':False,'vars':{
                        'continuum_scoped_kubeedge_token_file':str(token),
                        'rm_kubeedge_edge_join_continuum_home':str(self.root),
                        'rm_kubeedge_edge_join_result':result_value,
                    },'tasks':[reporter]}]
                path = self.root/('reporter-'+str(number)+'.yml')
                path.write_text(yaml.safe_dump(play))
                result = subprocess.run([str(ansible),'-i','localhost,','-c','local',str(path)],
                    capture_output=True,text=True,timeout=30,
                    env={**os.environ,'ANSIBLE_CONFIG':str(self.root/'reporter.cfg'),
                         'ANSIBLE_HOME':str(self.root/'reporter-home'),
                         'ANSIBLE_LOCAL_TEMP':str(self.root/'reporter-tmp')},check=False)
                self.assertEqual(result.returncode == 0,succeeds,result.stdout+result.stderr)
                self.assertNotIn('sensitive-token-',result.stdout+result.stderr)
                if number == 0:
                    self.assertIn('actionable image error',result.stdout)
                    self.assertIn('[redacted]',result.stdout)
