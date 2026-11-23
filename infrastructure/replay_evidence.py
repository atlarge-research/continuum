"""Finite native replay evidence decoding; no capture, networking or guest effects."""

import hashlib
import ipaddress
import re
import shlex
import struct

CAP = 8 * 1024 * 1024
# The admitted source uses IFF_TUN without IFF_NO_PI and logs contents.size().
# libpcap and IPv4 FORWARD counters expose L3 bytes without Linux's four-byte tun_pi.
QUEUE_FRAMING = {
    'tun_pi_bytes': 4,
    'source_revision': '42c0e016778e1ad61617b33a7c6758e575599b5d',
    'patch_sha256': 'ac34c7fee63ab89faab14d1b9729777e020393554802403c2ed19bf1279478d5',
}


def require(value, message):
    """Reject partial or ambiguous observations instead of granting a proof."""
    if not value:
        raise ValueError(message)


def _ipv6(frame, timestamp):
    """Identify bounded IPv6 packets and extension chains, without qualifying their traffic."""
    require(len(frame) >= 40, 'truncated IPv6 header')
    length = 40 + struct.unpack('!H', frame[4:6])[0]
    require(40 < length <= len(frame), 'truncated/unsupported IPv6 payload length')
    protocol, offset, extensions = frame[6], 40, []
    while protocol in (0, 43, 44, 51, 60):
        require(len(extensions) < 8 and offset + 2 <= length, 'IPv6 extension count/bounds')
        extensions.append(protocol)
        size = (8 if protocol == 44 else (frame[offset+1] + 2) * 4
                if protocol == 51 else (frame[offset+1] + 1) * 8)
        require(offset + size <= length, 'truncated IPv6 extension header')
        protocol, offset = frame[offset], offset + size
    row = {'time_ms': timestamp, 'bytes': length, 'ip_version': 6, 'protocol': protocol,
           'source': str(ipaddress.IPv6Address(frame[8:24])),
           'destination': str(ipaddress.IPv6Address(frame[24:40])),
           'extension_headers': extensions, 'supported_probe': False,
           'packet_sha256': hashlib.sha256(frame[:length]).hexdigest()}
    if protocol == 58 and 44 not in extensions:
        require(offset + 4 <= length, 'truncated ICMPv6 header')
        row.update(icmpv6_type=frame[offset], icmpv6_code=frame[offset+1])
    return row


def _ipv4(frame, timestamp, *, physical_context=False):
    require(len(frame) >= 20, 'truncated IPv4 header')
    header = (frame[0] & 15) * 4
    length, fragment = struct.unpack('!H', frame[2:4])[0], struct.unpack('!H', frame[6:8])[0]
    require(20 <= header <= length <= len(frame), 'truncated IPv4 packet')
    body = frame[header:length]
    row = {'time_ms': timestamp, 'bytes': length, 'ip_version': 4, 'protocol': frame[9],
           'source': str(ipaddress.IPv4Address(frame[12:16])),
           'destination': str(ipaddress.IPv4Address(frame[16:20])), 'supported_probe': False,
           'packet_sha256': hashlib.sha256(frame[:length]).hexdigest()}
    if header != 20 or fragment & 0x3fff:
        return row  # Retain options/fragments as unqualified context; reject them inside proof.
    if physical_context:
        row['plain_ipv4'] = not bool(fragment & 0x8000)
    if row['protocol'] == 1:
        require(len(body) >= 8, 'truncated ICMP header')
        row.update(type=body[0], code=body[1])
        if body[0] in (0, 8) and body[1] == 0:
            row.update(identifier=struct.unpack('!H', body[4:6])[0],
                       sequence=struct.unpack('!H', body[6:8])[0], payload=body[8:].hex(),
                       supported_probe=True)
    elif row['protocol'] == 6:
        require(len(body) >= 20 and 20 <= (body[12] >> 4) * 4 <= len(body),
                'truncated TCP header')
        row.update(source_port=struct.unpack('!H', body[:2])[0],
                   destination_port=struct.unpack('!H', body[2:4])[0],
                   data_bytes=len(body) - (body[12] >> 4) * 4, supported_probe=True)
    elif physical_context and row['protocol'] == 17:
        if len(body) < 8 or struct.unpack('!H', body[4:6])[0] != len(body):
            row['plain_ipv4'] = False
        else:
            row.update(source_port=struct.unpack('!H', body[:2])[0],
                       destination_port=struct.unpack('!H', body[2:4])[0])
    return row


def packets(raw, *, physical_context=False):
    """Decode complete classic-PCAP Ethernet/RAW L3 packets; preserve unsupported context."""
    require(24 <= len(raw) < CAP, 'capture size/termination cap')
    formats = {b'\xd4\xc3\xb2\xa1': ('<', 1000000), b'\xa1\xb2\xc3\xd4': ('>', 1000000),
               b'\x4d\x3c\xb2\xa1': ('<', 1000000000), b'\xa1\xb2\x3c\x4d': ('>', 1000000000)}
    require(raw[:4] in formats, 'unsupported native PCAP format')
    endian, precision = formats[raw[:4]]
    major, minor, zone, accuracy, snaplen, linktype = struct.unpack(endian+'HHIIII', raw[4:24])
    require((major, minor, zone, accuracy) == (2, 4, 0, 0) and snaplen >= 65535
            and linktype in (1, 101), 'unsupported native PCAP header/link type')
    offset, result, previous = 24, [], -1
    while offset < len(raw):
        require(offset + 16 <= len(raw), 'truncated PCAP record header')
        sec, fraction, captured, original = struct.unpack(endian+'IIII', raw[offset:offset+16])
        offset += 16
        require(fraction < precision and 0 < captured == original <= snaplen
                and offset + captured <= len(raw), 'truncated/oversized PCAP packet')
        timestamp = sec * 1000 + fraction * 1000 / precision
        require(timestamp >= previous, 'capture clock moved backwards')
        previous = timestamp
        frame = raw[offset:offset+captured]
        offset += captured
        ethernet = None
        if linktype == 1:
            require(len(frame) >= 14 and frame[12:14] in (b'\x08\x00', b'\x86\xdd'),
                    'unexpected Ethernet capture protocol')
            version = 4 if frame[12:14] == b'\x08\x00' else 6
            ethernet = {
                'source': ':'.join(f'{byte:02x}' for byte in frame[6:12]),
                'destination': ':'.join(f'{byte:02x}' for byte in frame[:6]),
                'ethertype': struct.unpack('!H', frame[12:14])[0],
            }
            frame = frame[14:]
        else:
            require(frame, 'empty captured L3 packet')
            version = frame[0] >> 4
        require(frame and frame[0] >> 4 == version and version in (4, 6),
                'captured L3 version differs')
        row = (_ipv4(frame, timestamp, physical_context=physical_context)
               if version == 4 else _ipv6(frame, timestamp))
        row['linktype'] = linktype
        if ethernet is not None:
            row['ethernet'] = ethernet
        result.append(row)
        require(len(result) <= 8192, 'capture packet count cap')
    return result


def queue(raw, direction):
    """Use epoch init timestamp plus native event time; '#' opportunities are not traffic."""
    require(0 < len(raw) < CAP and raw.endswith(b'\n'), 'partial/oversized queue log')
    lines = raw.decode('ascii').splitlines()
    require(lines[0].startswith('# mahimahi mm-link ('+direction.capitalize()+') ['),
            'queue log direction differs')
    initial, base, events, previous = None, None, [], -1
    for line in lines:
        if line.startswith('# init timestamp: '):
            require(initial is None, 'duplicate queue epoch')
            initial = int(line.split(': ')[1])
        elif line.startswith('# base timestamp: '):
            require(base is None, 'duplicate queue scheduling offset')
            base = int(line.split(': ')[1])
        elif line.startswith('#'):
            require(line.startswith(('# mahimahi mm-link (', '# command line: ', '# queue: ',
                                     '# mahimahi config: ')), 'unknown native queue header')
            continue
        else:
            match = re.fullmatch(r'([0-9]+) ([+#-]) ([0-9]+)(?: ([0-9]+))?', line)
            require(match is not None, 'unknown/dropped native queue event')
            stamp, kind, size, delay = match.groups()
            stamp, size = int(stamp), int(size)
            require(stamp >= previous and size > 0, 'invalid queue event ordering/size')
            previous = stamp
            require((kind == '-') == (delay is not None), 'queue event fields differ')
            require(kind != '#' or size == 1504, 'unexpected native opportunity size')
            if kind != '#':
                require(size <= 1504 and initial is not None and base is not None,
                        'queue data exceeds pinned TUN domain')
                events.append({'time_ms': initial + stamp, 'kind': kind, 'bytes': size,
                               'arrival_ms': initial + stamp - int(delay or 0)})
    require(initial is not None and initial > 0 and base is not None and base >= 0,
            'missing queue clock headers')
    arrivals = [row for row in events if row['kind'] == '+']
    departures = [row for row in events if row['kind'] == '-']
    require(len(arrivals) == len(departures), 'undrained native queue')
    for arrival, departure in zip(arrivals, departures):
        require(arrival['bytes'] == departure['bytes']
                and arrival['time_ms'] == departure['arrival_ms'],
                'native queue lost, reordered or duplicated a packet')
    return arrivals, departures


def counters(raw, comment, targets, physical, tun):
    """Read only the exact owned FORWARD rules from native iptables-save -c output."""
    expected = {(source, destination, incoming, outgoing)
                for target in targets for source, destination, incoming, outgoing in (
                    (target, '10.0.0.2', physical, tun), ('10.0.0.2', target, tun, physical))}
    found = {}
    for line in raw.splitlines():
        if comment not in line:
            continue
        match = re.fullmatch(r'\[([0-9]+):([0-9]+)\] (.+)', line)
        require(match is not None, 'missing owned native counters')
        tokens = shlex.split(match[3])
        fields = dict(zip(tokens[::2], tokens[1::2]))
        require(fields.get('--comment') == comment and fields.get('-A') == 'FORWARD'
                and fields.get('-j') == 'ACCEPT' and fields.get('-m') == 'comment',
                'unexpected owned firewall rule')
        identity = (fields.get('-s', '').removesuffix('/32'),
                    fields.get('-d', '').removesuffix('/32'), fields.get('-i'), fields.get('-o'))
        require(identity in expected and identity not in found, 'owned firewall scope differs')
        found[identity] = (int(match[1]), int(match[2]))
    require(set(found) == expected, 'incomplete owned FORWARD counters')
    return found


def _icmp_paths(physical, tun, exchanges, endpoint):
    """Bind each nonce-bearing physical packet to its exact queued and bypass TUN legs."""
    expected, used_physical, used_tun = [], set(), set()
    for exchange in exchanges:
        matches = [row for row in physical if row['protocol'] == 1 and row['type'] == 8
                   and row['bytes'] == exchange['size'] + 28
                   and (row['source'], row['destination']) == tuple(exchange['request'])]
        require(len(matches) == 1, 'missing/ambiguous physical probe request')
        request, = matches
        payload = bytes.fromhex(request['payload'])
        # iputils ping reserves the first timeval bytes, then fills from the supplied pattern.
        pattern = bytes.fromhex(exchange['nonce'])
        require(len(payload) == exchange['size'] and payload[16:] ==
                (pattern * ((len(payload) + len(pattern) - 1) // len(pattern)))[:len(payload)-16],
                'probe nonce payload differs')
        identity = (request['sequence'], request['payload'])
        namespace_identifier = None
        for kind in (8, 0):
            source, destination = exchange['request'] if kind == 8 else exchange['request'][::-1]
            physical_match = [(index, row) for index, row in enumerate(physical)
                              if row['protocol'] == 1 and row['type'] == kind and row['code'] == 0
                              and row['bytes'] == request['bytes'] and row['source'] == source
                              and row['destination'] == destination
                              and row['identifier'] == request['identifier']
                              and (row['sequence'], row['payload']) == identity]
            require(len(physical_match) == 1, 'missing/ambiguous physical request/reply identity')
            outside_index, outside = physical_match[0]
            outward = source == endpoint
            peer = destination if outward else source
            queued_tuple = ('10.0.0.2', peer) if outward else (peer, '10.0.0.2')
            bypass_tuple = (('10.0.0.1', peer) if kind == 8 else ('10.0.0.1', '10.0.0.2')) \
                if outward else (('10.0.0.2', '10.0.0.1') if kind == 8
                                  else (peer, '10.0.0.1'))
            # Determine legs by the fixed graph and full probe fields before examining IDs.
            # A different ID must never make an otherwise ambiguous leg disappear.
            tun_match = [(index, row) for index, row in enumerate(tun)
                         if row['protocol'] == 1 and row['type'] == kind and row['code'] == 0
                         and row['bytes'] == outside['bytes']
                         and (row['sequence'], row['payload']) == identity]
            queued = [(index, row) for index, row in tun_match
                      if (row['source'], row['destination']) == queued_tuple]
            bypass = [(index, row) for index, row in tun_match
                      if (row['source'], row['destination']) == bypass_tuple]
            require(len(tun_match) == 2 and len(queued) == len(bypass) == 1,
                    'missing/ambiguous queued or namespace probe leg')
            queued_index, queued = queued[0]
            bypass_index, bypass = bypass[0]
            require(outside_index not in used_physical and queued_index != bypass_index
                    and not {queued_index, bypass_index}.intersection(used_tun),
                    'probe capture row reused across packet bindings')
            used_physical.add(outside_index)
            used_tun.update((queued_index, bypass_index))
            require(queued['identifier'] == outside['identifier'],
                    'queue-facing identifier differs from the physical probe')
            if namespace_identifier is None:
                namespace_identifier = bypass['identifier']
            require(bypass['identifier'] == namespace_identifier,
                    'namespace request/reply identifier differs')
            require((bypass['time_ms'] <= queued['time_ms'] <= outside['time_ms'])
                    if outward else
                    (outside['time_ms'] <= queued['time_ms'] <= bypass['time_ms']),
                    'TUN hairpin/physical packet order differs')
            direction = 'uplink' if outward else 'downlink'
            expected.append((direction, outside, queued, bypass))
    require(sum(row['protocol'] == 1 for row in physical) == len(expected)
            and len(tun) == len(used_tun) == 2 * len(expected),
            'unexpected or duplicate data-plane packet')
    return expected


def _queue_paths(raw_files, expected, before_guard, after_guard, window):
    outside = {}
    for direction in ('uplink', 'downlink'):
        arrivals, departures = queue(raw_files[direction+'.log'], direction)
        selected, context = [], []
        start, end = window
        for arrival, departure in zip(arrivals, departures):
            require(not any(arrival['time_ms'] - 1 <= boundary <= departure['time_ms'] + 1
                            for boundary in window), 'queue pair straddles proof boundary')
            if start < arrival['time_ms'] < end:
                selected.append((arrival, departure))
            else:
                context.append({'arrival_ms': arrival['time_ms'],
                                'departure_ms': departure['time_ms'], 'bytes': arrival['bytes']})
        outside[direction] = context
        traffic = sorted([row for name, *row in expected if name == direction],
                         key=lambda row: row[0]['time_ms'])
        require(len(selected) == len(traffic), 'extra/missing native queue arrival')
        for (_outside, inside, bypass), (arrival, departure) in zip(traffic, selected):
            before, after = (bypass, inside) if direction == 'uplink' else (inside, bypass)
            # CLOCK_REALTIME millisecond floors permit only one millisecond at each edge.
            require(before['time_ms'] - 1 <= arrival['time_ms']
                    <= departure['time_ms'] <= after['time_ms'] + 1
                    and arrival['bytes'] == departure['bytes']
                    == before['bytes'] + QUEUE_FRAMING['tun_pi_bytes'],
                    'ambiguous clock/direction/once-through queue correlation')
            require(departure['time_ms'] + 1 < before_guard['start_ms']
                    or arrival['time_ms'] - 1 > after_guard['end_ms'],
                    'management transfer entered a replay queue')
    return outside


def _management_flow(physical, observation, management, before_guard, after_guard):
    client, client_port, server, server_port = management['connection']
    require(client in observation['management'] and server == observation['endpoint']
            and server_port == 22, 'SSH transfer used an unadmitted management peer')
    require(before_guard['start_ms'] <= before_guard['end_ms'] <= management['start_ms']
            <= management['end_ms'] <= after_guard['start_ms'] <= after_guard['end_ms'],
            'management guard clocks are ambiguous')
    require(all(row['protocol'] == 1 or
                (row['source'] in observation['management'] and row['destination'] == server
                 and row['destination_port'] == 22) or
                (row['destination'] in observation['management'] and row['source'] == server
                 and row['source_port'] == 22) for row in physical),
            'unexpected captured management TCP flow')
    flow = [row for row in physical if row['protocol'] == 6
            and (row['source'], row['source_port'], row['destination'], row['destination_port'])
            == (server, server_port, client, client_port) and row['data_bytes'] > 0
            and management['start_ms'] - 1 <= row['time_ms'] <= after_guard['end_ms'] + 1]
    require(sum(row['data_bytes'] for row in flow) >= management['bytes']
            and before_guard['counters'] == after_guard['counters'],
            'management transfer lacks physical SSH data or bypassed data-FORWARD counters')
    return flow


def _forward_counts(observation, expected):
    start, end = observation['proof_start']['counters'], observation['proof_end']['counters']
    for key, (packets_before, bytes_before) in start.items():
        count, length = end[key]
        source, destination, _incoming, _outgoing = key
        peer = destination if source == '10.0.0.2' else source
        rows = [outside for _name, outside, _inside, _bypass in expected
                if peer in (outside['source'], outside['destination'])
                and ((source == '10.0.0.2') == (outside['destination'] == peer))]
        require((count - packets_before, length - bytes_before) ==
                (len(rows), sum(row['bytes'] for row in rows)), 'FORWARD packet/byte delta differs')


def _unicast_mac(value):
    return (isinstance(value, str)
            and re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', value) is not None
            and value != '00:00:00:00:00:00' and not int(value[:2], 16) & 1)


def _physical_identity(observation):
    snapshots = observation.get('physical_interface')
    require(isinstance(snapshots, dict) and set(snapshots) == {'before', 'after'},
            'native physical interface identity is required')
    before, after = snapshots['before'], snapshots['after']
    require(isinstance(before, dict) and before == after
            and set(before) == {'ifname', 'ifindex', 'mac'}
            and isinstance(before['ifname'], str)
            and re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', before['ifname']) is not None
            and isinstance(before['ifindex'], int) and not isinstance(before['ifindex'], bool)
            and before['ifindex'] > 0
            and _unicast_mac(before['mac']), 'unknown or changed physical interface identity')
    return before


def _foreign_group_context(row, own_mac, bound_ips):
    """Classify positively foreign group frames, without granting a nonreceipt proof."""
    ethernet = row.get('ethernet')
    return (row['linktype'] == 1 and ethernet is not None
            and _unicast_mac(ethernet['source']) and ethernet['source'] != own_mac
            and ethernet['destination'] != own_mac
            and int(ethernet['destination'][:2], 16) & 1
            and not bound_ips.intersection((row['source'], row['destination'])))


def _selected_targets(targets, observation, exchanges):
    """Bind the configured route set to both initiators and the exact owned counter peers."""
    require(isinstance(targets, (tuple, list)) and targets
            and all(isinstance(value, str) for value in targets), 'missing selected route targets')
    endpoint = observation['endpoint']
    require(len(set(targets)) == len(targets) and all(
        str(ipaddress.IPv4Address(value)) == value
        and value not in {endpoint, '10.0.0.1', '10.0.0.2', *observation['management']}
        for value in targets), 'invalid selected route targets')
    expected = sorted((source, destination) for peer in targets
                      for source, destination in ((endpoint, peer), (peer, endpoint)))
    require(sorted(tuple(row['request']) for row in exchanges) == expected,
            'selected routes differ from bidirectional probe coverage')
    keys = observation['proof_start']['counters']
    require(len(keys) == 2 * len(targets) and {
        destination if source == '10.0.0.2' else source
        for source, destination, _incoming, _outgoing in keys} == set(targets),
        'selected routes differ from owned FORWARD peers')
    return set(targets)


def _offpath_context(row, identity, observation, targets):
    """Identify only ordinary addressed IPv4 traffic on the owned physical interface."""
    if (row['ip_version'] != 4 or not row.get('plain_ipv4')
        or row['protocol'] not in (1, 6, 17) or row.get('ethernet') is None):
        return False
    endpoint = observation['endpoint']
    addresses = {row['source'], row['destination']}
    if endpoint not in addresses or len(addresses) != 2 or addresses & (
            targets | {'10.0.0.1', '10.0.0.2'}):
        return False
    outward = row['source'] == endpoint
    peer = row['destination'] if outward else row['source']
    ip = ipaddress.IPv4Address(peer)
    network = ipaddress.IPv4Network(observation['endpoint_network'])
    require(ipaddress.IPv4Address(endpoint) in network, 'endpoint network differs')
    if (ip.is_multicast or ip.is_unspecified or ip.is_reserved or ip.is_loopback
        or ip in (network.network_address, network.broadcast_address)):
        return False
    ethernet = row['ethernet']
    if (not _unicast_mac(ethernet['source']) or not _unicast_mac(ethernet['destination'])
        or (ethernet['source'] if outward else ethernet['destination']) != identity['mac']
        or (ethernet['destination'] if outward else ethernet['source']) == identity['mac']):
        return False
    # Preserve the existing endpoint SSH-server predicate, including the measured tuple.
    return not (row['protocol'] == 6 and peer in observation['management']
                and row['source_port' if outward else 'destination_port'] == 22)


def prove(raw_files, observation, exchanges, management, before_guard, after_guard, *,
          targets=None):
    """Prove only the finite observed ICMP exchanges and actual management SSH flow."""
    # Keep the three independently captured native domains explicit at this boundary.
    # pylint: disable=too-many-positional-arguments
    physical = packets(raw_files['physical.pcap'], physical_context=targets is not None)
    tun = packets(raw_files['tun.pcap'])
    identity = _physical_identity(observation)
    require(observation.get('queue_framing') == QUEUE_FRAMING, 'unqualified native queue framing')
    window = observation['proof_start']['end_ms'], observation['proof_end']['end_ms']
    start, end = window
    require(observation['before']['end_ms'] <= start < before_guard['start_ms']
            <= after_guard['end_ms'] <= end <= observation['after']['start_ms'],
            'proof window is outside attached capture or management boundaries')
    context = {'scope': 'unqualified_context'}
    for name, rows in (('physical', physical), ('tun', tun)):
        context[name] = [{key: value for key, value in row.items() if key != 'payload'}
                         for row in rows if not start <= row['time_ms'] <= end]
    physical = [row for row in physical if start <= row['time_ms'] <= end]
    tun = [row for row in tun if start <= row['time_ms'] <= end]
    bound_ips = {observation['endpoint'], *observation['management']}
    bound_ips.update(address for exchange in exchanges for address in exchange['request'])
    shared_link = [row for row in physical
                   if _foreign_group_context(row, identity['mac'], bound_ips)]
    physical = [row for row in physical
                if not _foreign_group_context(row, identity['mac'], bound_ips)]
    offpath = []
    if targets is not None:
        selected = _selected_targets(targets, observation, exchanges)
        require(all(row['ip_version'] == 4 and row.get('plain_ipv4') for row in physical),
                'ambiguous physical IPv4 traffic inside selected-route window')
        offpath = [row for row in physical
                   if _offpath_context(row, identity, observation, selected)]
        physical = [row for row in physical
                    if not _offpath_context(row, identity, observation, selected)]
    require(all(row['ip_version'] == 4 and row['supported_probe'] for row in physical + tun),
            'unsupported or extra L3 traffic inside finite proof window')
    expected = _icmp_paths(physical, tun, exchanges, observation['endpoint'])
    context['queue'] = _queue_paths(raw_files, expected, before_guard, after_guard, window)
    flow = _management_flow(physical, observation, management, before_guard, after_guard)
    _forward_counts(observation, expected)
    result = {'scope': 'finite_observed_exchanges_and_management_flow_only',
            'window': {'start_ms': start, 'end_ms': end}, 'outside_window': context,
            'physical_interface': observation['physical_interface'],
            'shared_link_context': {
                'scope': 'unqualified_shared_link_context',
                'physical': [{key: value for key, value in row.items() if key != 'payload'}
                             for row in shared_link],
                'limits': 'L2/IP scope only; no authentication, nonreceipt, '
                          'absence-of-effects or network-exclusivity proof.',
            },
            'queue_framing': dict(QUEUE_FRAMING),
            'icmp_packets': len(expected), 'management_physical_packets': len(flow),
            'packet_bindings': [{
                'direction': direction, 'icmp_type': outside['type'],
                'identifier': outside['identifier'], 'sequence': outside['sequence'],
                'queued_identifier': inside['identifier'],
                'namespace_identifier': bypass['identifier'],
                'payload_sha256': hashlib.sha256(bytes.fromhex(outside['payload'])).hexdigest(),
                'physical_packet_sha256': outside['packet_sha256'],
                'queued_tun_packet_sha256': inside['packet_sha256'],
                'bypass_tun_packet_sha256': bypass['packet_sha256'],
                'physical': [outside[key] for key in ('source', 'destination', 'time_ms')],
                'queued_tun': [inside[key] for key in ('source', 'destination', 'time_ms')],
                'bypass_tun': [bypass[key] for key in ('source', 'destination', 'time_ms')],
            } for direction, outside, inside, bypass in expected],
            'raw_sha256': {name: hashlib.sha256(raw).hexdigest()
                           for name, raw in raw_files.items()}}
    if targets is not None:
        result['physical_scope'] = {'policy': 'selected-routes-v1', 'targets': sorted(selected)}
        result['offpath_physical_context'] = {
            'scope': 'unqualified_offpath_physical_context',
            'physical': [{key: value for key, value in row.items() if key != 'payload'}
                         for row in offpath],
            'limits': 'Observed L2/IP route scope only; no process attribution, authentication, '
                      'absence-of-effects, clock or network-exclusivity proof.',
        }
    return result
