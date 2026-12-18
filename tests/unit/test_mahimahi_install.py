"""Run the role's actual control-host tasks against local Git cache fixtures."""

import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from infrastructure.qemu import qemu


ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT/'roles/infrastructure/mahimahi'


class MahimahiCanonicalSourceTests(unittest.TestCase):
    """Admit one reviewed coordinator preparation role without relaxing arbitrary recipes."""

    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.role = self.root/'roles/infrastructure/mahimahi'
        shutil.copytree(ROLE, self.role)
        preparation = self.root/'playbooks/infrastructure/qemu_prepare_replay_source.yml'
        preparation.parent.mkdir(parents=True)
        shutil.copy2(ROOT/'playbooks/infrastructure/qemu_prepare_replay_source.yml', preparation)
        self.entry = {'role': 'mahimahi',
                      'when': 'continuum_enable_mahimahi | default(false)'}
        self.config = {'base': str(self.root), 'infrastructure': {
            'wireless_network_preset': '4g_us_verizon_mahimahi'}}

    def closure(self):
        """Exercise the real canonical role discovery and content admission."""
        play = self.root/'base.yml'
        play.write_text(yaml.safe_dump([{'hosts': 'base', 'roles': [self.entry]}]))
        return qemu._canonical_source_closure(  # pylint: disable=protected-access
            self.config, ('base.yml',), {'continuum_enable_mahimahi': True})

    def test_exact_reviewed_role_enters_source_fingerprint_closure(self):
        """The maintained coordinator tasks are explicitly admitted, not generally enabled."""
        roles, files = self.closure()
        self.assertEqual([name for name, _path, _vars in roles], ['mahimahi'])
        expected = {str(self.root/'base.yml')}
        expected.add(str(self.root/'playbooks/infrastructure/qemu_prepare_replay_source.yml'))
        expected.update(str(path) for path in self.role.rglob('*') if path.is_file())
        self.assertEqual(set(files), expected)

    def test_changed_missing_extra_and_linked_sources_are_rejected(self):
        """Every admitted role file is immutable; foreign code never inherits its exception."""
        source = self.role/'tasks/main.yml'
        original = source.read_bytes()
        for damage in ('changed', 'missing', 'extra', 'symlink'):
            with self.subTest(damage=damage):
                extra = self.role/'foreign.yml'
                if damage == 'changed':
                    source.write_bytes(original+b'\n')
                elif damage == 'missing':
                    source.unlink()
                elif damage == 'extra':
                    extra.write_text('foreign controller task')
                else:
                    extra.write_bytes(original)
                    source.unlink()
                    source.symlink_to(extra)
                with self.assertRaisesRegex(ValueError, 'Mahimahi|symlink'):
                    self.closure()
                source.unlink(missing_ok=True)
                source.write_bytes(original)
                extra.unlink(missing_ok=True)

    def test_role_parameters_and_public_overrides_cannot_redirect_controller_actions(self):
        """A module or play cannot change the trusted role's cache, source or build intent."""
        self.entry['vars'] = {'mahimahi_source_dir': '/foreign'}
        with self.assertRaisesRegex(ValueError, 'Mahimahi|reserved'):
            self.closure()
        for key in ('mahimahi_source_dir', 'mahimahi_repo_url', 'mahimahi_compiler_environment'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'reserved'):
                qemu.validate_base_recipe_variables({key: '/foreign'})

    def test_imported_source_and_preparation_changes_remain_rejected(self):
        """Both acquisition entrypoints belong to the exact reviewed source closure."""
        for path in (self.role/'tasks/source.yml',
                     self.root/'playbooks/infrastructure/qemu_prepare_replay_source.yml'):
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(original+b'\n')
                with self.assertRaisesRegex(ValueError, 'reviewed bytes'):
                    self.closure()
                path.write_bytes(original)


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
        tasks = yaml.safe_load((ROOT/'playbooks/infrastructure/qemu_prepare_replay_source.yml')
                               .read_bytes())[0]['tasks']
        return self.run_tasks(tasks, defaults)

    def run_tasks(self, tasks, variables, *, umask=-1):
        """Run actual maintained tasks with temporary files and local module transports."""
        playbook = self.root/'playbook.json'
        playbook.write_text(json.dumps([{
            'hosts': 'localhost', 'gather_facts': False, 'become': False,
            'vars': variables, 'tasks': tasks,
        }]))
        environment = {**os.environ, 'ANSIBLE_HOME': str(self.root/'ansible'),
                       'ANSIBLE_LOCAL_TEMP': str(self.root/'ansible/tmp'),
                       'ANSIBLE_REMOTE_TEMP': str(self.root/'ansible/remote'),
                       'ANSIBLE_NOCOLOR': '1', 'ANSIBLE_STDOUT_CALLBACK': 'default'}
        return subprocess.run([
            str(Path(sys.executable).with_name('ansible-playbook')), '-i', 'localhost,',
            '-c', 'local', str(playbook),
        ], capture_output=True, text=True, env=environment, timeout=60, check=False, umask=umask)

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

    def test_acquired_source_stays_frozen_and_later_mutation_still_fails(self):
        """Repeat preparation is stable; later source corruption still refuses sealing."""
        first = self.run_control_tasks(self.first)
        self.assertEqual(first.returncode, 0, first.stdout+first.stderr)
        name = 'base0_alice'
        config = {'base': str(ROOT), 'infrastructure': {
            'base_path': str(self.root/'allocation'),
            'wireless_network_preset': '4g_us_verizon_mahimahi'},
            'qemu_base_recipes': {name: qemu.BaseRecipe(
                ('playbooks/infrastructure/common_base_install.yml',),
                {'continuum_enable_mahimahi': True})}}
        baseline = qemu._expected_base_image_metadata(  # pylint: disable=protected-access
            config, (), name, timezone='UTC')
        self.assertEqual(baseline['base_recipe_inputs']['mahimahi_source'], 'available')
        second = self.run_control_tasks(self.first)
        self.assertEqual(second.returncode, 0, second.stdout+second.stderr)
        entries = ((None, name, 'base', 'missing'),)
        qemu._verify_canonical_base_snapshot(  # pylint: disable=protected-access
            config, (), entries, 'UTC', {name: baseline})
        (self.root/'allocation/.continuum/mahimahi/repo/source.txt').write_text('changed')
        with self.assertRaisesRegex(RuntimeError, 'recipe changed'):
            qemu._verify_canonical_base_snapshot(  # pylint: disable=protected-access
                config, (), entries, 'UTC', {name: baseline})

    @staticmethod
    def selected_tasks(names):
        """Preserve real block conditions when exercising a bounded external-command seam."""
        selected = []
        def visit(tasks, inherited=()):
            for task in tasks:
                own = task.get('when', [])
                conditions = (*inherited, *((own,) if isinstance(own, str) else own))
                if task['name'] in names:
                    selected.append({**task, 'when': list(conditions)})
                elif 'block' in task:
                    visit(task['block'], conditions)
        visit(yaml.safe_load((ROLE/'tasks/main.yml').read_bytes()))
        return selected

    def test_source_archive_preserves_tree_and_cleans_transient_files(self):
        """Restrictive staging still publishes readable public traces without widening siblings."""
        for mask in (0o002, 0o077):
            with self.subTest(umask=oct(mask)):
                self.check_source_archive(mask)

    def check_source_archive(self, mask):
        """Keep collaborative and private native staging semantics under their actual umask."""
        source, build, cache = (self.root/(name+'-'+str(mask))
                                for name in ('export', 'build', 'cache'))
        original_umask = os.umask(mask)
        try:
            for directory in (source, build, cache):
                directory.mkdir()
            (source/'traces').mkdir()
            (source/'traces/selected.up').write_bytes(b'0\n1\n')
            (source/'traces/selected.down').write_bytes(b'0\n2\n')
            (source/'sub').mkdir()
            (source/'sub/trace').write_bytes(b'unrelated private data\n')
        finally:
            os.umask(original_umask)
        (source/'sub/trace').chmod(0o640 if mask == 0o002 else 0o600)
        (source/'configure').write_text('#!/bin/sh\nexit 0\n')
        (source/'configure').chmod(0o750 if mask == 0o002 else 0o700)
        (source/'relative-link').symlink_to('sub/trace')
        (source/'traces/relative-link').symlink_to('../sub/trace')
        tasks = self.staging_tasks()
        result = self.run_tasks(tasks, {
            'mahimahi_build_ready': False, 'mahimahi_source_dir': str(source),
            'mahimahi_build_dir': str(build), 'mahimahi_cache_dir': str(cache),
        }, umask=mask)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertEqual(build.stat().st_mode & 0o777, 0o755)
        self.assertEqual(build.stat().st_uid, os.geteuid())
        self.assertEqual({str(path.relative_to(build)) for path in build.rglob('*')},
                         {str(path.relative_to(source)) for path in source.rglob('*')})
        for path in source.rglob('*'):
            target = build/path.relative_to(source)
            if path.is_symlink():
                self.assertEqual(os.readlink(target), os.readlink(path))
                self.assertEqual(target.lstat().st_mode, path.lstat().st_mode)
            else:
                expected_mode = (0o755 if path.is_dir() else 0o644) \
                    if path.relative_to(source).parts[0] == 'traces' \
                    else path.stat().st_mode & 0o777
                self.assertEqual(target.stat().st_mode & 0o777, expected_mode,
                                 str(path.relative_to(source)))
                self.assertEqual(target.stat().st_uid, os.geteuid())
                if path.is_file():
                    self.assertEqual(target.read_bytes(), path.read_bytes())
        self.assertEqual(list(cache.iterdir()), [])
        self.assertFalse((build/'.git').exists())

    def staging_tasks(self):
        """Run the actual staging block, admitting its real fixture owner instead of guest root."""
        tasks = self.selected_tasks({'Stage Mahimahi source through one archive'})
        self.assertEqual(len(tasks), 1)
        for task in tasks[0]['block']:
            if task['name'] == 'Require extracted root-owned public trace directory':
                checks = task['ansible.builtin.assert']['that']
                self.assertIn('mahimahi_trace_directory.stat.uid == 0', checks)
                task['ansible.builtin.assert']['that'] = [
                    check.replace('mahimahi_trace_directory.stat.uid == 0',
                                  'mahimahi_trace_directory.stat.uid == '+str(os.geteuid()))
                    for check in checks]
        return tasks

    def test_source_archive_refuses_missing_or_linked_trace_root_and_cleans_transients(self):
        """Neither a missing trace tree nor an archive symlink authorizes recursive chmod."""
        for case in ('missing', 'linked'):
            with self.subTest(case=case):
                root = self.root/case
                root.mkdir()
                source, build, cache = (root/name for name in ('export', 'build', 'cache'))
                for directory in (source, build, cache):
                    directory.mkdir()
                (source/'private').mkdir(mode=0o700)
                (source/'private/data').write_bytes(b'untouched\n')
                (source/'private/data').chmod(0o600)
                if case == 'linked':
                    (source/'traces').symlink_to('private')
                result = self.run_tasks(self.staging_tasks(), {
                    'mahimahi_build_ready': False, 'mahimahi_source_dir': str(source),
                    'mahimahi_build_dir': str(build), 'mahimahi_cache_dir': str(cache),
                }, umask=0o077)
                self.assertNotEqual(result.returncode, 0, result.stdout+result.stderr)
                self.assertIn('Require extracted root-owned public trace directory', result.stdout)
                self.assertEqual((build/'private/data').stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(cache.iterdir()), [])
                self.assertFalse((build/'.continuum-source.tar').exists())

    def test_trace_permission_guard_requires_real_existing_root_owned_directory(self):
        """Keep production's root check exact while staging local fixtures without privilege."""
        tasks = self.selected_tasks({'Require extracted root-owned public trace directory'})
        self.assertEqual(len(tasks), 1)
        valid = {'exists': True, 'isdir': True, 'islnk': False, 'uid': 0}
        for values in (valid, {'exists': False}, {**valid, 'isdir': False},
                       {**valid, 'islnk': True}, {**valid, 'uid': os.geteuid()+1}):
            with self.subTest(values=values):
                result = self.run_tasks(tasks, {'mahimahi_build_ready': False,
                    'mahimahi_trace_directory': {'stat': values}})
                self.assertEqual(result.returncode == 0, values == valid,
                                 result.stdout+result.stderr)

    def test_native_cache_identity_controls_real_scoped_build_and_install_commands(self):
        """Stale binaries/recipes must rebuild; an exact protected cache must skip installation."""
        tasks = self.selected_tasks({
            'Define requested Mahimahi build identity', 'Decide whether Mahimahi build is current',
            'Run Mahimahi autogen step', 'Run Mahimahi configure step',
            'Build Mahimahi', 'Install Mahimahi',
        })
        recipe = {
            'source_revision': '1'*40,
            'patch_sha256': 'ac34c7fee63ab89faab14d1b9729777e020393554802403c2ed19bf1279478d5',
            'role_sha256': hashlib.sha256(''.join(hashlib.sha256(path.read_bytes()).hexdigest()
                                                 for path in (
                ROLE/'tasks/main.yml', ROLE/'tasks/source.yml',
                ROOT/'playbooks/infrastructure/qemu_prepare_replay_source.yml',
            )).encode()).hexdigest(),
            'compiler_environment': {'CC': '/usr/bin/gcc-7', 'CXX': '/usr/bin/g++-7'},
        }
        identity = {'recipe': recipe, 'binary_sha256': 'a'*64}
        for case in ('hit', 'changed-binary', 'changed-recipe', 'missing-marker',
                     'malformed-marker', 'writable-marker', 'symlink-binary',
                     'missing-binary', 'symlink-marker'):
            with self.subTest(case=case):
                build = self.root/case
                build.mkdir()
                for name, body in (
                    ('autogen.sh', '#!/bin/sh\nprintf generated > generated\n'),
                    ('configure', '#!/bin/sh\nprintf "%s\\n" "CC=$CC" "CXX=$CXX" > configured\n'),
                ):
                    (build/name).write_text(body)
                    (build/name).chmod(0o700)
                (build/'Makefile').write_text(
                    '.PHONY: all install\nall:\n\tprintf "%s\\n" "$(MAKEFLAGS)" > built\n'
                    'install:\n\tprintf installed > installed\n')
                stamp = deepcopy(identity)
                if case == 'changed-recipe':
                    stamp['recipe']['source_revision'] = '0'*40
                content = json.dumps(stamp, sort_keys=True).encode()
                if case == 'malformed-marker':
                    content = b'not a build identity'
                variables = yaml.safe_load((ROLE/'defaults/main.yml').read_bytes())
                variables.update(
                    role_path=str(ROLE), mahimahi_repo_version='1'*40,
                    mahimahi_build_dir=str(build),
                    mahimahi_installed={'stat': {
                        'exists': True, 'isreg': case != 'symlink-binary',
                        'islnk': case == 'symlink-binary', 'uid': 0, 'mode': '4755',
                        'checksum': ('b' if case == 'changed-binary' else 'a')*64}},
                    mahimahi_marker={'stat': {'exists': case != 'missing-marker',
                                             'isreg': case != 'symlink-marker',
                                             'islnk': case == 'symlink-marker', 'uid': 0,
                                             'mode': ('0666' if case == 'writable-marker'
                                                      else '0644')}},
                    mahimahi_marker_content={'content': base64.b64encode(content).decode()},
                    mahimahi_build_directory={'stat': {'exists': True, 'isdir': True,
                                                       'islnk': False, 'uid': 0, 'mode': '0755'}},
                )
                if case == 'missing-binary':
                    variables['mahimahi_installed'] = {'stat': {'exists': False}}
                result = self.run_tasks(tasks, variables)
                self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                if case == 'hit':
                    self.assertFalse((build/'installed').exists())
                else:
                    self.assertTrue((build/'configured').is_file(), result.stdout+result.stderr)
                    self.assertEqual((build/'configured').read_text(),
                                     'CC=/usr/bin/gcc-7\nCXX=/usr/bin/g++-7\n')
                    self.assertIn('-j2', (build/'built').read_text())
                    self.assertEqual((build/'installed').read_text(), 'installed')

    def test_recursive_refresh_refuses_foreign_or_overridden_build_directories(self):
        """Only the fixed root-owned guest build directory may be refreshed."""
        tasks = self.selected_tasks({'Require owned guest Mahimahi build directory'})
        for path, uid, mode, symlink in (
            ('/', 0, '0755', False), ('/home/matthijs', 0, '0755', False),
            ('/home/mahimahi', 1000, '0755', False),
            ('/home/mahimahi', 0, '0777', False), ('/home/mahimahi', 0, '0755', True),
        ):
            with self.subTest(path=path, uid=uid, mode=mode, symlink=symlink):
                result = self.run_tasks(tasks, {
                    'mahimahi_build_dir': path,
                    'mahimahi_build_directory': {'stat': {
                        'exists': True, 'uid': uid, 'mode': mode,
                        'isdir': not symlink, 'islnk': symlink}},
                })
                self.assertNotEqual(result.returncode, 0, result.stdout+result.stderr)
        for state in ({'exists': False}, {'exists': True, 'uid': 0, 'mode': '0755',
                                         'isdir': True, 'islnk': False}):
            result = self.run_tasks(tasks, {
                'mahimahi_build_dir': '/home/mahimahi',
                'mahimahi_build_directory': {'stat': state},
            })
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)

    def test_maintained_correction_applies_with_the_actual_zero_fuzz_command(self):
        """Git applicability alone must not hide a GNU-patch context incompatibility."""
        # Independent context from pinned 42c0e016 src/frontend/link_queue.cc, lines 38-55.
        source = (
            '\n    // Checking for the source ip\n\n'
            '    struct packet* pkt = (struct packet*)malloc(sizeof(struct packet));\n\n'
            '    if (pkt == NULL) {\n        return false;\n    }\n\n'
            '    const char* raw_bytes = contents.data();\n'
            '    size_t packet_len = contents.size();\n\n'
            '    if (packet_len < sizeof(struct ethernet_header) + sizeof(struct ip_hdr)) {\n'
            '        free(pkt);\n        return false;\n    }\n\n'
            '    memcpy(&pkt->eth_hdr, raw_bytes, sizeof(struct ethernet_header));\n'
        )
        target = self.root/'src/frontend/link_queue.cc'
        target.parent.mkdir(parents=True)
        target.write_text(source)
        (self.root/'packet-match-stack.patch').write_bytes(
            (ROLE/'files/packet-match-stack.patch').read_bytes())
        commands = self.selected_tasks({'Apply packet matcher correction to clean source'})
        self.assertEqual(len(commands), 1)
        command = commands[0]
        result = subprocess.run(command['ansible.builtin.command']['argv'], cwd=self.root,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertNotIn('fuzz', result.stdout.lower())
        self.assertIn('struct packet packet_storage;', target.read_text())
        self.assertNotIn('malloc(', target.read_text())
        self.assertNotIn('free(pkt)', target.read_text())


class MahimahiRoleTests(unittest.TestCase):
    repo_root = Path(__file__).resolve().parents[2]

    def test_role_defaults_use_runtime_cache(self):
        defaults = (
            self.repo_root / "roles" / "infrastructure" / "mahimahi" / "defaults" / "main.yml"
        ).read_text(encoding="utf-8")

        self.assertIn(
            'mahimahi_repo_url: "https://github.com/atlarge-research/continuum-modded-mahimahi.git"',
            defaults,
        )
        self.assertIn(
            'mahimahi_repo_version: "42c0e016778e1ad61617b33a7c6758e575599b5d"', defaults,
        )
        self.assertIn("mahimahi_repo_update: true", defaults)
        self.assertIn(
            'mahimahi_cache_dir: "{{ continuum_base_path }}/.continuum/mahimahi"',
            defaults,
        )
        self.assertIn('mahimahi_repo_dir: "{{ mahimahi_cache_dir }}/repo"', defaults)
        self.assertIn('mahimahi_source_dir: "{{ mahimahi_cache_dir }}/source"', defaults)
        self.assertNotIn("continuum_repo_root", defaults)

    def test_role_fetches_and_exports_clean_source_on_control_host(self):
        main = (
            self.repo_root / "roles" / "infrastructure" / "mahimahi" / "tasks" / "main.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("ansible.builtin.import_tasks: source.yml", main)
        tasks = (
            self.repo_root / "roles" / "infrastructure" / "mahimahi" / "tasks" / "source.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("ansible.builtin.git:", tasks)
        self.assertIn("repo: \"{{ mahimahi_repo_url }}\"", tasks)
        self.assertIn("dest: \"{{ mahimahi_repo_dir }}\"", tasks)
        self.assertIn("update: \"{{ mahimahi_repo_update }}\"", tasks)
        self.assertIn("delegate_to: localhost", tasks)
        self.assertIn("run_once: true", tasks)
        self.assertIn("become: false", tasks)
        self.assertIn("path: \"{{ mahimahi_source_dir }}/.git\"", tasks)
        self.assertIn("state: absent", tasks)
        self.assertIn("ansible.builtin.unarchive:", main)
        self.assertIn("dest: \"{{ mahimahi_build_dir }}/\"", main)
        self.assertIn("remote_src: true", main)
