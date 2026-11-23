"""Tiny complete native-format fixtures for finite replay packet/queue correlation."""

# Finite packet-fixture constructors keep the native wire fields explicit.
# pylint: disable=missing-function-docstring,missing-class-docstring
# pylint: disable=too-many-positional-arguments,too-many-locals

import copy
import ipaddress
import struct
import unittest

from infrastructure import replay_evidence as evidence

OWN_MAC = '52:54:00:12:34:56'
PEER_MAC = '52:54:00:23:45:67'
FOREIGN_MAC = '52:54:00:34:56:78'


def ip_packet(source, destination, kind, identifier, size, nonce):
    pattern = bytes.fromhex(nonce)
    payload = bytes(16) + (pattern * 100)[:size - 16]
    body = struct.pack('!BBHHH', kind, 0, 0, identifier, 1) + payload
    header = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(body), 0, 0, 64, 1, 0,
                         ipaddress.IPv4Address(source).packed,
                         ipaddress.IPv4Address(destination).packed)
    return header + body


def pcap(rows, ethernet=False, *, source_mac=OWN_MAC, destination_mac=PEER_MAC):
    raw = b'\xd4\xc3\xb2\xa1' + struct.pack('<HHIIII', 2, 4, 0, 0, 65535,
                                                1 if ethernet else 101)
    for stamp, packet in sorted(rows):
        if ethernet:
            header = bytes.fromhex(destination_mac.replace(':', '') + source_mac.replace(':', ''))
            packet = header + (b'\x86\xdd' if packet[0] >> 4 == 6 else b'\x08\x00') + packet
        raw += struct.pack('<IIII', int(stamp // 1000), int(stamp % 1000) * 1000,
                           len(packet), len(packet)) + packet
    return raw


def dhcp_packet(source='0.0.0.0', destination='255.255.255.255'):
    payload = bytes(236) + bytes.fromhex('63825363') + bytes((53, 1, 1, 255))
    body = struct.pack('!HHHH', 68, 67, len(payload) + 8, 0) + payload
    return struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(body), 0, 0, 64, 17, 0,
                       ipaddress.IPv4Address(source).packed,
                       ipaddress.IPv4Address(destination).packed) + body


def ipv6_packet(hop_by_hop=False):
    body = bytes((143 if hop_by_hop else 133, 0)) + bytes(26 if hop_by_hop else 6)
    if hop_by_hop:
        body = bytes((58, 0)) + bytes(6) + body
    return struct.pack('!IHBB16s16s', 6 << 28, len(body), 0 if hop_by_hop else 58, 255,
                       ipaddress.IPv6Address('fe80::1').packed,
                       ipaddress.IPv6Address('ff02::2').packed) + body


def fixture(extra_tun=(), namespace_identifiers=(15, 16)):
    endpoint, peer, management = '172.20.1.8', '172.20.1.10', '172.20.1.1'
    physical, tun, exchanges = [], [], []
    for index, (reverse, size, nonce, identifier, times) in enumerate((
            (False, 73, '12' * 16, 15, (10, 14, 20, 24)),
            (True, 90, '34' * 16, 16, (30, 34, 40, 44)))):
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
                        ip_packet(*bypass, kind, namespace_identifiers[index], size, nonce)))
    tcp = struct.pack('!HHIIBBHHH', 22, 40000, 0, 0, 0x50, 0x18, 0, 0, 0) + bytes(512)
    physical.append((1000060, struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(tcp), 0, 0,
                                         64, 6, 0, ipaddress.IPv4Address(endpoint).packed,
                                         ipaddress.IPv4Address(management).packed) + tcp))
    files = {'physical.pcap': pcap(physical, True), 'tun.pcap': pcap(tun + list(extra_tun))}
    for direction, events in (
            ('uplink', ((11, 12, 105), (41, 42, 122))),
            ('downlink', ((22, 23, 105), (32, 33, 122)))):
        raw = ('# mahimahi mm-link (' + direction.capitalize() + ') [trace] > log\n'
               '# init timestamp: 1000000\n# base timestamp: 0\n')
        for arrival, departure, size in events:
            raw += f'{arrival} + {size}\n{departure} # 1504\n{departure} - {size} 1\n'
        files[direction + '.log'] = raw.encode()
    keys = {('10.0.0.2', peer, 'tun7', 'enp7s0'): (2, 219),
            (peer, '10.0.0.2', 'enp7s0', 'tun7'): (2, 219)}
    observation = {'endpoint': endpoint, 'endpoint_network': '172.20.1.0/24',
                   'management': [management],
                   'physical_interface': {
                       side: {'ifname': 'enp7s0', 'ifindex': 2, 'mac': OWN_MAC}
                       for side in ('before', 'after')},
                   'before': {'counters': {key: (0, 0) for key in keys}, 'end_ms': 1000000},
                   'after': {'counters': keys, 'start_ms': 1000075},
                   'proof_start': {'start_ms': 1000004, 'end_ms': 1000005,
                                   'counters': {key: (0, 0) for key in keys}},
                   'proof_end': {'start_ms': 1000070, 'end_ms': 1000071, 'counters': keys},
                   'queue_framing': {
                       'tun_pi_bytes': 4,
                       'source_revision': '42c0e016778e1ad61617b33a7c6758e575599b5d',
                       'patch_sha256': ('ac34c7fee63ab89faab14d1b9729777e0'
                                        '20393554802403c2ed19bf1279478d5')}}
    transfer = {'connection': [management, 40000, endpoint, 22],
                'start_ms': 1000050, 'end_ms': 1000051, 'bytes': 512}
    before = {'start_ms': 1000046, 'end_ms': 1000047, 'counters': keys}
    after = {'start_ms': 1000070, 'end_ms': 1000071, 'counters': keys}
    return files, observation, exchanges, transfer, before, after


class ReplayEvidenceTests(unittest.TestCase):
    def test_selected_routes_keep_owned_offpath_udp_and_tcp_as_context(self):
        for protocol, peer, port in ((17, '185.125.190.58', 123),
                                     (17, '172.20.1.1', 53), (6, '172.20.1.1', 443)):
            for incoming in (False, True):
                args = fixture()
                source, destination = (peer, args[1]['endpoint']) if incoming else (
                    args[1]['endpoint'], peer)
                body = (struct.pack('!HHHH', 60173, port, 56, 0) + b'\x23' + bytes(47)
                        if protocol == 17 else
                        struct.pack('!HHIIBBHHH', 60173, port, 0, 0, 0x50, 0, 0, 0, 0))
                packet = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20+len(body), 0, 0,
                    64, protocol, 0, ipaddress.IPv4Address(source).packed,
                    ipaddress.IPv4Address(destination).packed) + body
                args[0]['physical.pcap'] += pcap([(1000065, packet)], True,
                    source_mac=PEER_MAC if incoming else OWN_MAC,
                    destination_mac=OWN_MAC if incoming else PEER_MAC)[24:]
                with self.assertRaises(ValueError):
                    evidence.prove(*args)
                proof = evidence.prove(*args, targets=('172.20.1.10',))
                self.assertEqual(len(proof['offpath_physical_context']['physical']), 1)
                self.assertEqual(proof['icmp_packets'], 4)
                self.assertEqual(proof['management_physical_packets'], 1)
                self.assertEqual(proof['physical_scope']['targets'], ['172.20.1.10'])

    def test_selected_routes_bind_targets_and_never_exempt_ambiguous_traffic(self):
        for targets in ((), ('172.20.1.11',), ('172.20.1.10', '172.20.1.11'),
                        ('172.20.1.10', '172.20.1.10')):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                evidence.prove(*fixture(), targets=targets)
        for peer in ('172.20.1.10', '10.0.0.1', '10.0.0.2', '255.255.255.255'):
            args = fixture()
            args[0]['physical.pcap'] += pcap([(1000065, dhcp_packet(
                args[1]['endpoint'], peer))], True)[24:]
            with self.subTest(peer=peer), self.assertRaises(ValueError):
                evidence.prove(*args, targets=('172.20.1.10',))
        for mutation in ('fragment', 'options', 'udp_length', 'udp_truncated', 'mac', 'tun',
                         'queue', 'forward', 'management', 'counter_peer', 'raw'):
            args = fixture()
            packet = bytearray(dhcp_packet(args[1]['endpoint'], '185.125.190.58'))
            if mutation == 'fragment':
                packet[6:8] = struct.pack('!H', 0x2000)
            elif mutation == 'options':
                packet[0] = 0x46
            elif mutation == 'udp_length':
                packet[24:26] = struct.pack('!H', 7)
            elif mutation == 'udp_truncated':
                packet = packet[:24]
                packet[2:4] = struct.pack('!H', len(packet))
            args[0]['physical.pcap'] += pcap([(1000065, bytes(packet))], True,
                source_mac=FOREIGN_MAC if mutation == 'mac' else OWN_MAC)[24:]
            if mutation == 'tun':
                args[0]['tun.pcap'] += pcap([(1000065, bytes(packet))])[24:]
            elif mutation == 'queue':
                args[0]['uplink.log'] += b'65 + 100\n66 - 100 1\n'
            elif mutation == 'forward':
                key = next(iter(args[1]['proof_end']['counters']))
                args[1]['proof_end']['counters'][key] = (3, 300)
            elif mutation == 'management':
                args[3]['bytes'] = 513
            elif mutation == 'counter_peer':
                args[1]['proof_start']['counters'] = {}
            elif mutation == 'raw':
                args[0]['physical.pcap'] = pcap([(1000065, bytes(packet))])
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                evidence.prove(*args, targets=('172.20.1.10',))

    def test_observed_namespace_identifier_mapping_retains_each_leg_identity(self):
        args = fixture(namespace_identifiers=(15, 44830))
        proof = evidence.prove(*args)
        self.assertEqual(proof['icmp_packets'], 4)
        for index, binding in enumerate(proof['packet_bindings']):
            self.assertEqual(binding['queued_identifier'], binding['identifier'])
            self.assertEqual(binding['namespace_identifier'], 15 if index < 2 else 44830)
            for leg in ('physical', 'queued_tun', 'bypass_tun'):
                self.assertRegex(binding[leg + '_packet_sha256'], r'^[0-9a-f]{64}$')
        self.assertNotEqual(proof['packet_bindings'][2]['physical_packet_sha256'],
                            proof['packet_bindings'][2]['bypass_tun_packet_sha256'])

    def test_two_target_packet_subchains_keep_distinct_observed_mapping(self):
        # This private correlation test has no management/queue acceptance claim.
        # pylint: disable=protected-access
        endpoint, physical, tun, exchanges = '172.20.1.8', [], [], []
        for index, (peer, reverse, size, nonce, identifier, namespace_id) in enumerate((
                ('172.20.1.10', False, 73, '12' * 16, 1, 1),
                ('172.20.1.10', True, 90, '34' * 16, 1, 1),
                ('172.20.1.11', False, 107, '56' * 16, 2, 2),
                ('172.20.1.11', True, 124, '78' * 16, 1, 44830))):
            request = [peer, endpoint] if reverse else [endpoint, peer]
            exchanges.append({'request': request, 'size': size, 'nonce': nonce})
            for kind, low, high in ((8, index * 40 + 10, index * 40 + 14),
                                    (0, index * 40 + 20, index * 40 + 24)):
                source, destination = request if kind == 8 else request[::-1]
                outward = source == endpoint
                physical.append((high if outward else low,
                    ip_packet(source, destination, kind, identifier, size, nonce)))
                queued = ('10.0.0.2', peer) if outward else (peer, '10.0.0.2')
                if reverse:
                    bypass = ('10.0.0.2', '10.0.0.1') if kind == 8 else (
                        '10.0.0.1', '10.0.0.2')
                else:
                    bypass = ('10.0.0.1', peer) if kind == 8 else (peer, '10.0.0.1')
                tun.extend(((high - 1 if outward else low + 1,
                             ip_packet(*queued, kind, identifier, size, nonce)),
                            (low if outward else high,
                             ip_packet(*bypass, kind, namespace_id, size, nonce))))
        physical = evidence.packets(pcap(physical, True))
        tun = evidence.packets(pcap(tun))
        paths = evidence._icmp_paths(physical, tun, exchanges, endpoint)
        self.assertEqual(len(paths), 8)
        self.assertEqual([(outside['identifier'], queued['identifier'], bypass['identifier'])
                          for _, outside, queued, bypass in paths],
                         [(1, 1, 1)] * 4 + [(2, 2, 2)] * 2 + [(1, 1, 44830)] * 2)

    def test_namespace_mapping_cannot_choose_by_identifier_or_cross_packet_fields(self):
        # Mutate reconstructed native packets, retaining their complete capture records.
        for mutation in ('physical_reply', 'queued_id', 'namespace_pair', 'cross_probe',
                         'nonce', 'sequence', 'size', 'type', 'code', 'tuple',
                         'ambiguous_leg', 'duplicate_exchange'):
            args = fixture(namespace_identifiers=(15, 44830))
            capture = 'physical.pcap' if mutation == 'physical_reply' else 'tun.pcap'
            raw = bytearray(args[0][capture])
            # Capture rows: first request bypass/queued, first reply queued/bypass,
            # second request queued/bypass, second reply bypass/queued.
            offsets, offset = [], 24
            while offset < len(raw):
                size = struct.unpack('<I', raw[offset+8:offset+12])[0]
                offsets.append(offset + 16)
                offset += 16 + size
            if mutation == 'duplicate_exchange':
                args[2].append(copy.deepcopy(args[2][0]))
            elif mutation == 'ambiguous_leg':
                # Same tuple/payload but a different ID must remain ambiguous.
                duplicate = bytearray(ip_packet('10.0.0.2', '10.0.0.1', 8, 444, 90, '34'*16))
                args[0]['tun.pcap'] += pcap([(1000045, bytes(duplicate))])[24:]
            else:
                packet = (offsets[3] + 14 if mutation == 'physical_reply' else
                          offsets[4 if mutation == 'queued_id' else 5])
                if mutation in ('physical_reply', 'queued_id', 'namespace_pair', 'cross_probe'):
                    raw[packet+24:packet+26] = struct.pack('!H', 15 if mutation == 'cross_probe'
                                                        else 123)
                elif mutation == 'nonce':
                    raw[packet+44] ^= 1
                elif mutation == 'sequence':
                    raw[packet+26:packet+28] = struct.pack('!H', 2)
                elif mutation == 'size':
                    length = struct.unpack('!H', raw[packet+2:packet+4])[0]
                    raw[packet+2:packet+4] = struct.pack('!H', length-1)
                elif mutation == 'code':
                    raw[packet+21] = 1
                elif mutation == 'type':
                    raw[packet+20] = 0
                else:
                    raw[packet+12:packet+16] = ipaddress.IPv4Address('10.0.0.9').packed
                args[0][capture] = bytes(raw)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                evidence.prove(*args)

    def test_foreign_group_dhcp_is_unqualified_shared_link_context_only(self):
        args = fixture()
        args[0]['physical.pcap'] += pcap([(1000065, dhcp_packet())], True,
            source_mac=FOREIGN_MAC, destination_mac='ff:ff:ff:ff:ff:ff')[24:]
        proof = evidence.prove(*args)
        context = proof['shared_link_context']
        self.assertEqual(context['scope'], 'unqualified_shared_link_context')
        row, = context['physical']
        self.assertEqual(row['ethernet'], {'source': FOREIGN_MAC,
            'destination': 'ff:ff:ff:ff:ff:ff', 'ethertype': 0x0800})
        self.assertEqual((row['source'], row['destination'], row['protocol']),
                         ('0.0.0.0', '255.255.255.255', 17))
        self.assertEqual(proof['icmp_packets'], 4)
        self.assertEqual(proof['management_physical_packets'], 1)

    def test_foreign_multicast_ipv6_context_has_no_dhcp_port_or_size_requirement(self):
        args = fixture()
        args[0]['physical.pcap'] += pcap([(1000065, ipv6_packet())], True,
            source_mac=FOREIGN_MAC, destination_mac='33:33:00:00:00:02')[24:]
        proof = evidence.prove(*args)
        row, = proof['shared_link_context']['physical']
        self.assertEqual((row['ip_version'], row['icmpv6_type']), (6, 133))
        self.assertEqual(row['ethernet']['destination'], '33:33:00:00:00:02')

    def test_own_unknown_unicast_raw_and_bound_ip_group_traffic_stays_strict(self):
        for source_mac, destination_mac in (
            (OWN_MAC, 'ff:ff:ff:ff:ff:ff'), (FOREIGN_MAC, OWN_MAC),
            (FOREIGN_MAC, PEER_MAC), ('00:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff'),
            ('01:00:5e:00:00:01', 'ff:ff:ff:ff:ff:ff'),
        ):
            args = fixture()
            args[0]['physical.pcap'] += pcap([(1000065, dhcp_packet())], True,
                source_mac=source_mac, destination_mac=destination_mac)[24:]
            with self.subTest(mac=(source_mac, destination_mac)), self.assertRaises(ValueError):
                evidence.prove(*args)
        for address in ('172.20.1.8', '172.20.1.10', '172.20.1.1'):
            for field in ('source', 'destination'):
                args = fixture()
                packet = dhcp_packet(**{field: address})
                args[0]['physical.pcap'] += pcap([(1000065, packet)], True,
                    source_mac=FOREIGN_MAC, destination_mac='ff:ff:ff:ff:ff:ff')[24:]
                with self.subTest(address=address, field=field), self.assertRaises(ValueError):
                    evidence.prove(*args)
        args = fixture()
        rows = evidence.packets(args[0]['physical.pcap'])
        # RAW captures have no L2 ownership evidence and cannot grant this exemption.
        original = args[0]['physical.pcap']
        # Rebuild the fixture's complete L3 records as RAW without changing any packets.
        records, offset = [], 24
        while offset < len(original):
            sec, fraction, size, _ = struct.unpack('<IIII', original[offset:offset+16])
            frame = original[offset+16:offset+16+size]
            records.append((sec*1000 + fraction/1000, frame[14:]))
            offset += 16 + size
        self.assertEqual(len(records), len(rows))
        args[0]['physical.pcap'] = pcap([*records, (1000065, dhcp_packet())])
        with self.assertRaises(ValueError):
            evidence.prove(*args)

    def test_missing_malformed_or_changed_owned_interface_identity_fails(self):
        for mutation in ('missing', 'unknown', 'changed', 'multicast', 'index'):
            args = fixture()
            if mutation == 'missing':
                del args[1]['physical_interface']
            elif mutation == 'unknown':
                args[1]['physical_interface']['before']['mac'] = '00:00:00:00:00:00'
                args[1]['physical_interface']['after']['mac'] = '00:00:00:00:00:00'
            elif mutation == 'changed':
                args[1]['physical_interface']['after']['mac'] = FOREIGN_MAC
            elif mutation == 'multicast':
                for row in args[1]['physical_interface'].values():
                    row['mac'] = '01:00:5e:00:00:01'
            else:
                args[1]['physical_interface']['after']['ifindex'] = 3
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                evidence.prove(*args)

    def test_foreign_physical_context_cannot_hide_tun_queue_forward_or_guard_traffic(self):
        for mutation in ('tun', 'queue', 'forward', 'guard'):
            args = fixture()
            packet = dhcp_packet()
            args[0]['physical.pcap'] += pcap([(1000065, packet)], True,
                source_mac=FOREIGN_MAC, destination_mac='ff:ff:ff:ff:ff:ff')[24:]
            if mutation == 'tun':
                args[0]['tun.pcap'] += pcap([(1000065, packet)])[24:]
            elif mutation == 'queue':
                args[0]['uplink.log'] += b'65 + 276\n66 - 276 1\n'
            else:
                snapshot = args[1]['proof_end'] if mutation == 'forward' else args[5]
                snapshot['counters'] = dict(snapshot['counters'])
                key = next(iter(snapshot['counters']))
                count, length = snapshot['counters'][key]
                snapshot['counters'][key] = count+1, length+len(packet)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                evidence.prove(*args)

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
                b'11 + 105', b'10 + 106')}),
            lambda args: args[0].update({'uplink.log': args[0]['uplink.log'].replace(
                b'1000000', b'1000010')}),
            lambda args: args[2][0].update(nonce='ff' * 16),
            lambda args: args[3].update(connection=['172.20.1.99', 40000, '172.20.1.8', 22]),
            lambda args: args[4].update(counters={}),
            lambda args: args[1]['proof_end'].update(counters={key: (4, 438)
                for key in args[1]['proof_end']['counters']}),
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

    def test_tun_pi_is_pinned_while_forward_counters_keep_full_ip_bytes(self):
        args = fixture()
        self.assertEqual(evidence.prove(*args)['queue_framing']['tun_pi_bytes'], 4)
        for key, value in (('tun_pi_bytes', 0), ('source_revision', '0' * 40),
                           ('patch_sha256', '0' * 64)):
            copied = copy.deepcopy(args)
            copied[1]['queue_framing'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                evidence.prove(*copied)

    def test_bounded_ipv6_identification_and_unqualified_startup_context(self):
        raw = ipv6_packet(True)
        args = fixture(extra_tun=[(1000001, raw)])
        rows = evidence.packets(pcap([(1000001, raw)]))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['ip_version'], row['protocol'], row['icmpv6_type']), (6, 58, 143))
        self.assertEqual(row['extension_headers'], [0])
        self.assertEqual(row['bytes'], 76)
        # Preserve the complete startup packet and queue pair outside the claimed window.
        args[0]['uplink.log'] = args[0]['uplink.log'].replace(
            b'# base timestamp: 0\n', b'# base timestamp: 0\n1 + 80\n2 - 80 1\n')
        proof = evidence.prove(*args)
        self.assertEqual(proof['icmp_packets'], 4)
        self.assertEqual(proof['outside_window']['scope'], 'unqualified_context')
        self.assertEqual(proof['outside_window']['tun'][0]['icmpv6_type'], 143)
        self.assertEqual(proof['outside_window']['queue']['uplink'][0]['bytes'], 80)
        later = fixture(extra_tun=[(1000080, ipv6_packet())])
        later[0]['uplink.log'] += b'80 + 52\n81 - 52 1\n'
        proof = evidence.prove(*later)
        self.assertEqual(proof['outside_window']['tun'][0]['icmpv6_type'], 133)
        self.assertEqual(proof['outside_window']['queue']['uplink'][0]['bytes'], 52)

    def test_unknown_ipv4_ipv6_and_boundary_straddlers_cannot_enter_proof_window(self):
        # pylint: disable=protected-access
        udp = bytearray(ip_packet('172.20.1.8', '172.20.1.10', 8, 15, 73, 'ff' * 16))
        udp[9] = 17
        for packet in (ipv6_packet(), bytes(udp)):
            args = fixture(extra_tun=[(1000035, packet)])
            with self.subTest(packet=packet[:8]), self.assertRaises(ValueError):
                evidence.prove(*args)
        for boundary in ('proof_start', 'proof_end'):
            args = fixture()
            args[1][boundary]['end_ms'] = 1000011.5
            with self.subTest(boundary=boundary), self.assertRaises(ValueError):
                evidence.prove(*args)
        args = fixture()
        for window in ((1000011.5, 1000071), (1000005, 1000011.5)):
            with self.subTest(window=window), self.assertRaisesRegex(ValueError, 'straddles'):
                evidence._queue_paths(args[0], [], args[4], args[5], window)
        broken = bytearray(ipv6_packet(True))
        broken[41] = 255
        with self.assertRaises(ValueError):
            evidence.packets(pcap([(1000001, bytes(broken))]))


if __name__ == '__main__':
    unittest.main()
