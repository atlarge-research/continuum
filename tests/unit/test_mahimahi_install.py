"""Run the role's actual control-host tasks against local Git cache fixtures."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT/'roles/infrastructure/mahimahi'


class MahimahiSourceCacheTests(unittest.TestCase):
    """An existing cache must follow the requested commit and reject dirty exports."""

    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.repo = self.root/'upstream'
        self.repo.mkdir()
        self.git('init', '--quiet')
        (self.repo/'source.txt').write_text('first\n')
        self.git('add', 'source.txt')
        self.git('commit', '--quiet', '-m', 'first')
        self.first = self.git('rev-parse', 'HEAD').strip()
        (self.repo/'source.txt').write_text('second\n')
        self.git('commit', '--quiet', '-am', 'second')
        self.second = self.git('rev-parse', 'HEAD').strip()

    def git(self, *args):
        """Keep all fixture commits inside the owned temporary repository."""
        result = subprocess.run(
            ['git', '-c', 'user.name=Continuum test', '-c', 'user.email=test@example.invalid',
             '-C', str(self.repo), *args], capture_output=True, text=True, check=True)
        return result.stdout

    def run_control_tasks(self, revision):
        """Execute maintained tasks, without guest installation or network acquisition."""
        defaults = yaml.safe_load((ROLE/'defaults/main.yml').read_bytes())
        defaults.update(continuum_base_path=str(self.root/'allocation'),
                        mahimahi_repo_url=str(self.repo), mahimahi_repo_version=revision,
                        ansible_python_interpreter=sys.executable)
        tasks = [task for task in yaml.safe_load((ROLE/'tasks/main.yml').read_bytes())
                 if task.get('delegate_to') == 'localhost']
        playbook = self.root/'playbook.json'
        playbook.write_text(json.dumps([{
            'hosts': 'localhost', 'gather_facts': False, 'vars': defaults, 'tasks': tasks,
        }]))
        environment = {**os.environ, 'ANSIBLE_HOME': str(self.root/'ansible'),
                       'ANSIBLE_LOCAL_TEMP': str(self.root/'ansible/tmp'),
                       'ANSIBLE_REMOTE_TEMP': str(self.root/'ansible/remote'),
                       'ANSIBLE_NOCOLOR': '1', 'ANSIBLE_STDOUT_CALLBACK': 'default'}
        return subprocess.run([
            str(Path(sys.executable).with_name('ansible-playbook')), '-i', 'localhost,',
            '-c', 'local', str(playbook),
        ], capture_output=True, text=True, env=environment, timeout=60, check=False)

    def test_existing_cache_exports_the_requested_new_commit(self):
        """Disabling updates must not silently export an earlier requested revision."""
        first = self.run_control_tasks(self.first)
        self.assertEqual(first.returncode, 0, first.stdout+first.stderr)
        export = self.root/'allocation/.continuum/mahimahi/source/source.txt'
        self.assertEqual(export.read_text(), 'first\n')
        second = self.run_control_tasks(self.second)
        self.assertEqual(second.returncode, 0, second.stdout+second.stderr)
        self.assertEqual(export.read_text(), 'second\n')

    def test_dirty_cache_fails_before_replacing_a_clean_export(self):
        """Untracked local content cannot enter an allegedly pinned source export."""
        first = self.run_control_tasks(self.first)
        self.assertEqual(first.returncode, 0, first.stdout+first.stderr)
        cache = self.root/'allocation/.continuum/mahimahi'
        (cache/'repo/untracked-input').write_text('foreign\n')
        dirty = self.run_control_tasks(self.first)
        self.assertNotEqual(dirty.returncode, 0, dirty.stdout+dirty.stderr)
        self.assertFalse((cache/'source/untracked-input').exists())
