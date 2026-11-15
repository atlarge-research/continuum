"""Bounded read-only Linux TC dumps; also executed standalone in admitted guests.

Wire layouts follow Linux UAPI rtnetlink.h/pkt_sched.h. Preserve complete raw
message bodies; decoded fields are selected policy observations, not all policy.
"""

import base64
import json
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time


def attributes(raw, *, padding=None):
    """Decode aligned unique rtnetlink attributes without dropping unknown bytes."""
    result = {}
    while raw:
        if len(raw) < 4:
            raise ValueError('Truncated TC attribute')
        size, kind = struct.unpack_from('=HH', raw)
        if kind & 0x4000:
            raise ValueError('Unexpected network-byte-order TC field')
        kind &= 0x3fff  # NLA_F_NESTED is a container flag, not its attribute ID.
        aligned = (size + 3) & ~3
        if size < 4 or aligned > len(raw) or (kind in result and kind != padding):
            raise ValueError('Invalid or duplicate TC attribute')
        if kind == padding:
            if size != 4:
                raise ValueError('Invalid TC padding attribute')
        else:
            result[kind] = raw[4:size]
        raw = raw[aligned:]
    return result


def _value(raw, fmt):
    if len(raw) != struct.calcsize(fmt):
        raise ValueError('Invalid native TC field size')
    return struct.unpack(fmt, raw)[0]


def decode(raw, interface):
    """Decode identity and exact HTB/netem fields from one retained kernel body."""
    if len(raw) < 20:
        raise ValueError('Truncated TC message')
    family, pad, reserved, index, handle, parent, info = struct.unpack_from('=BBHiIII', raw)
    if index != interface or family or pad or reserved:
        raise ValueError(f'TC interface/header differs: expected={interface}, '
                         f'observed={(family, pad, reserved, index)}')
    attrs = attributes(raw[20:], padding=9)
    kind = attrs[1]
    if not kind.endswith(b'\0') or b'\0' in kind[:-1]:
        raise ValueError('Invalid TC kind')
    result = {'kind': kind[:-1].decode('ascii'), 'interface_index': index,
              'handle': handle, 'parent': parent, 'info': info}
    options = attrs.get(2, b'')
    if result['kind'] == 'htb':
        nested = attributes(options, padding=8)
        if 1 in nested:
            parms = nested[1]
            if len(parms) != 44:
                raise ValueError('Invalid HTB parameters')
            result.update(
                rate_bytes_per_second=_value(nested[6], '=Q') if 6 in nested else
                struct.unpack_from('=I', parms, 8)[0],
                ceil_bytes_per_second=_value(nested[7], '=Q') if 7 in nested else
                struct.unpack_from('=I', parms, 20)[0],
                rate_linklayer=parms[1], ceil_linklayer=parms[13],
                rate_overhead=struct.unpack_from('=H', parms, 2)[0],
                ceil_overhead=struct.unpack_from('=H', parms, 14)[0],
                rate_mpu=struct.unpack_from('=H', parms, 6)[0],
                ceil_mpu=struct.unpack_from('=H', parms, 18)[0],
                buffer_ticks=struct.unpack_from('=I', parms, 24)[0],
                cbuffer_ticks=struct.unpack_from('=I', parms, 28)[0],
                quantum_bytes=struct.unpack_from('=I', parms, 32)[0],
                level=struct.unpack_from('=I', parms, 36)[0],
                priority=struct.unpack_from('=I', parms, 40)[0],
            )
            if set(nested) - {1, 6, 7, 8}:
                raise ValueError('Unsupported HTB class options')
        elif 2 in nested:
            if len(nested[2]) != 20 or set(nested) - {2, 5, 8, 9}:
                raise ValueError('Unsupported HTB root options')
            version, ratio, default, debug, packets = struct.unpack('=IIIII', nested[2])
            result.update(version=version, r2q=ratio, default=default, debug=debug,
                          direct_packets=packets,
                          direct_qlen=_value(nested[5], '=I') if 5 in nested else None,
                          offload=9 in nested)
        else:
            raise ValueError('Missing HTB parameters')
    elif result['kind'] == 'netem':
        if len(options) < 24:
            raise ValueError('Truncated netem parameters')
        delay, limit, loss, gap, duplicate, jitter = struct.unpack_from('=IIIIII', options)
        nested = attributes(options[24:], padding=9)
        result.update(legacy_delay_ticks=delay, legacy_jitter_ticks=jitter,
                      delay_ns=_value(nested[10], '=q') if 10 in nested else delay * 64,
                      jitter_ns=_value(nested[11], '=q') if 11 in nested else jitter * 64,
                      limit_packets=limit, loss=loss, gap=gap, duplicate=duplicate,
                      option_bytes={str(key): value.hex() for key, value in nested.items()})
    return result


def dump(request, interface):
    """Read one finite complete kernel multipart qdisc/class dump, without mutations."""
    if request not in (38, 42):
        raise ValueError('Only read-only TC dumps are supported')
    body = struct.pack('=BBHiIII', socket.AF_UNSPEC, 0, 0, interface, 0, 0, 0)
    message = struct.pack('=IHHII', 16 + len(body), request, 0x301, 1, 0) + body
    rows, size, messages = [], 0, 0
    deadline = time.monotonic() + 5
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as channel:
        channel.bind((0, 0))
        channel.sendto(message, (0, 0))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('TC dump exceeded its deadline')
            channel.settimeout(remaining)
            raw, _ancillary, flags, sender = channel.recvmsg(65536)
            size += len(raw)
            if (sender != (0, 0) or flags & socket.MSG_TRUNC or size > 1024 * 1024
                or not raw):
                raise ValueError('Truncated, foreign or oversized TC dump')
            while raw:
                if len(raw) < 16:
                    raise ValueError('Truncated netlink header')
                length, kind, options, sequence, _pid = struct.unpack_from('=IHHII', raw)
                aligned = (length + 3) & ~3
                if length < 16 or aligned > len(raw) or sequence != 1 or options & 16:
                    raise ValueError('Invalid or interrupted netlink reply')
                payload, raw = raw[16:length], raw[aligned:]
                if kind == 3:
                    if raw or (payload and _value(payload, '=i') != 0):
                        raise ValueError('Failed TC dump completion')
                    return rows
                messages += 1
                if kind != request - 2 or not options & 2 or messages > 1024:
                    raise ValueError('Unexpected or failed TC reply')
                if len(payload) < 20:
                    raise ValueError('Truncated TC message')
                # Older kernels ignore the requested interface for qdisc dumps.
                # Consume the bounded complete dump, retaining only the exact index.
                if struct.unpack_from('=i', payload, 4)[0] != interface:
                    continue
                decode(payload, interface)
                rows.append(base64.b64encode(payload).decode('ascii'))


def observe(interface):
    """Bind complete raw kernel observations to one explicit existing interface."""
    if not isinstance(interface, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', interface):
        raise ValueError('Invalid TC interface')
    index = socket.if_nametoindex(interface)
    version = subprocess.run(['tc', '-V'], check=True, capture_output=True, timeout=3)
    if version.stderr or len(version.stdout) > 4096:
        raise ValueError('Invalid tc version observation')
    return {'schema_version': 1, 'interface': interface, 'interface_index': index,
            'tc_version': version.stdout.decode('ascii').strip(),
            'psched': Path('/proc/net/psched').read_text(encoding='ascii').strip(),
            'qdisc': dump(38, index), 'class': dump(42, index)}


if __name__ == '__main__':
    print(json.dumps(observe(sys.argv[1]), sort_keys=True, separators=(',', ':')))
