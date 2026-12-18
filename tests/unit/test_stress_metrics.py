"""Fresh PodMetrics windows can end within the same API timestamp second."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks.stress.cpu import cpu_observation
from tests.unit.test_stress_runtime import UID, metric, pod_reply, run_fixture


CREATED = '2026-12-18T08:48:43.305067072+01:00'
FIRST = '13.154932992s'
SECOND = '13.243932992s'


def reading(name, window, cpu):
    """Match the two raw windows from the failed two-worker pilot."""
    row = metric(name, pod=True, timestamp='2026-12-18T07:48:56Z', window=window)
    del row['usage']
    row['containers'][0]['usage'] = {'cpu': cpu, 'memory': '4552Ki'}
    return row


class FreshWindowTests(unittest.TestCase):
    """Exercise the sampling path with a real CRI origin and a single bound container."""

    def setUp(self):
        directory = self.enterContext(
            tempfile.TemporaryDirectory())  # pylint: disable=consider-using-with
        self.run_state = run_fixture(Path(directory))
        self.run_state.uid = UID
        self.pod = pod_reply(self.run_state, 0)
        self.name = self.pod['metadata']['name']
        self.uid = self.pod['metadata']['uid']
        self.binding = {'container_id': f'{10:064x}', 'created_at': CREATED}
        self.run_state.cri[self.uid] = self.binding
        self.first = reading(self.name, FIRST, '431706721n')
        self.second = reading(self.name, SECOND, '431640510n')

    def observe(self, row, *, duplicate_window=False):
        """Keep both API checks and the producer's persisted records."""
        run = self.run_state
        responses = [json.dumps({'items': [value]}) for value in (metric('worker'), row)]
        if duplicate_window:
            responses[1] = responses[1].replace('"window":', f'"window":"{FIRST}","window":')
        counters = {'worker': {'owner_before_ns': 10**20}}
        with (patch.object(run, 'pods', return_value=[self.pod]) as pods,
              patch.object(run, 'kube', side_effect=responses),
              patch.object(run, '_worker_cpu', return_value=counters)):
            run.sample('running')
        self.assertEqual(pods.call_count, 2)
        path = run.directory/run.artifacts[f'cpu-{len(run.samples)}.json']
        return json.loads(path.read_bytes())['records'][self.name]

    def test_equal_second_preserves_both_windows_and_respective_repeats(self):
        """Both advancing windows survive, with their repeats marked as duplicates."""
        for row in (self.first, self.second):
            saved = self.observe(row)
            self.assertEqual(saved['raw'], row)
            self.assertFalse(saved['duplicate'])
            self.assertEqual(saved.get('same_second_window_delta_ns'),
                             89_000_000 if row is self.second else None)
            repeated = deepcopy(row)
            repeated['metadata']['creationTimestamp'] = '2026-12-18T07:49:13Z'
            duplicate = self.observe(repeated)
            self.assertTrue(duplicate['duplicate'])
            self.assertNotIn('same_second_window_delta_ns', duplicate)
        self.assertFalse(any(s['gaps'] or s['clock_qualified'] or s['continuous_coverage']
                             for s in self.run_state.samples))
        with self.assertRaises(ValueError):
            self.observe(self.first)

    def test_changed_value_requires_an_advancing_window_and_unchanged_identity(self):
        """Reject conflicting usage, altered metadata and an unverified origin."""
        self.observe(self.first)
        for target, updates in (
                (self.second, {'window': FIRST}),
                (self.second, {'window': '13.243932993s'}),
                (self.second, {'window': '13.943932992s'}),
                (self.second, {'window': '15s'}),
                (self.second, {'timestamp': '2026-12-18T07:48:56.000Z'}),
                (self.second['metadata'], {'uid': 'foreign'}),
                (self.second['metadata'], {'extra': 'unrelated'}),
                (self.second['containers'][0]['usage'], {'memory': '-1'}),
                (self.second['containers'][0]['usage'], {'unexpected': '1'}),
                (self.binding, {'created_at': '2026-12-18T08:48:43.309067072+01:00'}),
                (self.binding, {'container_id': 'a'*64}),
                (self.pod['metadata'], {'uid': 'different'})):
            with self.subTest(updates=updates), patch.dict(target, updates), \
                    self.assertRaises(ValueError):
                self.observe(self.second)
        self.assertEqual(len(self.run_state.samples), 1)

    def test_cumulative_usage_cannot_decrease_across_two_initial_windows(self):
        """A rate can fall slightly as the window grows, but its cumulative counter cannot."""
        self.observe(self.first)
        usage = self.second['containers'][0]['usage']
        usage['cpu'] = '300m'
        with self.assertRaises(ValueError):
            self.observe(self.second)
        usage['cpu'] = '1'
        with self.assertRaises(ValueError):
            self.observe(self.second)
        usage['cpu'] = '430m'
        self.assertFalse(self.observe(self.second)['duplicate'])

    def test_reconfirmation_requires_an_unambiguous_container(self):
        """A conflicting container ID cannot be hidden behind the final matching ID."""
        self.observe(self.first)
        single = json.dumps({'items': [self.pod]})
        conflicting = single.replace('"containerID":', '"containerID":"foreign","containerID":')
        replies = [single, json.dumps({'items': [metric('worker')]}),
                   json.dumps({'items': [self.second]}), conflicting]
        counters = {'worker': {'owner_before_ns': 10**20}}
        with (patch.object(self.run_state, 'kube', side_effect=replies),
              patch.object(self.run_state, '_worker_cpu', return_value=counters),
              self.assertRaisesRegex(ValueError, 'duplicate JSON key')):
            self.run_state.sample('running')
        self.assertEqual(len(self.run_state.samples), 1)

    def test_response_must_identify_a_single_window(self):
        """A last-key-wins decoder would accept the second of two conflicting windows."""
        self.observe(self.first)
        with self.assertRaises(ValueError):
            self.observe(self.second, duplicate_window=True)

    def test_duplicate_requires_the_same_container(self):
        """An otherwise identical API record carries no native container ID."""
        self.observe(self.first)
        self.binding['container_id'] = 'a'*64
        with self.assertRaises(ValueError):
            self.observe(self.first)

    def test_mutation_cannot_rewrite_the_reference_scrape(self):
        """Reusing a mutable API response cannot turn a changed value into a duplicate."""
        previous = {}
        args = ({'worker': metric('worker')}, {'items': [self.first]}, {self.name: self.uid},
                previous)
        labels = self.first['metadata']['labels']
        saved = cpu_observation(*args, labels=labels)['records'][self.name]['raw']
        self.first['containers'][0]['usage']['cpu'] = '999n'
        self.assertEqual(saved['containers'][0]['usage']['cpu'], '431706721n')
        saved['containers'][0]['usage']['cpu'] = '999n'
        with self.assertRaises(ValueError):
            cpu_observation(*args, labels=labels)

    def test_cannot_retroactively_bind_an_earlier_observation(self):
        """Missing initial identity cannot be filled in by a later observation."""
        with patch.dict(self.run_state.cri, clear=True):
            self.observe(self.first)
        with self.assertRaises(ValueError):
            self.observe(self.second)

    def test_both_endpoints_must_match_the_fresh_container_model(self):
        """The CRI startedAt value would put these endpoints off the millisecond grid."""
        self.binding['created_at'] = '2026-12-18T08:48:43.43566424+01:00'
        self.observe(self.first)
        with self.assertRaises(ValueError):
            self.observe(self.second)
