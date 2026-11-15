"""Bound parallel base installers while preserving complete owner cleanup authority."""

from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from infrastructure.qemu import qemu


class QemuBaseParallelTests(unittest.TestCase):
    """Only guest-local callbacks overlap; the caller waits for all submitted work."""

    def slots(self, count):
        names = [f'base-{index}' for index in range(count)]
        owner = SimpleNamespace(base_names=names,
                                base_ips=[f'192.0.2.{index + 1}' for index in range(count)])
        recipes = {name: qemu.BaseRecipe(('playbooks/infrastructure/common_base_install.yml',),
                                        {'slot': index}) for index, name in enumerate(names)}
        entries = [(owner, name, name, 'missing') for name in names]
        return {'qemu_base_recipes': recipes}, owner, entries

    def test_distinct_exact_slots_enter_concurrently_after_binding_checks(self):
        config, owner, entries = self.slots(2)
        barrier, lock, calls = Barrier(2, timeout=3), Lock(), []
        def install(actual_owner, name, ip, recipe):
            with lock:
                calls.append((actual_owner, name, ip, recipe))
            barrier.wait()
        with patch.object(qemu, '_verify_base_bindings') as verify:
            qemu._install_canonical_base_recipes(config, entries, install,
                                                 before='baseline', bound=('owned',))
        self.assertEqual({name for _owner, name, _ip, _recipe in calls}, set(owner.base_names))
        for actual_owner, name, ip, recipe in calls:
            self.assertIs(actual_owner, owner)
            self.assertEqual(ip, owner.base_ips[owner.base_names.index(name)])
            self.assertIs(recipe, config['qemu_base_recipes'][name])
        self.assertEqual(verify.call_count, 2)
        for call in verify.call_args_list:
            self.assertEqual(call.args, (config, owner, 'baseline', ('owned',)))

    def test_all_started_callbacks_finish_before_first_selected_failure_escapes(self):
        config, _owner, entries = self.slots(2)
        barrier, completed, lock = Barrier(2, timeout=3), [], Lock()
        first, second = RuntimeError('first selected slot'), RuntimeError('second selected slot')
        def install(_owner, name, _ip, _recipe):
            barrier.wait()
            with lock:
                completed.append(name)
            raise first if name == 'base-0' else second
        with self.assertRaisesRegex(RuntimeError, 'first selected slot') as raised:
            qemu._install_canonical_base_recipes(config, entries, install)
        self.assertEqual(set(completed), {'base-0', 'base-1'})
        self.assertIs(raised.exception, first)
        self.assertIn('second selected slot', '\n'.join(first.__notes__))

    def test_worker_limit_and_direct_empty_or_single_callback_paths(self):
        config, _owner, entries = self.slots(6)
        release, entered, done, lock = Event(), Event(), Event(), Lock()
        active, peak, started, errors = 0, 0, [], []
        def install(_owner, name, _ip, _recipe):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                started.append(name)
                if len(started) == 4:
                    entered.set()
            if not release.wait(5):
                raise RuntimeError('test callback was not released')
            with lock:
                active -= 1
        def execute():
            try:
                qemu._install_canonical_base_recipes(config, entries, install)
            except BaseException as error:
                errors.append(error)
            finally:
                done.set()
        thread = Thread(target=execute)
        thread.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertEqual(len(started), 4)
        finally:
            release.set()
            thread.join(6)
        self.assertTrue(done.is_set())
        self.assertEqual(errors, [])
        self.assertEqual(peak, 4)
        self.assertEqual(set(started), {entry[1] for entry in entries})
        callback = Mock()
        with patch.object(qemu, 'ThreadPoolExecutor', side_effect=AssertionError('unneeded pool')):
            qemu._install_canonical_base_recipes(config, [], callback)
            config['qemu_base_recipes']['base-1'] = qemu.BaseRecipe((), {})
            qemu._install_canonical_base_recipes(config, entries[:2], callback)
        callback.assert_called_once()
        self.assertEqual(callback.call_args.args[1], 'base-0')
