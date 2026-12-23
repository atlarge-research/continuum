"""Execute selected Kata, Docker and devmapper tasks against local fixtures."""

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

import yaml

from tests.unit.kata_fixtures import GUEST, OWNER, PACKAGES, helper
from tests.unit.kubernetes_fixtures import kata_options


ROOT = Path(__file__).resolve().parents[2]


class KataDevmapperRoleTests(unittest.TestCase):
    """Test owned devmapper settings using a temporary copy of containerd.toml."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pool, _ = helper().identity(OWNER, GUEST)

    def test_actual_role_changes_only_selected_tables_and_is_idempotent(self):
        """Execute only real fact/slurp/assert/replace/blockinfile tasks on a local fixture."""
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm):
                self._role_tables(arm)

    def _role_tables(self, arm):
        role = ROOT/'roles/resource_manager/kata_containers'
        tasks = yaml.safe_load((role/'tasks/devmapper.yml').read_bytes())
        facts = copy.deepcopy(tasks[:2])
        selected = copy.deepcopy([task for task in tasks
            if 'ansible.builtin.slurp' in task
            or task['name'] in (
                'Refuse an unknown devmapper configuration instead of overwriting it',
                'Change only the exact unused devmapper plugin table')])
        canonical = yaml.safe_load((role/'tasks/canonical.yml').read_bytes())
        handler = copy.deepcopy(next(task for task in canonical[2]['block']
                                     if 'ansible.builtin.blockinfile' in task))
        baseline = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_text()
        path = self.root/'containerd.toml'
        for task in selected:
            if 'ansible.builtin.slurp' in task:
                task['ansible.builtin.slurp']['src'] = str(path)
            if 'ansible.builtin.replace' in task:
                task['ansible.builtin.replace']['path'] = str(path)
        handler['ansible.builtin.blockinfile']['path'] = str(path)
        play = [{'hosts': 'localhost', 'connection': 'local',
            'gather_facts': False, 'become': False,
            'vars': {'ansible_python_interpreter': sys.executable,
                'ansible_remote_tmp': str(self.root/'remote'), 'role_path': str(role),
                'rm_kata_containers_owner': OWNER, 'rm_kata_containers_guest_uuid': GUEST,
                'rm_kata_containers_runtime': arm,
                'rm_kata_containers_runtime_filesystem': 'devmapper'},
            'tasks': facts+selected+[handler]}]
        play_path = self.root/'play.yml'
        play_path.write_text(yaml.safe_dump(play, sort_keys=False))
        environment = {**os.environ, 'ANSIBLE_LOCAL_TEMP': str(self.root/'local'),
            'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'}
        executable = Path(sys.executable).with_name('ansible-playbook')
        path.write_text(baseline)
        for attempt in range(2):
            result = subprocess.run([str(executable), '-i', 'localhost,', str(play_path)],
                capture_output=True, text=True, timeout=60, env=environment, check=False)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            if attempt:
                self.assertIn('changed=0', result.stdout)
        before, after = tomllib.loads(baseline), tomllib.loads(path.read_text())
        pool = after['plugins'].pop('io.containerd.snapshotter.v1.devmapper')
        old_pool = before['plugins'].pop('io.containerd.snapshotter.v1.devmapper')
        self.assertEqual(old_pool['pool_name'], '')
        self.assertEqual(pool, {'async_remove': False, 'base_image_size': '10GB',
            'pool_name': self.pool, 'root_path': '/var/lib/continuum-kata-devmapper/'+GUEST,
            'discard_blocks': True})
        runtimes = after['plugins']['io.containerd.grpc.v1.cri']['containerd']['runtimes']
        for name in ('kata-qemu', 'kata-fc'):
            expected = {'runtime_type': 'io.containerd.'+name+'.v2'}
            if name == arm:
                expected['snapshotter'] = 'devmapper'
            self.assertEqual(runtimes.pop(name), expected)
        self.assertEqual(after, before)
        unknown = baseline.replace('base_image_size = ""',
                                   'base_image_size = ""\n    fs_type = "xfs"')
        path.write_text(unknown)
        result = subprocess.run([str(executable), '-i', 'localhost,', str(play_path)],
            capture_output=True, text=True, timeout=60, env=environment, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(path.read_text(), unknown)


class KataDockerRoleTests(unittest.TestCase):
    """Exercise include variables, defaults and package selection with inert Ansible."""

    def test_canonical_include_pins_effective_packages_and_generic_defaults_stay_unchanged(self):
        """The shared Docker role retains both legacy branches; apt itself is never executed."""
        canonical = yaml.safe_load((ROOT /
            'roles/resource_manager/kata_containers/tasks/canonical.yml').read_text())
        include = copy.deepcopy(next(task for task in canonical[2]['block']
                                if task.get('ansible.builtin.include_role', {}).get('name')
                                == 'docker_setup'))
        generic = yaml.safe_load((ROOT /
            'roles/resource_manager/docker_setup/tasks/main.yml').read_text())
        select = next(task for task in generic if task['name'] ==
                      'Select compatible docker engine packages')
        install = next(task for task in generic if task['name'] == 'Install docker engine package')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            role = root / 'roles/docker_setup'
            (role / 'tasks').mkdir(parents=True)
            (role / 'defaults').mkdir()
            (role / 'defaults/main.yml').write_bytes((ROOT /
                'roles/resource_manager/docker_setup/defaults/main.yml').read_bytes())
            tasks = [select, {'name': 'Observe the actual apt arguments without running apt',
                     'ansible.builtin.set_fact': {'observed_install':
                                                  install['ansible.builtin.apt']}},
                     {'name': 'Require the exact package set for this branch',
                      'ansible.builtin.assert': {'that': [
                          'observed_install.name == expected_packages',
                          "observed_install.state == 'present'",
                          'observed_install.update_cache == true']}}]
            (role / 'tasks/main.yml').write_text(yaml.safe_dump(tasks, sort_keys=False))
            plays = []
            for upstream, selected, expected in (
                    (True, include, PACKAGES),
                    (True, {'ansible.builtin.include_role': {'name': 'docker_setup'}},
                     ['docker-ce', 'docker-ce-cli']),
                    (False, {'ansible.builtin.include_role': {'name': 'docker_setup'}},
                     ['docker.io'])):
                plays.append({'hosts': 'localhost', 'connection': 'local',
                    'gather_facts': False, 'become': False, 'vars': {
                        'rm_docker_setup_upstream_repo': {'stat': {'exists': upstream}},
                        'ansible_facts': {'packages': {}}, 'expected_packages': expected,
                        'rm_kata_containers_registry_ip': '127.0.0.1:5000',
                        'rm_kata_containers_username': 'guest'}, 'tasks': [selected]})
            path = root / 'play.yml'
            path.write_text(yaml.safe_dump(plays, sort_keys=False))
            environment = {**os.environ, 'ANSIBLE_ROLES_PATH': str(root / 'roles'),
                           'ANSIBLE_LOCAL_TEMP': str(root / 'local'), 'ANSIBLE_NOCOLOR': '1',
                           'ANSIBLE_STDOUT_CALLBACK': 'default'}
            result = subprocess.run([str(Path(sys.executable).with_name('ansible-playbook')),
                '-i', 'localhost,', str(path)], env=environment, capture_output=True, text=True,
                check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class KataRuntimeRoleTests(unittest.TestCase):
    """Check role input, archive, Jaeger and cgroup handling on local fixtures."""

    def test_canonical_role_refuses_bad_bytes_before_extraction_and_cleans_stage(self):
        """Reject changed Kata bytes without a download or an extraction attempt."""
        role = ROOT / "roles/resource_manager/kata_containers/tasks/main.yml"
        tasks = yaml.safe_load(role.read_text())
        self.assertTrue(any(task.get("ansible.builtin.import_tasks") == "canonical.yml"
                            for task in tasks), "explicit canonical role branch is missing")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role_root = root / "roles/kata_containers"
            shutil.copytree(role.parent.parent, role_root)
            canonical = role_root / "tasks/canonical.yml"
            tasks = yaml.safe_load(canonical.read_text())
            stage_parent = root / "staging"
            stage_parent.mkdir()
            tasks[1]["ansible.builtin.tempfile"]["path"] = str(stage_parent)
            marker = root / "EXTRACTION-WAS-REACHED"
            for task in tasks[2]["block"]:
                if "ansible.builtin.unarchive" in task:
                    del task["ansible.builtin.unarchive"]
                    task["ansible.builtin.command"] = {"argv": [sys.executable, "-c",
                        "from pathlib import Path; Path(" + repr(str(marker))
                        + ").touch(); raise SystemExit(1)"]}
            canonical.write_text(yaml.safe_dump(tasks, sort_keys=False))
            archive = root / "wrong.tar.xz"
            archive.write_bytes(b"wrong")
            play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "become": False, "vars": {
                         "ansible_python_interpreter": sys.executable,
                         "ansible_remote_tmp": str(root / "remote"),
                         "rm_kata_containers_canonical": True,
                         "rm_kata_containers_use_overlayfs": True,
                         "rm_kata_containers_archive": str(archive),
                         "rm_kata_containers_archive_sha256":
                             kata_options()["kata_artifact"]["sha256"],
                         "rm_kata_containers_jaeger_image_ref": "127.0.0.1:5000/jaeger@sha256:"
                             "232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf",
                         "rm_kata_containers_owner": "software.module:owned",
                         "rm_kata_containers_guest_uuid": "00000000-0000-0000-0000-000000000002",
                         "rm_kata_containers_jaeger_container_name":
                             "continuum-kata-00000000-0000-0000-0000-000000000002",
                     }, "roles": ["kata_containers"]}]
            path = root / "play.yml"
            path.write_text(yaml.safe_dump(play))
            environment = {**os.environ, "ANSIBLE_ROLES_PATH": str(root / "roles"),
                           "ANSIBLE_LOCAL_TEMP": str(root / "local"),
                           "ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
            executable = Path(sys.executable).with_name("ansible-playbook")
            result = subprocess.run([str(executable), "-i", "localhost,", str(path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Refuse changed release bytes", result.stdout, result.stderr)
            self.assertEqual(list(stage_parent.iterdir()), [])
            self.assertNotIn("Download Kata static release archive", result.stdout)
            self.assertNotIn("TASK [kata_containers : Extract", result.stdout)
            self.assertFalse(marker.exists())

    def test_real_canonical_input_assert_accepts_shared_jaeger_and_refuses_wrong_refs(self):
        """Exercise only the actual inert input assertion, never installation tasks."""
        role = ROOT / "roles/resource_manager/kata_containers/tasks/canonical.yml"
        guard = yaml.safe_load(role.read_text())[0]
        digest = '232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf'
        direct = '127.0.0.1:5000/jaeger@sha256:' + digest
        prefix = '127.0.0.1:5000/continuum/group/research-04.test_owner/software/'
        shared = prefix + 'a' * 64 + '/jaeger@sha256:' + digest
        cases = [('direct', direct, True), ('shared', shared, True),
                 ('foreign_authority', shared.replace('127.0.0.1', '192.0.2.1'), False),
                 ('foreign_root', shared.replace('/continuum/', '/foreign/'), False),
                 ('wrong_digest', shared[:-1] + '0', False),
                 ('tag', shared.split('@')[0] + ':1.47', False),
                 ('missing_namespace', '127.0.0.1:5000/continuum/software/' + 'a' * 64
                  + '/jaeger@sha256:' + digest, False),
                 ('uppercase_namespace', shared.replace('/group/', '/Group/'), False),
                 ('empty_component', shared.replace('/group/', '/group//'), False),
                 ('bad_component', shared.replace('/group/', '/group-/'), False),
                 ('uppercase_cohort', prefix + 'A' * 64 + '/jaeger@sha256:' + digest, False),
                 ('short_cohort', prefix + 'a' * 63 + '/jaeger@sha256:' + digest, False),
                 ('wrong_image', shared.replace('/jaeger@', '/pause@'), False),
                 ('trailing_path', shared + '/extra', False)]
        tasks = []
        for label, reference, accepted in cases:
            tasks.extend([{**guard, 'name': label, 'vars': {
                'rm_kata_containers_jaeger_image_ref': reference},
                'register': 'observed_guard', 'ignore_errors': True},
                {'name': 'Check ' + label, 'ansible.builtin.assert': {
                    'that': ['observed_guard.failed == ' + str(not accepted).lower()]}}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'become': False, 'vars': {
                         'rm_kata_containers_version': '3.1.3',
                         'rm_kata_containers_runtime_filesystem': 'overlayfs',
                         'rm_kata_containers_runtime': 'kata-qemu',
                         'rm_kata_containers_use_overlayfs': True,
                         'rm_kata_containers_archive': '/inert/not-used.tar.xz',
                         'rm_kata_containers_archive_sha256':
                             kata_options()['kata_artifact']['sha256'],
                         'rm_kata_containers_owner': 'software.module:owned',
                         'rm_kata_containers_guest_uuid': '00000000-0000-0000-0000-000000000002',
                         'rm_kata_containers_jaeger_container_name':
                             'continuum-kata-00000000-0000-0000-0000-000000000002',
                     }, 'tasks': tasks}]
            path = root / 'play.yml'
            path.write_text(yaml.safe_dump(play, sort_keys=False))
            environment = {**os.environ, 'ANSIBLE_LOCAL_TEMP': str(root / 'local'),
                           'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'}
            executable = Path(sys.executable).with_name('ansible-playbook')
            result = subprocess.run([str(executable), '-i', 'localhost,', str(path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_jaeger_guard_accepts_exact_absence_and_refuses_foreign_or_errors(self):
        """Distinguish a missing Jaeger container from a foreign owner or a Docker error."""
        role = ROOT / "roles/resource_manager/kata_containers/tasks/canonical.yml"
        block = yaml.safe_load(role.read_text())[2]["block"]
        guard = next(task for task in block
                     if task["name"] == "Refuse a conflicting Jaeger container")
        name = "continuum-kata-00000000-0000-0000-0000-000000000002"
        owner = "software.module:maintained-kata"
        guest_uuid = "00000000-0000-0000-0000-000000000002"

        def existing(observed_owner=owner, observed_uuid=guest_uuid):
            return {"rc": 0, "stderr": "", "stdout": json.dumps([{"Config": {"Labels": {
                "io.continuum.owner": observed_owner,
                "io.continuum.guest_uuid": observed_uuid}}}])}

        absence = {"rc": 1, "stdout": "[]\n", "stderr":
                   "Error response from daemon: No such container: " + name + "\n"}
        cases = [("docker26_absence", absence, True),
                 ("legacy_container_absence", {**absence, "stderr":
                  "Error: No such container: " + name + "\n"}, True),
                 ("legacy_object_absence", {**absence, "stderr":
                  "Error: No such object: " + name + "\n"}, True),
                 ("owned_existing", existing(), True),
                 ("foreign_owner", existing("software.module:foreign"), False),
                 ("foreign_guest", existing(observed_uuid="foreign"), False),
                 ("wrong_absence_name", {**absence, "stderr":
                  absence["stderr"].replace(name, "another-container")}, False),
                 ("daemon_error", {**absence, "stderr":
                  "Cannot connect to the Docker daemon\n"}, False),
                 ("mixed_error", {**absence, "stderr":
                  absence["stderr"] + "unexpected daemon error\n"}, False),
                 ("unexpected_stdout", {**absence, "stdout": "unexpected\n"}, False),
                 ("other_status", {**absence, "rc": 2}, False)]
        tasks = []
        for label, record, accepted in cases:
            tasks.extend([{**guard, "name": label, "vars": {
                "rm_kata_containers_existing": record}, "register": "observed_guard",
                "ignore_errors": True}, {"name": "Check " + label,
                "ansible.builtin.assert": {"that": [
                    "observed_guard.failed == " + str(not accepted).lower()]}}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "become": False, "vars": {
                         "rm_kata_containers_jaeger_container_name": name,
                         "rm_kata_containers_owner": owner,
                         "rm_kata_containers_guest_uuid": guest_uuid}, "tasks": tasks}]
            path = root / "play.yml"
            path.write_text(yaml.safe_dump(play, sort_keys=False))
            environment = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(root / "local"),
                           "ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
            executable = Path(sys.executable).with_name("ansible-playbook")
            result = subprocess.run([str(executable), "-i", "localhost,", str(path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("docker inspect rc=1; stderr=Cannot connect", result.stdout)

    def test_real_qemu_devmapper_cgroup_task_is_scoped_and_idempotent(self):
        """Apply the scoped runtime setting twice and verify both the TOML and the change flag."""
        block = yaml.safe_load((ROOT/'roles/resource_manager/kata_containers/tasks/'
                                'canonical.yml').read_text())[2]['block']
        task = next(row for row in block if row['name'] ==
                    'Use one systemd sandbox cgroup for QEMU devmapper')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tasks = []
            paths = []
            for arm, filesystem in (('kata-qemu', 'devmapper'), ('kata-qemu', 'overlayfs'),
                                    ('kata-fc', 'devmapper')):
                path = root/(arm+'-'+filesystem+'.toml')
                path.write_text('[runtime]\nsandbox_cgroup_only=false\nenable_tracing=true\n')
                paths.append((path, arm == 'kata-qemu' and filesystem == 'devmapper'))
                changed = {**task, 'ansible.builtin.replace': {
                    **task['ansible.builtin.replace'], 'path': str(path)}, 'vars': {
                        'rm_kata_containers_runtime': arm,
                        'rm_kata_containers_runtime_filesystem': filesystem}}
                tasks.extend([changed, {**changed, 'register': 'repeated'}, {
                    'name': 'Repeated correction makes no further change',
                    'ansible.builtin.assert': {'that': ['not repeated.changed']}}])
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'become': False, 'vars': {'ansible_python_interpreter': sys.executable},
                     'tasks': tasks}]
            path = root/'play.yml'
            path.write_text(yaml.safe_dump(play, sort_keys=False))
            environment = {**os.environ, 'ANSIBLE_LOCAL_TEMP': str(root/'local'),
                           'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'}
            result = subprocess.run([str(Path(sys.executable).with_name('ansible-playbook')),
                '-i', 'localhost,', str(path)], env=environment, capture_output=True,
                text=True, check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            for config, expected in paths:
                self.assertIs(tomllib.loads(config.read_text())['runtime'][
                    'sandbox_cgroup_only'], expected)
