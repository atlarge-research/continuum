"""Canonical-only Docker pins use the real role selection without running apt."""

from copy import deepcopy
import os
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from tests.unit import test_kube_kata_runtime


ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ['docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
            'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy', 'containerd.io=1.7.27-1']


class KataDockerPackageTests(unittest.TestCase):
    """Execute actual include vars, defaults and package selection through inert Ansible."""

    def test_canonical_include_pins_effective_packages_and_generic_defaults_stay_unchanged(self):
        """The shared Docker role retains both legacy branches; apt itself is never executed."""
        canonical = yaml.safe_load((ROOT /
            'roles/resource_manager/kata_containers/tasks/canonical.yml').read_text())
        include = deepcopy(next(task for task in canonical[2]['block']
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

    def test_worker_package_readback_precedes_delegated_config_check_and_rejects_drift(self):
        """The existing capture boundary sees actual versions even when config validation fails."""
        helper = test_kube_kata_runtime.KubeKataRuntimeTests()
        self.addCleanup(helper.doCleanups)
        fixture, runtime, context = helper.prepared_context()
        node = test_kube_kata_runtime.NodeArtifact(
            Path('/private/node'), 'a' * 64, {'version': 'v1.27.0'}, {}, {})
        calls, drift = [], [False]
        expected = PACKAGES
        arguments = ['/usr/bin/dpkg-query', '--show', '--showformat=${Package}=${Version}\\n',
                     'containerd.io', 'docker-ce', 'docker-ce-cli']

        def query(_context, guest, args, **kwargs):
            calls.append((guest.vm_id, args))
            if args[0] == '/usr/bin/dpkg-query':
                return ['containerd.io=2.3.0', *expected[:-1]] if drift[0] else sorted(expected)
            return helper.native_query(fixture, context, _context, guest, args, **kwargs)

        with mock.patch.object(runtime.artifact, 'verify_archive', return_value=Path('/kata')), \
                mock.patch.object(runtime.kubecontrol, 'verify_node_artifact', return_value=node), \
                mock.patch.object(runtime, 'retained_query', side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, 'retained_query',
                                  side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, '_check_guest_images',
                                  side_effect=ValueError('effective config failed')) as check, \
                mock.patch('modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256',
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            with self.assertRaisesRegex(ValueError, 'effective config failed'):
                prepared.after_action(2)
            self.assertEqual(calls[0], (2, arguments))
            check.assert_called_once()
            check.reset_mock()
            drift[0] = True
            with self.assertRaisesRegex(ValueError, 'package versions'):
                prepared.after_action(2)
            check.assert_not_called()


if __name__ == '__main__':
    unittest.main()
