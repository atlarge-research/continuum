"""Independent guest Python work overlaps without losing ordered failure evidence."""

from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from modules import pilot_execution as pilot


class WorkloadPythonParallelTests(unittest.TestCase):
    """Synchronize actual callbacks rather than assuming executor submission overlaps."""

    def deployment(self, count):
        """Use exact independent guest targets and one shared read-only trust binding."""
        return SimpleNamespace(bindings=tuple(SimpleNamespace(
            vm_id=index, name=f'endpoint{index}_operator', ip=f'192.0.2.{index}')
            for index in range(1, count + 1)), guest_release='22.04',
            ssh_key=Path('/private/key'), known_hosts=Path('/private/pins'))

    def test_distinct_guests_overlap_with_exact_target_and_trust(self):
        """Two real callbacks must enter before either can finish."""
        deployment = self.deployment(2)
        barrier, calls, lock = Barrier(2, timeout=3), [], Lock()
        def install(bundle, target, directory, _progress, **options):
            with lock:
                calls.append((bundle, target, directory, options))
            barrier.wait()
            return target.ip
        with patch.object(pilot, '_python_installation', side_effect=install):
            result = pilot._workload_python('bundle', deployment, Path('/invocation'),
                                             pilot._Progress(), verify_only=True)
        self.assertEqual(result, {1: '192.0.2.1', 2: '192.0.2.2'})
        for bundle, target, directory, options in calls:
            self.assertEqual(bundle, 'bundle')
            self.assertEqual(target.guest_release, '22.04')
            self.assertEqual(directory, Path('/invocation'))
            self.assertIs(options['ssh_key'], deployment.ssh_key)
            self.assertIs(options['known_hosts'], deployment.known_hosts)
            self.assertTrue(options['verify_only'])
            self.assertEqual(options['binding'].ip, target.ip)

    def test_all_failures_are_drained_and_uncertainty_merges_in_selection_order(self):
        """Completion order cannot replace the primary or omit another started failure."""
        deployment = self.deployment(2)
        barrier, finished, lock = Barrier(2, timeout=3), [], Lock()
        first, second = RuntimeError('first selected guest'), RuntimeError('second selected guest')
        progress = pilot._Progress(uncertain_resources=['preexisting'])
        def install(_bundle, target, _directory, guest_progress, **_options):
            barrier.wait()
            guest_progress.uncertain_resources.append(target.ip)
            with lock:
                finished.append(target.ip)
            raise first if target.ip.endswith('.1') else second
        with patch.object(pilot, '_python_installation', side_effect=install), \
             self.assertRaisesRegex(RuntimeError, 'first selected guest') as raised:
            pilot._workload_python(None, deployment, Path('/invocation'), progress)
        self.assertIs(raised.exception, first)
        self.assertIn('second selected guest', '\n'.join(first.__notes__))
        self.assertEqual(set(finished), {'192.0.2.1', '192.0.2.2'})
        self.assertEqual(progress.uncertain_resources, ['preexisting', '192.0.2.1', '192.0.2.2'])

    def test_at_most_four_callbacks_and_no_pool_for_empty_or_single_guest(self):
        """Queued guests are bounded, and the caller joins all started work."""
        release, entered, done, lock = Event(), Event(), Event(), Lock()
        active, peak, started, failures = 0, 0, [], []
        def install(_bundle, target, _directory, _progress, **_options):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                started.append(target.ip)
                if len(started) == 4:
                    entered.set()
            if not release.wait(5):
                raise RuntimeError('test did not release guest callback')
            with lock:
                active -= 1
            return target.ip
        def execute():
            try:
                pilot._workload_python(None, self.deployment(6), Path('/invocation'),
                                       pilot._Progress())
            except BaseException as error:
                failures.append(error)
            finally:
                done.set()
        with patch.object(pilot, '_python_installation', side_effect=install):
            thread = Thread(target=execute)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(len(started), 4)
            finally:
                release.set()
                thread.join(6)
        self.assertTrue(done.is_set())
        self.assertEqual(failures, [])
        self.assertEqual(peak, 4)
        self.assertEqual(len(started), 6)
        direct = Mock(return_value='proof')
        with patch.object(pilot, '_python_installation', direct), patch.object(
                pilot, 'ThreadPoolExecutor', side_effect=AssertionError('unneeded pool')):
            self.assertEqual(pilot._workload_python(None, self.deployment(0),
                Path('/invocation'), pilot._Progress()), {})
            self.assertEqual(pilot._workload_python(None, self.deployment(1),
                Path('/invocation'), pilot._Progress()), {1: 'proof'})
        direct.assert_called_once()
