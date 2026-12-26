"""Owner-local workspace checks and account locks without remote provisioning."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import pwd
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.infrastructure.qemu import host_workspace


@contextmanager
def workspace():
    """A pre-authorized traversable private runtime root and a trusted alias."""
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory)
        parent.chmod(0o711)
        root = parent / 'runtime'
        root.mkdir(mode=0o711)
        alias = parent / 'alias'
        alias.symlink_to(root, target_is_directory=True)
        request = {'uid': os.geteuid(),
                   'machine_id': Path('/etc/machine-id').read_text().strip(),
                   'login': pwd.getpwuid(os.geteuid()).pw_name,
                   'root': str(alias), 'real_root': str(root),
                   'libvirt_uid': os.geteuid() + 123}
        with patch.object(host_workspace.pwd, 'getpwnam',
                          return_value=SimpleNamespace(pw_uid=request['libvirt_uid'])):
            yield root, alias, request


def service_acl(uid):
    """Exact access entries in numeric getfacl output order, with no inherited grants."""
    return ('user::rwx', f'user:{uid}:--x', 'group::---', 'mask::--x', 'other::---')


class QemuHostWorkspaceTests(unittest.TestCase):
    """Validate real roots on their actual owner and never repair existing directories."""

    def test_existing_alias_resolves_only_to_its_admitted_owner_root(self):
        """A worker may resolve the common configured spelling to its other disk."""
        with workspace() as (root, alias, request):
            observed = host_workspace.inspect(request, fresh=True)
            self.assertEqual(observed['real_root'], str(root))
            self.assertEqual(observed['uid'], os.geteuid())
            self.assertEqual(observed['root'], str(alias))
            request['real_root'] = str(root.parent)
            with self.assertRaisesRegex(ValueError, 'resolved root'):
                host_workspace.inspect(request, fresh=True)

    def test_traversal_acl_on_dedicated_storage_and_run_through_alias(self):
        """Check the grant on each private component of both admitted paths."""
        with workspace() as (root, alias, request):
            root.chmod(0o710)
            run = root / 'run'
            run.mkdir()
            run.chmod(0o710)
            request.update(root=str(alias / 'run'), real_root=str(run))
            acl = service_acl(request['libvirt_uid'])
            with patch.object(host_workspace, '_acl', return_value=acl) as read:
                host_workspace.inspect(request, fresh=True)
            self.assertEqual({call.args[0] for call in read.call_args_list},
                             {root, alias, run, alias / 'run'})
            self.assertFalse(list(run.iterdir()))

    def test_traversal_requires_only_the_expected_service_and_no_defaults(self):
        """The mode alone cannot identify the service or inherited access."""
        with workspace() as (root, _alias, request):
            uid = request['libvirt_uid']
            root.chmod(0o710)
            acl = service_acl(uid)
            for entries in (
                ('user::rwx', 'group::--x', 'other::---'),
                service_acl(uid + 1),
                (*acl[:1], f'user:{uid}:r-x', *acl[2:]),
                (*acl[:2], 'group::--x', *acl[3:]),
                (*acl[:3], 'mask::r-x', acl[4]),
                (*acl, 'default:user::rwx'),
                (*acl[:2], f'user:{uid + 1}:--x', *acl[2:]),
            ):
                with self.subTest(entries=entries), patch.object(
                    host_workspace, '_acl', return_value=entries
                ), self.assertRaisesRegex(ValueError, 'untraversable'):
                    host_workspace.inspect(request, fresh=False)

    def test_traversal_acl_does_not_authorize_an_account_home(self):
        """Keep the exception for dedicated storage outside the login home."""
        with workspace() as (root, _alias, request):
            root.parent.chmod(0o710)
            account = SimpleNamespace(pw_name=request['login'], pw_dir=str(root.parent))
            acl = service_acl(request['libvirt_uid'])
            with patch.object(pwd, 'getpwuid', return_value=account), patch.object(
                host_workspace, '_acl', return_value=acl
            ), self.assertRaisesRegex(ValueError, 'untraversable'):
                host_workspace.inspect(request, fresh=True)

    def test_indirect_alias_cannot_hide_a_replaceable_path(self):
        """Both endpoints can look trusted when a writable hop lies between them."""
        with workspace() as (root, alias, request):
            shared = root.parent / 'shared'
            shared.mkdir()
            shared.chmod(0o777)
            (shared / 'link').symlink_to(root)
            alias.unlink()
            alias.symlink_to(shared / 'link')
            self.assertEqual(alias.resolve(), root)
            with self.assertRaisesRegex(ValueError, 'alias'):
                host_workspace.inspect(request, fresh=True)

    def test_native_acl_reader_keeps_default_entries_under_posix_environment(self):
        """Read the complete ACL without changing the caller's environment."""
        with workspace() as (root, _alias, request):
            root.parent.chmod(0o710)
            entries = (*service_acl(request['libvirt_uid']), 'default:user::rwx')
            reply = SimpleNamespace(stdout='\n'.join(entries))
            with patch.dict(os.environ, POSIXLY_CORRECT='1'), patch.object(
                host_workspace.subprocess, 'run', return_value=reply
            ) as command:
                with self.assertRaisesRegex(ValueError, 'untraversable'):
                    host_workspace.inspect(request, fresh=True)
                self.assertEqual(command.call_args.args[0][0], 'getfacl')
                self.assertNotIn('POSIXLY_CORRECT', command.call_args.kwargs['env'])
                self.assertIn('POSIXLY_CORRECT', os.environ)

    def test_wrong_uid_machine_login_nonempty_and_writable_root_fail(self):
        """Each physical owner's identity and untouched allocation are independently checked."""
        with workspace() as (root, _alias, request):
            for key, value in (('uid', request['uid'] + 1), ('machine_id', '0' * 32),
                               ('login', 'another-user'), ('libvirt_uid', request['libvirt_uid']+1)):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    host_workspace.inspect({**request, key: value}, fresh=True)
            (root / 'existing').write_text('preserve')
            with self.assertRaisesRegex(ValueError, 'empty'):
                host_workspace.inspect(request, fresh=True)
            self.assertEqual((root / 'existing').read_text(), 'preserve')
            host_workspace.inspect(request, fresh=False)
            root.chmod(0o777)
            with self.assertRaisesRegex(ValueError, 'ownership|permission'):
                host_workspace.inspect(request, fresh=False)

    def test_create_uses_only_fresh_owner_root_and_native_acl_commands(self):
        """Fresh directory creation is not permission repair or adoption."""
        with workspace() as (root, alias, request):
            with patch.object(host_workspace.subprocess, 'run') as run:
                host_workspace.create(request)
            self.assertTrue((root / '.continuum/images').is_dir())
            self.assertEqual((root / '.continuum/tmp').stat().st_mode & 0o777, 0o700)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0][-2:], [
                str(alias / '.continuum'), str(alias / '.continuum/images'),
            ])
            self.assertEqual(run.call_args_list[0].args[0][:2], ['setfacl', '-k'])
            with self.assertRaisesRegex(ValueError, 'empty'):
                host_workspace.create(request)

    def _cache_fixture(self, root, request, *, backing=None, pinned=True):
        """Use the actual workspace layout and stub only owner-native probes."""
        source = 'ubuntu2204-20261020.qcow2' if pinned else 'ubuntu2004.qcow2'
        base = 'base0_operator'
        path = root / '.continuum'
        path.mkdir()
        path.chmod(0o710)
        images = path / 'images'
        images.mkdir()
        images.chmod(0o755)
        names = [source, f'.{source}_resized']
        if pinned:
            names.append(f'{source}.source.json')
        if backing is not None:
            names.extend((f'{base}.qcow2', f'{base}.meta.json'))
        for name in names:
            (images / name).touch(mode=0o600)

        def native(argv, **_kwargs):
            target = Path(argv[-1])
            if argv[0] == 'getfacl':
                if target.name == '.continuum':
                    entries = service_acl(request['libvirt_uid'])
                elif target.name == 'images':
                    entries = ('user::rwx', 'group::r-x', 'other::r-x')
                else:
                    entries = ('user::rwx', 'group::---', 'other::---')
                return SimpleNamespace(stdout='\n'.join(entries))
            self.assertEqual(argv[:-1], ['qemu-img', 'info', '--output=json', '-f', 'qcow2'])
            info = {'format': 'qcow2', 'format-specific': {'data': {}}}
            if target.name == f'{base}.qcow2':
                info.update({'backing-filename': backing, 'backing-filename-format': 'qcow2'})
            return SimpleNamespace(stdout=json.dumps(info))

        return images, {**request, 'cache': [source, pinned, [base]]}, native

    def test_prepared_source_and_base_are_reused_through_owner_alias(self):
        for relative in (True, False):
            with self.subTest(relative=relative), workspace() as (root, _alias, request):
                name = 'ubuntu2204-20261020.qcow2'
                backing = name if relative else str(root / '.continuum/images' / name)
                images, request, native = self._cache_fixture(root, request, backing=backing)
                identities = {p.name: p.stat().st_ino for p in images.iterdir()}
                with patch.object(host_workspace.subprocess, 'run', side_effect=native):
                    host_workspace.inspect(request, fresh=True)
                    host_workspace.create(request)
                    host_workspace.inspect(request, fresh=True)
                self.assertEqual((images.parent / 'tmp').stat().st_mode & 0o777, 0o700)
                self.assertEqual(identities, {p.name: p.stat().st_ino for p in images.iterdir()})

    def test_fresh_cache_admission_preserves_existing_experiment_lock(self):
        """A retained experiment cannot supply a fresh workspace, even beside a valid cache."""
        with workspace() as (root, _alias, request):
            images, request, native = self._cache_fixture(root, request)
            lock = images.parent / 'experiment_lock.json'
            lock.write_bytes(b'preserve')
            with patch.object(host_workspace.subprocess, 'run', side_effect=native):
                with self.assertRaisesRegex(ValueError, 'only an image cache'):
                    host_workspace.create(request)
            self.assertEqual(lock.read_bytes(), b'preserve')
            self.assertFalse((images.parent / 'tmp').exists())

    def test_focal_source_only_uses_legacy_file_and_resize_marker(self):
        with workspace() as (root, _alias, request):
            _images, request, native = self._cache_fixture(root, request, pinned=False)
            with patch.object(host_workspace.subprocess, 'run', side_effect=native):
                host_workspace.inspect(request, fresh=True)

    def test_cache_rejects_external_backing_without_creating_temporary_directory(self):
        for backing in ('/other/ubuntu2204-20261020.qcow2', '../ubuntu2204-20261020.qcow2',
                        'ubuntu2004.qcow2'):
            with self.subTest(backing=backing), workspace() as (root, _alias, request):
                images, request, native = self._cache_fixture(root, request, backing=backing)
                with patch.object(host_workspace.subprocess, 'run', side_effect=native):
                    with self.assertRaisesRegex(ValueError, 'unexpected backing'):
                        host_workspace.create(request)
                self.assertFalse((images.parent / 'tmp').exists())

    def test_partial_foreign_or_multiply_linked_cache_fails_before_creation(self):
        for defect in ('orphan', 'overlay', 'wrong-slot', 'hard-link', 'symlink', 'foreign-acl'):
            with self.subTest(defect=defect), workspace() as (root, _alias, request):
                images, request, native = self._cache_fixture(root, request)
                source = images / request['cache'][0]
                if defect == 'orphan':
                    (images / 'base0_operator.meta.json').touch()
                elif defect == 'overlay':
                    (images / 'cloud0_operator.qcow2').touch()
                elif defect == 'wrong-slot':
                    (images / 'base1_operator.qcow2').touch()
                    (images / 'base1_operator.meta.json').touch()
                elif defect == 'hard-link':
                    os.link(source, root.parent / 'another-link')
                elif defect == 'symlink':
                    source.rename(root.parent / 'outside-source')
                    source.symlink_to(root.parent / 'outside-source')
                else:
                    native = lambda *_args, **_kwargs: SimpleNamespace(stdout='user::rwx')
                with patch.object(host_workspace.subprocess, 'run', side_effect=native):
                    with self.assertRaisesRegex(ValueError, 'cache'):
                        host_workspace.create(request)
                self.assertFalse((images.parent / 'tmp').exists())

    def test_account_guard_has_same_private_file_policy_and_exclusion(self):
        """Normal completion releases the exact lock; unsafe existing files fail."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with host_workspace.account_guard(home):
                with self.assertRaisesRegex(RuntimeError, 'active QEMU run'):
                    with host_workspace.account_guard(home):
                        self.fail('second lock acquired')
            with host_workspace.account_guard(home):
                pass
            lock = home / '.continuum-qemu-account.lock'
            lock.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, 'guard file'):
                with host_workspace.account_guard(home):
                    self.fail('unsafe file accepted')
