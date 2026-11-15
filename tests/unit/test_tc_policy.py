"""Selected directed-link policy comparison, using exact binary fixtures."""

import base64
from copy import deepcopy
import struct
import ipaddress
import unittest

from infrastructure.directed_links import plan_static_links, render_tc
from modules.infrastructure.qemu import tc_policy
from tests.unit.test_directed_links import _fixture, _network
from tests.unit.test_tc_observation import attribute, htb, record


def native_fixture(commands):
    """Emulate only the generated policy at the guest transport boundary."""
    _, observed, _ = fixture()
    observed['class'], observed['qdisc'] = [], observed['qdisc'][:1]
    filters, qdiscs, tables = [], [{'kind': 'htb', 'root': True, 'handle': '1:',
        'options': {'r2q': 10, 'direct_qlen': 1000, 'direct_packets_stat': 7}}], {}
    encode = lambda raw: base64.b64encode(raw).decode('ascii')
    for argv in commands:
        if argv[2] == 'class':
            text = argv[argv.index('classid') + 1]
            handle = 0x10000 | int(text.split(':')[1], 16)
            rate = int(float(argv[-1][:-4]) * 125000)
            leaf = next((int(row[row.index('handle') + 1][:-1], 16) << 16
                         for row in commands if 'netem' in row
                         and row[row.index('parent') + 1] == text), 0)
            observed['class'].append(encode(record('htb', htb(rate, rate),
                                                    handle=handle, parent=0xffffffff, info=leaf)))
        elif argv[2] == 'filter':
            priority = int(argv[argv.index('prio') + 1])
            table = f'{0x800 + priority - 1:x}'
            prefix = f'filter parent 1: protocol ip pref {priority} u32 chain 0'
            if priority not in tables:
                tables[priority] = 0
                filters.extend([prefix, f'{prefix} fh {table}: ht divisor 1'])
            ordinal = 0x800 + tables[priority]
            flow = argv[argv.index('flowid') + 1]
            filters.append(f'{prefix} fh {table}::{ordinal:x} order {ordinal} '
                           f'key ht {table} bkt 0 flowid {flow} not_in_hw')
            address = int(ipaddress.IPv4Interface(argv[-1]).ip)
            filters.append(f'  match {address:08x}/ffffffff at 16')
            tables[priority] += 1
        elif 'netem' in argv:
            offset = argv.index('delay') + 1
            delay = int(float(argv[offset][:-2]) * 1000 * 15.625)
            jitter = int(float(argv[offset + 1][:-2]) * 1000 * 15.625) if (
                len(argv) > offset + 1) else 0
            parent = argv[argv.index('parent') + 1]
            handle = argv[argv.index('handle') + 1]
            raw = record('netem', struct.pack('=IIIIII', delay, 1000, 0, 0, 0, jitter),
                         handle=int(handle[:-1], 16) << 16,
                         parent=0x10000 | int(parent.split(':')[1], 16))
            observed['qdisc'].append(encode(raw))
            qdiscs.append({'kind': 'netem', 'handle': handle, 'parent': parent})
    return observed, '\n'.join(filters), qdiscs


def fixture():
    """One cloud-to-endpoint class: 7.21Mbit, 45ms delay and 5ms jitter."""
    resources, guests = _fixture(('cloud', 'endpoint'))
    commands = render_tc(plan_static_links(_network(), resources, guests), {1: 'ens2', 2: 'ens2'})[1]
    root = record('htb', attribute(2, struct.pack('=IIIII', 0x30011, 10, 0, 0, 7)),
                  handle=0x10000, parent=0xffffffff)
    leaf = record('netem', struct.pack('=IIIIII', 703125, 1000, 0, 0, 0, 78125),
                  handle=0x100000, parent=0x10001)
    encode = lambda raw: base64.b64encode(raw).decode('ascii')
    observed = {'schema_version': 1, 'interface': 'ens2', 'interface_index': 2,
                'tc_version': 'tc utility, iproute2-5.15.0, libbpf 0.5.0',
                'psched': '000003e8 00000040 000f4240 3b9aca00',
                'qdisc': [encode(root), encode(leaf)],
                'class': [encode(record('htb', htb(), parent=0xffffffff, info=0x100000))]}
    filters = ('filter parent 1: protocol ip pref 1 u32 chain 0\n'
               'filter parent 1: protocol ip pref 1 u32 chain 0 fh 800: ht divisor 1\n'
               'filter parent 1: protocol ip pref 1 u32 chain 0 fh 800::800 order 2048 '
               'key ht 800 bkt 0 flowid 1:1 not_in_hw\n'
               '  match c0a86402/ffffffff at 16')
    return commands, observed, filters


class TcPolicyTests(unittest.TestCase):
    """Compare complete selected identities and fields without lossy text rates."""

    def test_exact_policy_and_legacy_quantization(self):
        """Reported values expose declared units, kernel values and sampling limits."""
        commands, observed, filters = fixture()
        result = tc_policy.compare(commands, 'ens2', observed, filters)
        self.assertEqual(result['status'], 'passed_selected_policy_fields')
        self.assertEqual(result['classes'][0]['rate_bytes_per_second'], 901250)
        self.assertIn('distribution', result['limits'])
        self.assertEqual(tc_policy.legacy_ns('7.5ms', observed), 7499968)
        observed['tc_version'] = 'tc utility, iproute2-ss200127'
        self.assertEqual(tc_policy.legacy_ns('7.5ms', observed), 7499968)

    def test_wrong_rate_ceil_delay_and_extra_or_missing_class_fail(self):
        """Every class and netem is required; one-byte rate drift must fail."""
        commands, observed, filters = fixture()
        for changed in ('rate', 'ceil', 'delay', 'extra', 'missing', 'interface', 'timer'):
            other = deepcopy(observed)
            if changed in ('rate', 'ceil'):
                options = htb(901251 if changed == 'rate' else 901250,
                              901251 if changed == 'ceil' else 901250)
                other['class'] = [base64.b64encode(record('htb', options,
                                                        parent=0xffffffff, info=0x100000)).decode()]
            elif changed == 'delay':
                raw = record('netem', struct.pack('=IIIIII', 703126, 1000, 0, 0, 0, 78125),
                             handle=0x100000, parent=0x10001)
                other['qdisc'][1] = base64.b64encode(raw).decode()
            elif changed == 'extra':
                other['class'].append(other['class'][0])
            elif changed == 'missing':
                other['class'] = []
            elif changed == 'interface':
                other['interface'] = 'ens3'
            else:
                other['psched'] = 'invalid'
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                tc_policy.compare(commands, 'ens2', other, filters)

    def test_extra_filter_action_mask_offset_or_foreign_destination_fail(self):
        """No ignored filter lines can alter selected or unselected traffic."""
        commands, observed, filters = fixture()
        for other in (filters + '\n action drop', filters.replace('ffffffff', 'ffffff00'),
                      filters.replace('at 16', 'at 12'), filters.replace('c0a86402', 'c0a86403'),
                      filters.replace('flowid 1:1', 'flowid 1:2'),
                      filters + '\n' + filters, filters.replace('chain 0', 'chain 1')):
            with self.subTest(filters=other), self.assertRaises(ValueError):
                tc_policy.compare(commands, 'ens2', observed, other)

    def test_native_zero_rate_defaults_are_distinct_from_an_extra_rate_shaper(self):
        """Jammy dumps a zero netem rate structure even when no rate is selected."""
        commands, observed, filters = fixture()
        options = struct.pack('=IIIIII', 703125, 1000, 0, 0, 0, 78125)
        for rate in (0, 1):
            raw = record('netem', options + attribute(6, struct.pack('=Iiii', rate, 0, 0, 0)),
                         handle=0x100000, parent=0x10001)
            observed['qdisc'][1] = base64.b64encode(raw).decode()
            if rate:
                with self.assertRaisesRegex(ValueError, 'netem policy'):
                    tc_policy.compare(commands, 'ens2', observed, filters)
            else:
                self.assertEqual(tc_policy.compare(commands, 'ens2', observed, filters)['status'],
                                 'passed_selected_policy_fields')
