"""Exact kernel TC fields and bounded read-only netlink collection."""

import base64
import struct
import unittest
from unittest.mock import patch

from modules.infrastructure.qemu import tc_observation as native


def attribute(kind, payload):
    """One native aligned rtnetlink attribute fixture."""
    length = len(payload) + 4
    return struct.pack('=HH', length, kind) + payload + b'\0' * (-length % 4)


def record(kind, options, *, handle=0x10001, parent=0x10000, interface=2, info=0):
    """One traffic-control message body without netlink transport headers."""
    return (struct.pack('=BBHiIII', 0, 0, 0, interface, handle, parent, info)
            + attribute(1, kind.encode() + b'\0') + attribute(2, options))


def htb(rate=901250, ceil=901250):
    """HTB defaults with exact bytes/second, without lossy printed rate units."""
    spec = lambda value: struct.pack('=BBHhHI', 3, 1, 0, -1, 0, value)
    return attribute(1, spec(rate) + spec(ceil) + struct.pack('=IIIII', 100, 100, 1600, 0, 0))


class TcObservationTests(unittest.TestCase):
    """Preserve exact values and reject malformed or incomplete native replies."""

    def test_htb_exact_rate_ceil_and_64bit_overrides(self):
        """Rates differing by one byte must not collapse to the same printed value."""
        first = native.decode(record('htb', htb()), 2)
        second = native.decode(record('htb', htb(901251)), 2)
        self.assertEqual(first['rate_bytes_per_second'], 901250)
        self.assertEqual(second['rate_bytes_per_second'], 901251)
        self.assertEqual(first['ceil_bytes_per_second'], 901250)
        large = 2**33
        options = htb(2**32 - 1, 2**32 - 1) + attribute(8, b'')
        options += attribute(6, struct.pack('=Q', large)) + attribute(8, b'')
        options += attribute(7, struct.pack('=Q', large + 1))
        decoded = native.decode(record('htb', options), 2)
        self.assertEqual(decoded['rate_bytes_per_second'], large)
        self.assertEqual(decoded['ceil_bytes_per_second'], large + 1)

    def test_netem_exposes_actual_nanoseconds_and_legacy_ticks(self):
        """The kernel's 64ns legacy conversion differs from arbitrary ms tolerance."""
        options = struct.pack('=IIIIII', 117187, 1000, 0, 0, 0, 15625)
        options += attribute(10, struct.pack('=q', 7499968))
        options += attribute(11, struct.pack('=q', 1000000))
        decoded = native.decode(record('netem', options, handle=0x100000,
                                       parent=0x10001), 2)
        self.assertEqual(decoded['delay_ns'], 7499968)
        self.assertEqual(decoded['jitter_ns'], 1000000)
        self.assertEqual(decoded['legacy_delay_ticks'], 117187)
        self.assertEqual(decoded['limit_packets'], 1000)

    def test_malformed_attributes_duplicates_and_other_interface_fail(self):
        """Only complete unambiguous same-interface fields receive decoded identities."""
        valid = record('htb', htb())
        bad = (valid[:-1], valid + attribute(1, b'htb\0'), valid[:20] + b'\x02\0\x01\0')
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                native.decode(raw, 2)
        with self.assertRaisesRegex(ValueError, 'interface'):
            native.decode(valid, 3)

    def test_multipart_dump_requires_kernel_sender_matching_sequence_and_done(self):
        """Truncation, interrupted dumps, malformed/error replies fail closed."""
        def packet(kind, payload=b'', *, flags=2, seq=1):
            return struct.pack('=IHHII', len(payload) + 16, kind, flags, seq, 0) + payload

        body = record('htb', htb())
        foreign = record('htb', htb(), interface=3)
        good = [(packet(40, foreign) + packet(40, body) +
                 packet(3, struct.pack('=i', 0)), [], 0, (0, 0))]
        fake = unittest.mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.recvmsg.side_effect = good
        with patch.object(native.socket, 'socket', return_value=fake):
            self.assertEqual(native.dump(42, 2), [base64.b64encode(body).decode()])
        for replies in (
            [(packet(40, body, seq=2), [], 0, (0, 0))],
            [(packet(40, body), [], 0, (99, 0))],
            [(packet(40, body), [], native.socket.MSG_TRUNC, (0, 0))],
            [(packet(3, struct.pack('=i', 0), flags=2 | 16), [], 0, (0, 0))],
            [(packet(2, struct.pack('=i', -1)), [], 0, (0, 0))],
            [(packet(3, struct.pack('=i', -5)), [], 0, (0, 0))],
            [(b'\x01', [], 0, (0, 0))],
        ):
            fake.recvmsg.side_effect = replies
            with self.subTest(replies=replies), patch.object(native.socket, 'socket',
                    return_value=fake), self.assertRaises(ValueError):
                native.dump(42, 2)
