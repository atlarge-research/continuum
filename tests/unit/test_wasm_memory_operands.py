"""Check the Linux fields used by the stock R12 memory reader."""

import unittest
from unittest.mock import patch

from modules.benchmarks.wasm_memory import memory_operands


class MemoryOperandTests(unittest.TestCase):
    """Keep the original units and reject ambiguous measurements."""

    def setUp(self):
        self.sample = {
            'free_raw': 'total used free shared buff/cache available\nMem: 100 40 30 1 30 55\n',
            'free_memory_bytes': 30,
            'meminfo_raw': 'MemTotal: 98 kB\nMemFree: 29 kB\nMemAvailable: 54 kB\n'}

    def test_linux_units_and_fields(self):
        """Keep free bytes separate from the original kB readings."""
        result = memory_operands.linux_memory(self.sample)
        self.assertEqual(result['free_bytes'],
                         {'total': 100, 'free': 30, 'used': 40, 'available': 55})
        self.assertEqual(result['meminfo_original']['MemAvailable'], {'text': '54', 'unit': 'kB'})

    def test_free_field_order_and_meminfo_ambiguity_hold(self):
        """Only report fields from a known Linux layout."""
        reordered = self.sample['free_raw'].replace('total used', 'used total')
        with patch.dict(self.sample, free_raw=reordered):
            with self.assertRaisesRegex(ValueError, 'free'):
                memory_operands.linux_memory(self.sample)
        with patch.dict(self.sample, free_memory_bytes=29):
            with self.assertRaisesRegex(ValueError, 'free'):
                memory_operands.linux_memory(self.sample)
        with patch.dict(self.sample, meminfo_raw=self.sample['meminfo_raw']+'MemTotal: 1 kB\n'):
            with self.assertRaisesRegex(ValueError, 'meminfo'):
                memory_operands.linux_memory(self.sample)
