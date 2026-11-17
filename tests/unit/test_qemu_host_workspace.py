"""Owner-local workspace checks and account locks without remote provisioning."""

from contextlib import contextmanager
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
        with workspace() as (root, _alias, request):
            with patch.object(host_workspace.subprocess, 'run') as run:
                host_workspace.create(request)
            self.assertTrue((root / '.continuum/images').is_dir())
            self.assertEqual((root / '.continuum/tmp').stat().st_mode & 0o777, 0o700)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[0][:2], ['setfacl', '-k'])
            with self.assertRaisesRegex(ValueError, 'empty'):
                host_workspace.create(request)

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
