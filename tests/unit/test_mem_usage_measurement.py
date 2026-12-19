"""Check the worker free-memory windows independently of workload orchestration."""

import unittest

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.mem_usage import measurement


BOOT = '987243c5-cef0-4777-a95e-70dee63a42de'


def memory_record(start, free_kib, total=64*1024**2):
    """Produce a complete worker window with separately timed reads."""
    samples = []
    for index in range(11):
        target = start+(10+index)*10**9
        free = free_kib+index
        meminfo = (f'MemTotal:       {total} kB\nMemFree:        {free} kB\n'
                   'MemAvailable:   40000000 kB\n')
        samples.append({'before_ns': target, 'after_ns': target+10_000, 'meminfo': meminfo})
    return {'boot_id': BOOT, 'end_boot_id': BOOT, 'start_ns': start, 'samples': samples}


class MemoryWindowTests(unittest.TestCase):
    """Reject incomplete, incomparable or wrongly timed samples."""

    def setUp(self):
        self.before = memory_record(10**9, 30000000)
        self.after = memory_record(50*10**9, 30000000-1024000)

    def estimate(self, count=100):
        """Pass both windows in their captured form."""
        return measurement.footprint(canonical_json(self.before), canonical_json(self.after),
                                     boot_id=BOOT, ready_pods=count)

    def test_equally_weighted_free_kib_per_observed_pod(self):
        """A single nonterminal sample changes the result even with identical MemAvailable."""
        self.assertEqual(self.estimate()['mib_per_pod'], 10)
        sample = self.after['samples'][4]
        sample['meminfo'] = sample['meminfo'].replace('28976004', '27849604')
        result = self.estimate()
        self.assertEqual(result['mib_per_pod'], 11)
        self.assertEqual(result['loaded']['free_kib'][4], 27849604)
        self.assertEqual(result['baseline']['free_kib'], list(range(30000000, 30000011)))

    def test_signed_changes_survive(self):
        """Preserve zero and negative decreases for diagnosis."""
        self.after = memory_record(50*10**9, 30000000)
        self.assertEqual(self.estimate()['mib_per_pod'], 0)
        self.after = memory_record(50*10**9, 30102400)
        self.assertEqual(self.estimate()['mib_per_pod'], -1)

    def test_only_the_full_count_is_comparable(self):
        """The published denominator cannot repair partial occupancy."""
        for count in (0, 50, 99, 101, 100.0, True):
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.estimate(count)

    def test_worker_boot_total_and_order(self):
        """The worker and memory size must stay fixed from baseline through load."""
        for key in ('boot_id', 'end_boot_id'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                record = {**self.after, key: '17b2db6c-692d-45cd-afc4-03532127ceaa'}
                measurement.window(canonical_json(record), BOOT)
        for start, total in ((21*10**9, 64), (50*10**9, 63), (0, 64)):
            with self.subTest(start=start, total=total), self.assertRaises(ValueError):
                self.after = memory_record(start, 30000000, total*1024**2)
                self.estimate()

    def test_no_missing_extra_or_repeated_sample(self):
        """Each target needs one independently timed read."""
        samples = self.after['samples']
        for changed in (samples[1:], samples+[samples[-1]], [samples[0], *samples[:-1]]):
            with self.subTest(count=len(changed)), self.assertRaises(ValueError):
                self.after['samples'] = changed
                self.estimate()

    def test_absolute_targets_and_read_brackets(self):
        """Bound each read including its completion on the worker clock."""
        target = 65*10**9
        for start, end in ((target-1, target+1), (target, target), (target+1, target),
                           (target, target+250_000_001), (float(target), target+1),
                           (True, target+1)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.after['samples'][5].update(before_ns=start, after_ns=end)
                self.estimate()
        self.after['samples'][5].update(before_ns=target, after_ns=target+250_000_000)
        self.assertEqual(self.estimate()['mib_per_pod'], 10)

    def test_unambiguous_kernel_values(self):
        """Ignore other fields and reject duplicate or impossible memory readings."""
        sample = self.before['samples'][6]
        valid = sample['meminfo']
        for text in (valid+'MemFree: 1 MB\n', valid+'MemTotal: 0 kB\n',
                     valid.replace('MemFree:', 'Buffers:'), valid.replace(' kB', ' MB'),
                     valid.replace('30000006', '-5'), valid.replace('30000006', '99999999'),
                     valid.replace(str(64*1024**2), str(63*1024**2))):
            with self.subTest(text=text), self.assertRaises(ValueError):
                sample['meminfo'] = text
                self.estimate()

    def test_malformed_or_oversized_raw_stream(self):
        """Use the same bounded strict JSON reader for both windows."""
        raw = canonical_json(self.before)
        for changed in (b'{"samples":[],'+raw[1:], raw+b'x', raw+b' '*131072, b''):
            with self.subTest(length=len(changed)), self.assertRaises(ValueError):
                measurement.window(changed, BOOT)
