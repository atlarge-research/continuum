"""Tiny complete native-format fixtures for finite replay packet/queue correlation."""

# Finite packet-fixture constructors keep the native wire fields explicit.
# pylint: disable=missing-function-docstring,missing-class-docstring
# pylint: disable=too-many-positional-arguments,too-many-locals

import copy
import ipaddress
import struct
import unittest

from infrastructure import replay_evidence as evidence


def ip_packet(source, destination, kind, identifier, size, nonce):
    pattern = bytes.fromhex(nonce)
    payload = bytes(16) + (pattern * 100)[:size - 16]
    body = struct.pack('!BBHHH', kind, 0, 0, identifier, 1) + payload
    header = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(body), 0, 0, 64, 1, 0,
                         ipaddress.IPv4Address(source).packed,
                         ipaddress.IPv4Address(destination).packed)
    return header + body


def pcap(rows, ethernet=False):
    raw = b'\xd4\xc3\xb2\xa1' + struct.pack('<HHIIII', 2, 4, 0, 0, 65535,
                                                1 if ethernet else 101)
    for stamp, packet in sorted(rows):
        if ethernet:
            packet = bytes(12) + b'\x08\x00' + packet
        raw += struct.pack('<IIII', int(stamp // 1000), int(stamp % 1000) * 1000,
                           len(packet), len(packet)) + packet
    return raw


def fixture():
    endpoint, peer, management = '172.20.1.8', '172.20.1.10', '172.20.1.1'
    physical, tun, exchanges = [], [], []
    for reverse, size, nonce, identifier, times in (
            (False, 73, '12' * 16, 15, (10, 14, 20, 24)),
            (True, 90, '34' * 16, 16, (30, 34, 40, 44))):
        request = [peer, endpoint] if reverse else [endpoint, peer]
        exchanges.append({'request': request, 'size': size, 'nonce': nonce})
        for kind, low, high in ((8, times[0], times[1]), (0, times[2], times[3])):
            source, destination = request if kind == 8 else request[::-1]
            outward = source == endpoint
            physical.append((1000000 + (high if outward else low),
                             ip_packet(source, destination, kind, identifier, size, nonce)))
            queued = ('10.0.0.2', peer) if outward else (peer, '10.0.0.2')
            bypass = (('10.0.0.1', peer) if kind == 8 else ('10.0.0.1', '10.0.0.2')) \
                if outward else (('10.0.0.2', '10.0.0.1') if kind == 8
                                  else (peer, '10.0.0.1'))
            tun.append((1000000 + (high - 1 if outward else low + 1),
                        ip_packet(*queued, kind, identifier, size, nonce)))
            tun.append((1000000 + (low if outward else high),
                        ip_packet(*bypass, kind, identifier, size, nonce)))
    tcp = struct.pack('!HHIIBBHHH', 22, 40000, 0, 0, 0x50, 0x18, 0, 0, 0) + bytes(512)
    physical.append((1000060, struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(tcp), 0, 0,
                                         64, 6, 0, ipaddress.IPv4Address(endpoint).packed,
                                         ipaddress.IPv4Address(management).packed) + tcp))
    files = {'physical.pcap': pcap(physical, True), 'tun.pcap': pcap(tun)}
    for direction, events in (
            ('uplink', ((11, 12, 101), (41, 42, 118))),
            ('downlink', ((22, 23, 101), (32, 33, 118)))):
        raw = ('# mahimahi mm-link (' + direction.capitalize() + ') [trace] > log\n'
               '# init timestamp: 1000000\n# base timestamp: 0\n')
        for arrival, departure, size in events:
            raw += f'{arrival} + {size}\n{departure} # 1504\n{departure} - {size} 1\n'
        files[direction + '.log'] = raw.encode()
    keys = {('10.0.0.2', peer, 'tun7', 'enp7s0'): (2, 219),
            (peer, '10.0.0.2', 'enp7s0', 'tun7'): (2, 219)}
    observation = {'endpoint': endpoint, 'management': [management],
                   'before': {'counters': {key: (0, 0) for key in keys}},
                   'after': {'counters': keys}}
    transfer = {'connection': [management, 40000, endpoint, 22],
                'start_ms': 1000050, 'end_ms': 1000051, 'bytes': 512}
    before = {'start_ms': 1000046, 'end_ms': 1000047, 'counters': keys}
    after = {'start_ms': 1000070, 'end_ms': 1000071, 'counters': keys}
    return files, observation, exchanges, transfer, before, after


class ReplayEvidenceTests(unittest.TestCase):
    def test_both_initiators_queue_once_in_each_direction_and_management_bypasses(self):
        result = evidence.prove(*fixture())
        self.assertEqual(result['icmp_packets'], 4)
        self.assertEqual(result['management_physical_packets'], 1)
        self.assertEqual(result['scope'], 'finite_observed_exchanges_and_management_flow_only')

    def test_truncated_or_unknown_native_capture_and_queue_data_fail(self):
        files, *_rest = fixture()
        for raw in (files['tun.pcap'][:-1], files['tun.pcap'][:23],
                    b'foreign' + files['tun.pcap'][7:]):
            with self.subTest(raw=raw[:24]), self.assertRaises(ValueError):
                evidence.packets(raw)
        for raw in (files['uplink.log'][:-1], files['uplink.log'] + b'90 d 1 101\n',
                    files['uplink.log'] + b'90 + 101\n'):
            with self.subTest(raw=raw[-30:]), self.assertRaises(ValueError):
                evidence.queue(raw, 'uplink')

    def test_extra_missing_wrong_direction_nonce_clock_and_management_deltas_fail(self):
        mutations = (
            lambda args: args[0].update({'uplink.log': args[0]['downlink.log']}),
            lambda args: args[0].update({'tun.pcap': args[0]['tun.pcap'][:-1]}),
            lambda args: args[0].update({'uplink.log': args[0]['uplink.log'].replace(
                b'11 + 101', b'10 + 102')}),
            lambda args: args[0].update({'uplink.log': args[0]['uplink.log'].replace(
                b'1000000', b'1000010')}),
            lambda args: args[2][0].update(nonce='ff' * 16),
            lambda args: args[3].update(connection=['172.20.1.99', 40000, '172.20.1.8', 22]),
            lambda args: args[4].update(counters={}),
            lambda args: args[1]['after'].update(counters={key: (4, 438)
                for key in args[1]['after']['counters']}),
        )
        for mutate in mutations:
            args = copy.deepcopy(fixture())
            mutate(args)
            with self.subTest(mutation=mutate), self.assertRaises(ValueError):
                evidence.prove(*args)

    def test_native_owned_counters_require_exact_both_directions(self):
        comment = 'continuum-replay-' + 'a' * 32
        raw = ('[2:219] -A FORWARD -s 10.0.0.2/32 -d 172.20.1.10/32 -i tun7 -o enp7s0 '
               '-m comment --comment ' + comment + ' -j ACCEPT\n'
               '[2:219] -A FORWARD -s 172.20.1.10/32 -d 10.0.0.2/32 -i enp7s0 -o tun7 '
               '-m comment --comment ' + comment + ' -j ACCEPT\n')
        self.assertEqual(len(evidence.counters(raw, comment, ['172.20.1.10'], 'enp7s0', 'tun7')), 2)
        for value in (raw.splitlines()[0], raw.replace('219', 'unknown'), raw + raw):
            with self.subTest(raw=value), self.assertRaises(ValueError):
                evidence.counters(value, comment, ['172.20.1.10'], 'enp7s0', 'tun7')


if __name__ == '__main__':
    unittest.main()
