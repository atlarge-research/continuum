"""Check the Mahimahi role and source fingerprint without invoking Ansible."""

from pathlib import Path
import shutil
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
