"""Inert device commands and real private files for the owned guest thin pool."""

# pylint: disable=missing-function-docstring

import importlib.util
import copy
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT/'roles/resource_manager/kata_containers/files/devmapper.py'
GUEST = 'a0000000-0000-0000-0000-000000000001'
OWNER = 'software.module:kata'


def helper():
    """Load the exact file copied to the guest, without executing its entry point."""
    spec = importlib.util.spec_from_file_location('guest_devmapper', HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class KataDevmapperTests(unittest.TestCase):  # pylint: disable=too-many-public-methods
    """No real loop, device-mapper, service or privileged operation is performed."""

    def setUp(self):
        self.module = helper()
        temporary = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.module.BASE = self.root/'pool'
        self.module.LOCK = self.root/'pool.lock'
        self.module.SYS_DEV_BLOCK = self.root/'sys-dev-block'
        self.loops, self.calls = {}, []
        self.backing_overrides = {}
        self.generation = 0
        self.pool_uuid, self.table = None, None
        self.pool, self.expected_uuid = self.module.identity(OWNER, GUEST)
        self.status = (f'0 {self.module.DATA_BYTES//512} thin-pool 0 4/1000 1/327680 - rw '
                       'discard_passdown queue_if_no_space -')
        actual_lstat = Path.lstat
        def lstat(path, *args, **kwargs):
            if str(path).startswith('/dev/loop'):
                return SimpleNamespace(st_mode=stat.S_IFBLK | 0o600,
                    st_rdev=os.makedev(7, int(path.name.removeprefix('loop'))))
            return actual_lstat(path, *args, **kwargs)
        self.enterContext(patch.object(Path, 'lstat', lstat))
        self.enterContext(patch.object(self.module, 'command', side_effect=self.command))

    def command(self, arguments):  # pylint: disable=too-many-return-statements
        """Simulate only the exact finite native commands and their retained identities."""
        self.calls.append(arguments)
        if arguments[:2] == ['modprobe', 'dm_thin_pool']:
            return ''
        if arguments[:2] == ['dmsetup', 'targets']:
            return 'thin-pool v1.23.0\n'
        if arguments[:2] == ['dmsetup', 'info']:
            return '' if self.pool_uuid is None else self.pool+'|'+self.pool_uuid+'\n'
        if arguments[:2] == ['losetup', '--list']:
            return json.dumps({'loopdevices': [{'name': device, 'back-file': path,
                'offset': 0, 'sizelimit': 0, 'back-ino': Path(path).stat().st_ino,
                'back-maj:min': f'{os.major(Path(path).stat().st_dev)}:'
                               f'{os.minor(Path(path).stat().st_dev)}',
                **self.backing_overrides} for device, path in self.loops.items()]})
        if arguments[:2] == ['losetup', '--find']:
            device = '/dev/loop'+str(self.generation+len(self.loops))
            self.loops[device] = arguments[-1]
            (self.module.SYS_DEV_BLOCK/('7:'+device.removeprefix('/dev/loop'))/'holders').mkdir(
                parents=True)
            return device+'\n'
        if arguments[0] == 'blockdev':
            return str(Path(self.loops[arguments[-1]]).stat().st_size)+'\n'
        if arguments[:2] == ['dmsetup', 'create']:
            self.assertIsNone(self.pool_uuid)
            self.pool_uuid = arguments[arguments.index('--uuid')+1]
            self.table = arguments[-1]
            for device in self.loops:
                self.holder(device, self.pool, self.pool_uuid)
            return ''
        if arguments[:2] == ['dmsetup', 'table']:
            return self.table+' 0\n'
        if arguments[:2] == ['dmsetup', 'status']:
            return self.status+'\n'
        raise AssertionError(arguments)

    def holder(self, device, name, pool_uuid):
        path = self.module.SYS_DEV_BLOCK/('7:'+device.removeprefix('/dev/loop'))/'holders'/'dm-0'
        (path/'dm').mkdir(parents=True, exist_ok=True)
        (path/'dm'/'name').write_text(name+'\n')
        (path/'dm'/'uuid').write_text(pool_uuid+'\n')
        (path/'dev').write_text('253:0\n')

    def ensure(self):
        return self.module.observe(OWNER, GUEST, create=True)

    def test_sparse_shapes_retries_and_reboot_rebind_without_reinitialization(self):
        first = self.ensure()
        root = self.module.BASE/GUEST
        before = (root/'owner.json').read_bytes()
        with (root/'data').open('r+b') as stream:
            stream.write(b'preserve existing thin data')
        again = self.ensure()
        self.assertEqual(first['receipt'], again['receipt'])
        self.assertEqual(sum(args[:2] == ['dmsetup', 'create'] for args in self.calls), 1)
        self.assertEqual((root/'owner.json').read_bytes(), before)
        self.assertLess(sum(again['physical']['backing_allocated_bytes'].values()),
                        self.module.DATA_BYTES+self.module.META_BYTES)
        self.loops.clear()
        self.pool_uuid, self.table, self.generation = None, None, 100
        reboot = self.ensure()
        self.assertEqual(reboot['receipt'], first['receipt'])
        self.assertNotEqual(reboot['loops']['data']['device'], first['loops']['data']['device'])
        with (root/'data').open('rb') as stream:
            self.assertEqual(stream.read(27), b'preserve existing thin data')
        self.assertEqual((root/'owner.json').read_bytes(), before)

    def test_foreign_uuid_refuses_before_any_backing_or_loop_creation(self):
        self.pool_uuid = 'foreign'
        with self.assertRaisesRegex(ValueError, 'foreign thin pool'):
            self.ensure()
        self.assertFalse(self.module.BASE.exists())
        self.assertFalse(self.loops)

    def test_native_empty_device_inventory_is_not_a_foreign_pool(self):
        with patch.object(self.module, 'command', return_value='No devices found\n'):
            self.assertEqual(self.module.pool_inventory(self.pool, self.expected_uuid), [])
        with patch.object(self.module, 'command', return_value='No devices found\nforeign|id\n'):
            with self.assertRaisesRegex(ValueError, 'inventory shape'):
                self.module.pool_inventory(self.pool, self.expected_uuid)

    def test_same_path_and_size_cannot_admit_wrong_kernel_backing_inode_or_device(self):
        self.ensure()
        for changed in ({'back-ino': 999999999}, {'back-maj:min': '99:99'}):
            self.backing_overrides = changed
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'backing'):
                self.ensure()
        self.assertEqual(sum(args[:2] == ['dmsetup', 'create'] for args in self.calls), 1)

    def test_pinned_producer_device_padding_preserves_numeric_identity_and_raw_field(self):
        self.ensure()
        device = (self.module.BASE/GUEST/'data').stat().st_dev
        padded = f'{os.major(device):8d}:{os.minor(device):<3d}'
        self.backing_overrides = {'back-maj:min': padded}
        result = self.ensure()
        self.assertEqual(result['loops']['data']['backing_device'],
                         f'{os.major(device)}:{os.minor(device)}')
        self.assertEqual(result['loops']['data']['backing_device_raw'], padded)
        for invalid in ('     99:99  ', '\t0:0', '0:0\n', '0 :0', '0:+0',
                        '        0:0', '0:0   ', '99999999999:0', None):
            self.backing_overrides = {'back-maj:min': invalid}
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'backing'):
                self.ensure()

    def test_foreign_kernel_holder_refuses_missing_pool_activation_or_live_pool_adoption(self):
        self.ensure()
        for device in self.loops:
            self.holder(device, 'foreign-pool', 'FOREIGN-UUID')
        for selected in (self.expected_uuid, None):
            self.pool_uuid = selected
            with self.subTest(selected=selected), self.assertRaisesRegex(ValueError, 'holder'):
                self.ensure()
        self.assertEqual(sum(args[:2] == ['dmsetup', 'create'] for args in self.calls), 1)

    def test_holder_rechecked_immediately_before_create_and_before_final_authority(self):
        original = self.module.pool_holders
        calls = []

        def changing_holders(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                for device in self.loops:
                    self.holder(device, 'foreign-pool', 'FOREIGN-UUID')
            return original(*args, **kwargs)

        with patch.object(self.module, 'pool_holders', side_effect=changing_holders):
            with self.assertRaisesRegex(ValueError, 'holder'):
                self.ensure()
        self.assertFalse(any(args[:2] == ['dmsetup', 'create'] for args in self.calls))
        for device in self.loops:
            path = self.module.SYS_DEV_BLOCK/('7:'+device.removeprefix('/dev/loop'))/'holders'
            for entry in (path/'dm-0'/'dm').iterdir():
                entry.unlink()
            (path/'dm-0'/'dm').rmdir()
            (path/'dm-0'/'dev').unlink()
            (path/'dm-0').rmdir()
        calls.clear()

        def final_foreign_holder(*args, **kwargs):
            calls.append(None)
            if len(calls) == 3:
                for device in self.loops:
                    self.holder(device, 'foreign-pool', 'FOREIGN-UUID')
            return original(*args, **kwargs)

        with patch.object(self.module, 'pool_holders', side_effect=final_foreign_holder):
            with self.assertRaisesRegex(ValueError, 'holder'):
                self.ensure()
        self.assertEqual(sum(args[:2] == ['dmsetup', 'create'] for args in self.calls), 1)

    def test_kernel_backing_rechecked_after_pool_creation(self):
        original = self.command

        def changed_backing(arguments):
            output = original(arguments)
            if arguments[:2] == ['dmsetup', 'create']:
                self.backing_overrides = {'back-ino': 999999999}
            return output

        with patch.object(self.module, 'command', side_effect=changed_backing):
            with self.assertRaisesRegex(ValueError, 'backing'):
                self.ensure()
        self.assertEqual(sum(args[:2] == ['dmsetup', 'create'] for args in self.calls), 1)

    def test_pool_uuid_alone_never_adopts_missing_file_ownership(self):
        self.pool_uuid = self.expected_uuid
        with self.assertRaises(FileNotFoundError):
            self.ensure()
        self.assertFalse(self.module.BASE.exists())
        self.assertFalse(self.loops)

    def test_unknown_partial_state_is_never_reinitialized(self):
        root = self.module.BASE/GUEST
        self.module.BASE.mkdir(mode=0o700)
        root.mkdir(mode=0o700)
        (root/'data').write_bytes(b'foreign partial data')
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.ensure()
        self.assertEqual((root/'data').read_bytes(), b'foreign partial data')
        self.assertFalse((root/'meta').exists())

    def test_changed_inode_symlink_and_receipt_owner_refuse_without_wiping(self):
        self.ensure()
        root = self.module.BASE/GUEST
        record = json.loads((root/'owner.json').read_bytes())
        record['owner'] = 'software.module:foreign'
        (root/'owner.json').write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'receipt'):
            self.ensure()
        (root/'meta').unlink()
        (root/'meta').symlink_to(root/'data')
        with self.assertRaisesRegex(ValueError, 'unsafe owned file'):
            self.ensure()

    def test_foreign_table_and_ambiguous_loop_have_no_recreate_path(self):
        self.ensure()
        table = self.table
        self.table = table.replace('7:0', '7:999')
        with self.assertRaisesRegex(ValueError, 'table'):
            self.ensure()
        self.table = table
        self.loops['/dev/loop99'] = str(self.module.BASE/GUEST/'data')
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.ensure()
        self.assertEqual(sum(args[:2] == ['dmsetup', 'create'] for args in self.calls), 1)

    def test_inspection_never_restores_missing_mappings_and_health_is_strict(self):
        self.ensure()
        self.status = self.status.replace(' rw ', ' ro ')
        with self.assertRaisesRegex(ValueError, 'healthy'):
            self.module.observe(OWNER, GUEST)
        self.loops.clear()
        count = len(self.calls)
        with self.assertRaisesRegex(ValueError, 'missing'):
            self.module.observe(OWNER, GUEST)
        self.assertFalse(any(args[:2] == ['losetup', '--find'] for args in self.calls[count:]))

    def test_pool_lock_serializes_restore_and_inspection(self):
        with self.module.serialized():
            with self.assertRaises(BlockingIOError):
                with self.module.serialized():
                    self.fail('second pool lock was admitted')

    def test_helper_entry_refuses_nonroot_before_any_tool(self):
        with patch.object(self.module.os, 'geteuid', return_value=1000), \
                patch('sys.argv', ['helper', 'ensure', '--owner', OWNER, '--guest-uuid', GUEST]), \
                patch('builtins.print'):
            self.assertEqual(self.module.main(), 1)
        self.assertFalse(self.calls)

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

    def test_boot_unit_requires_ordering_and_revalidates_each_containerd_start(self):
        tasks = yaml.safe_load((ROOT/'roles/resource_manager/kata_containers/tasks/devmapper.yml')
                               .read_bytes())
        values = tasks[0]['ansible.builtin.set_fact']
        self.assertIn('Before=containerd.service', values['rm_kata_containers_pool_unit'])
        dropin = values['rm_kata_containers_pool_dropin']
        self.assertIn('Requires=continuum-kata-devmapper.service', dropin)
        self.assertIn('After=continuum-kata-devmapper.service', dropin)
        self.assertIn('ExecStartPre=/usr/bin/python3', dropin)
        self.assertNotRegex(dropin, r'\bdmsetup\b.*\bremove\b')


if __name__ == '__main__':
    unittest.main()
