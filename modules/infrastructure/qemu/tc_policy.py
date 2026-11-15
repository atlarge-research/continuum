"""Compare the generated QEMU policy's selected fields with native observations."""
# Exact integers exclude bools; conjunctions keep selected policy fields together.
# pylint: disable=unidiomatic-typecheck,too-many-boolean-expressions

import base64
import ipaddress
import re

from modules.infrastructure.qemu.tc_observation import decode


def legacy_ns(token, observed):
    """Model the admitted iproute2 5.5/5.15 microsecond→tick→kernel-ns conversion."""
    # See iproute2 tc_core.c/get_ticks and Linux pkt_sched.h PSCHED_TICKS2NS.
    # The v5.5.0 upstream SNAPSHOT.h names its release "200127".
    if not re.fullmatch(r'tc utility, iproute2-(?:5\.(?:5|15)\.0|ss200127)(?:, [^\n]+)?',
                        observed['tc_version']):
        raise ValueError('Unqualified tc timing conversion version')
    if not re.fullmatch(r'[0-9a-f]{8}(?: [0-9a-f]{8}){3}', observed['psched']):
        raise ValueError('Invalid native scheduler conversion')
    numerator, denominator, resolution, _frequency = (
        int(value, 16) for value in observed['psched'].split())
    if not numerator or not denominator or not resolution:
        raise ValueError('Invalid native scheduler conversion')
    if resolution == 1000000000:
        numerator = denominator
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?ms', token):
        raise ValueError('Unexpected generated delay unit')
    micros = int(float(token[:-2]) * 1000)
    factor = numerator / denominator * (resolution / 1000000)
    ticks = int(micros * factor)
    if not 0 <= micros < 2**32 or not 0 <= ticks < 2**32:
        raise ValueError('Generated delay exceeds native timing range')
    return ticks * 64


def parse_handle(text):
    """Convert a native/generated hexadecimal TC handle without losing its minor ID."""
    major, minor = text.split(':')
    return int(major, 16) << 16 | int(minor or '0', 16)


def _expected(commands, observed):
    classes, netems, filters = {}, {}, []
    for argv in commands:
        if argv[:4] == ('sudo', 'tc', 'class', 'add'):
            class_id = parse_handle(argv[argv.index('classid') + 1])
            rate = argv[argv.index('rate') + 1]
            if not rate.endswith('mbit'):
                raise ValueError('Unexpected generated bandwidth unit')
            classes[class_id] = int(float(rate[:-4]) * 1000000 / 8)
        elif argv[:4] == ('sudo', 'tc', 'filter', 'add'):
            filters.append((int(argv[argv.index('prio') + 1]),
                            parse_handle(argv[argv.index('flowid') + 1]),
                            str(ipaddress.IPv4Interface(argv[-1]).ip)))
        elif 'netem' in argv:
            offset = argv.index('delay') + 1
            delay = legacy_ns(argv[offset], observed)
            jitter = legacy_ns(argv[offset + 1], observed) if len(argv) > offset + 1 else 0
            netems[parse_handle(argv[argv.index('handle') + 1])] = (
                parse_handle(argv[argv.index('parent') + 1]), delay, jitter)
    return classes, netems, sorted(filters)


def filter_rules(raw):
    """Admit only the renderer's complete u32 scaffold and exact IPv4 destination keys."""
    headings, tables, rules, identities = set(), {}, [], set()
    pending = None
    prefix = r'filter parent 1: protocol ip pref ([1-9][0-9]*) u32 chain 0'
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if pending is not None:
            match = re.fullmatch(r'match ([0-9a-f]{8})/ffffffff at 16', line)
            if not match:
                raise ValueError('Extra or unsupported u32 selector/action')
            address = str(ipaddress.IPv4Address(int(match[1], 16)))
            rules.append((*pending, address))
            pending = None
            continue
        match = re.fullmatch(prefix, line)
        if match:
            priority = int(match[1])
            if priority in headings:
                raise ValueError('Duplicate u32 heading')
            headings.add(priority)
            continue
        match = re.fullmatch(prefix + r' fh ([0-9a-f]+): ht divisor 1', line)
        if match:
            priority = int(match[1])
            if priority not in headings or priority in tables or match[2] in tables.values():
                raise ValueError('Invalid u32 table topology')
            tables[priority] = match[2]
            continue
        match = re.fullmatch(prefix + r' fh ([0-9a-f]+)::([0-9a-f]+) order ([0-9]+) '
                             r'key ht ([0-9a-f]+) bkt 0 flowid (1:[0-9a-f]+) not_in_hw', line)
        if not match:
            raise ValueError('Extra or unsupported u32 filter')
        priority = int(match[1])
        identity = (match[2], match[3])
        if (tables.get(priority) != match[2] or match[2] != match[5]
            or int(match[3], 16) != int(match[4]) or identity in identities):
            raise ValueError('Invalid u32 rule identity')
        identities.add(identity)
        pending = priority, parse_handle(match[6])
    if pending is not None or headings != tables.keys() or headings != {r[0] for r in rules}:
        raise ValueError('Incomplete u32 filters')
    return sorted(rules)


def _rows(observed, kind):
    rows = [decode(base64.b64decode(raw, validate=True), observed['interface_index'])
            for raw in observed[kind]]
    if len({row['handle'] for row in rows}) != len(rows):
        raise ValueError('Duplicate native TC identities')
    return {row['handle']: row for row in rows}


def compare(commands, interface, observed, filters):
    """Verify exact selected rate/delay/destination fields; expose observation limits."""
    if (not isinstance(observed, dict) or type(observed.get('schema_version')) is not int
        or observed['schema_version'] != 1 or observed.get('interface') != interface
        or type(observed.get('interface_index')) is not int or observed['interface_index'] <= 0):
        raise ValueError('Native TC interface identity differs')
    classes, netems, expected_filters = _expected(commands, observed)
    actual_classes, qdiscs = _rows(observed, 'class'), _rows(observed, 'qdisc')
    if actual_classes.keys() != classes.keys() or qdiscs.keys() != {0x10000, *netems}:
        raise ValueError('Native TC class/qdisc set differs')
    root = qdiscs[0x10000]
    if (root['kind'] != 'htb' or root['parent'] != 0xffffffff
        or root['version'] >> 16 != 3 or root['r2q'] != 10 or root['default'] != 0
        or root['debug'] != 0 or root['offload']):
        raise ValueError('Native HTB root differs')
    for handle, rate in classes.items():
        row = actual_classes[handle]
        leaf = next((key for key, value in netems.items() if value[0] == handle), 0)
        if (row['kind'] != 'htb' or row['parent'] != 0xffffffff
            or row['info'] != leaf
            or row['rate_bytes_per_second'] != rate or row['ceil_bytes_per_second'] != rate
            or row['priority'] != 0 or row['level'] != 0
            or any(row[key] != 0 for key in ('rate_overhead', 'ceil_overhead',
                                           'rate_mpu', 'ceil_mpu'))
            or row['rate_linklayer'] != 1 or row['ceil_linklayer'] != 1):
            raise ValueError('Native HTB class policy differs')
    for handle, (parent, delay, jitter) in netems.items():
        row = qdiscs[handle]
        if (row['kind'] != 'netem' or row['parent'] != parent or row['delay_ns'] != delay
            or row['jitter_ns'] != jitter or row['limit_packets'] != 1000
            or any(row[key] for key in ('loss', 'gap', 'duplicate'))):
            raise ValueError('Native netem policy differs')
        for key, value in row['option_bytes'].items():
            # Kernel dump emits default-zero correlation/reorder/corruption/ECN;
            # latency/jitter have already been compared exactly above.
            if key not in {'1', '3', '4', '6', '7', '9', '10', '11'} or (
                key not in {'9', '10', '11'} and any(bytes.fromhex(value))
            ):
                raise ValueError('Extra or unsupported netem policy')
            sizes = {'1': 12, '3': 8, '4': 8, '6': 16, '7': 4, '9': 0, '10': 8, '11': 8}
            if len(bytes.fromhex(value)) != sizes[key]:
                raise ValueError('Invalid netem policy field size')
    if filter_rules(filters) != expected_filters:
        raise ValueError('Native destination rules differ')
    return {'status': 'passed_selected_policy_fields',
            'classes': [actual_classes[key] for key in sorted(actual_classes)],
            'qdiscs': [qdiscs[key] for key in sorted(qdiscs)],
            'destination_rules': expected_filters,
            'limits': 'Point observations of selected fields; distribution table identity '
                      'unobserved. HTB burst/quantum and direct queue capacity are retained '
                      'native defaults, not explicit configured allocations. No continuous '
                      'policy or achieved-throughput guarantee.'}
