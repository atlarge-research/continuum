"""Canonical pinned replay inputs and portable lock boundaries, without guest effects."""

# Literal artifact pins are independent expectations; sharing the production table hides swaps.
# pylint: disable=duplicate-code

from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict
import hashlib
import json
from pathlib import Path
import unittest

from input.configuration.infrastructure_schema_validation import validate_network
from input.configuration.resolved_lock import load_lock, prepare_lock, write_lock
from tests.unit import test_resolved_lock as lock_fixture


BUILTINS = {
    '4g_us_verizon_mahimahi': (
        'Verizon-LTE-driving',
        '669840f626966d7490a27629d4227eb2a866d40f104a6217c53b3f4b5a207d1f',
        '79f1860b7b195496d7d388d090edb3eaa9cecbbdfb489bf4a5a73d95d8c2e7ce'),
    'lte_nl_kpn_mahimahi': (
        'KPN_4G', '65dcdd52a5fd1f4710c8138fa1422b5dd4fa0dd97a74774c860ad7461c331c46',
        '7d3723265e86b2eaf3a9d3b51a0beece842d84d4df7e1bf25bb675b2f62c6a5e'),
    '5g_nl_kpn_mahimahi': (
        'KPN_5G', '2ef493f43d57443c6846cbee871c0d2a6dcff1dd72ced249997894289a04fd13',
        'ae9caa1e6d77614fd43fb774356092b9d96ba8b8b9b3df5c7eb398c5260ec228'),
    '5g_obstacled_nl_kpn_mahimahi': (
        'KPN_5G_low_band',
        'b055fb26b31049bdd4d8fb5154d5522e8fc7e308490929afb3f721c5f7860bd3',
        'c7f294b8a58fa81476fa14cd2bb9fec62cabc89bc7e13420153699f0a85749ac'),
    'evdo_us_verizon_mahimahi': (
        'Verizon-EVDO-driving',
        '6055d60d234030035f59475dc1d39d99e7c2817b9fa5d485f1f0710b1aae2075',
        '60c9cd7b5d8be7d89d3807052a043f54787958f04cfd4c6c16fcdac6e2c3b9da'),
}


class ReplayConfigurationTests(unittest.TestCase):
    """Trace selection cannot disappear, change direction or depend on live input files."""

    def setUp(self):
        self.fixture = lock_fixture.ResolvedLockTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.network = self.fixture.source['infrastructure']['network']
        self.network.update(emulation=True, overrides={})

    @staticmethod
    def custom_pair():
        """Explicit coordinator inputs intentionally absent from disk during offline replay."""
        return {'uplink': {'path': 'traces/up.trace', 'sha256': 'sha256:'+'a'*64},
                'downlink': {'path': 'traces/down.trace', 'sha256': 'sha256:'+'b'*64}}

    def test_all_fixed_presets_materialize_exact_pins_and_survive_lock_replay(self):
        """The actual ten recovered checksums and directional guest paths enter each lock."""
        for preset, (stem, up, down) in BUILTINS.items():
            with self.subTest(preset=preset):
                self.network['wireless_preset'] = preset
                original = self.fixture.resolve()
                pair = getattr(original.infrastructure.network, 'trace_pair', None)
                self.assertIsNotNone(pair)
                self.assertEqual(asdict(pair), {
                    'uplink': {'path': f'/home/mahimahi/traces/{stem}.up', 'sha256': 'sha256:'+up},
                    'downlink': {'path': f'/home/mahimahi/traces/{stem}.down',
                                 'sha256': 'sha256:'+down},
                })
                target = self.fixture.root/(preset+'.lock.json')
                prepared = write_lock(target, original)
                settings = json.loads(prepared.serialized)['payload']['settings']
                self.assertEqual(settings['infrastructure']['network']['trace_pair'], asdict(pair))
                replayed, _ = load_lock(target)
                self.assertEqual(replayed, original)
                self.assertEqual(prepare_lock(replayed).serialized, prepared.serialized)
                with self.assertRaises(FrozenInstanceError):
                    pair.uplink.path = '/foreign'

    def test_custom_paths_are_coordinator_relative_and_lock_replay_needs_no_trace_files(self):
        """Planning remains offline while later runtime staging must verify actual bytes."""
        self.network.update(wireless_preset='custom_mahimahi', trace_pair=self.custom_pair())
        original = self.fixture.resolve()
        pair = original.infrastructure.network.trace_pair
        self.assertEqual(pair.uplink.path, str(self.fixture.root/'traces/up.trace'))
        self.assertFalse(Path(pair.uplink.path).exists())
        prepared = write_lock(self.fixture.lock_path, original)
        replayed, _ = load_lock(self.fixture.lock_path)
        self.assertEqual(replayed, original)
        self.assertEqual(prepare_lock(replayed).serialized, prepared.serialized)
        self.network['trace_pair']['downlink']['sha256'] = 'sha256:'+'c'*64
        changed = prepare_lock(self.fixture.resolve())
        self.assertNotEqual(changed.resume_fingerprint, prepared.resume_fingerprint)

    def test_fixed_pin_overrides_unknown_presets_and_disabled_replay_are_rejected(self):
        """Fixed names cannot silently select different data or inactive emulation."""
        invalid = [
            {'wireless_preset': 'unknown_mahimahi'},
            {'wireless_preset': 'custom_mahimahi'},
            {'wireless_preset': '4g_us_verizon_mahimahi', 'emulation': False},
            {'wireless_preset': '4g_us_verizon_mahimahi', 'trace_pair': self.custom_pair()},
            {'wireless_preset': '4g', 'trace_pair': self.custom_pair()},
        ]
        for changed in invalid:
            with self.subTest(changed=changed):
                self.fixture.source['infrastructure']['network'] = {
                    'emulation': True, 'overrides': {}, **changed}
                with self.assertRaisesRegex(ValueError, 'wireless_preset|trace_pair|emulation'):
                    self.fixture.resolve()

    def test_custom_pair_is_complete_strict_and_digest_pinned(self):
        """Malformed paths, missing directions and unpinned/extra fields fail in configuration."""
        pair = self.custom_pair()
        invalid = [None, {}, [], {'uplink': pair['uplink']}, {**pair, 'extra': True}]
        for key, value in (('path', ''), ('path', None), ('path', True), ('path', 'bad\x00path'),
                           ('sha256', 'a'*64), ('sha256', 'sha256:'+'A'*64),
                           ('sha256', True), ('sha256', 'sha256:123'), ('extra', 1)):
            changed = deepcopy(pair)
            changed['uplink'][key] = value
            invalid.append(changed)
        for value in invalid:
            with self.subTest(pair=value):
                self.network.update(wireless_preset='custom_mahimahi', trace_pair=value)
                with self.assertRaisesRegex(ValueError, 'trace_pair'):
                    self.fixture.resolve()

    def test_ordinary_and_legacy_network_contracts_remain_unchanged(self):
        """Ordinary locks omit trace metadata; legacy validation cannot silently discard it."""
        self.network['wireless_preset'] = '4g'
        prepared = prepare_lock(self.fixture.resolve())
        self.assertNotIn('trace_pair', json.loads(prepared.serialized)[
            'payload']['settings']['infrastructure']['network'])
        with self.assertRaisesRegex(ValueError, 'trace_pair'):
            validate_network({'emulation': True, 'wireless_preset': 'custom_mahimahi',
                              'trace_pair': self.custom_pair()}, Path('legacy.yaml'),
                             'infrastructure.network', set(), (), ())

    def test_rehashed_lock_cannot_silently_replace_a_directional_trace(self):
        """A valid outer checksum does not hide fixed-pin or recorded resume-contract drift."""
        for preset in ('custom_mahimahi', '4g_us_verizon_mahimahi'):
            with self.subTest(preset=preset):
                self.network.clear()
                self.network.update(emulation=True, wireless_preset=preset, overrides={})
                if preset == 'custom_mahimahi':
                    self.network['trace_pair'] = self.custom_pair()
                target = self.fixture.root/(preset+'.lock.json')
                prepared = write_lock(target, self.fixture.resolve())
                document = json.loads(prepared.serialized)
                network = document['payload']['settings']['infrastructure']['network']
                network['trace_pair']['uplink']['sha256'] = 'sha256:'+'c'*64
                encoded = json.dumps(document['payload'], sort_keys=True, separators=(',', ':'))
                document['payload_sha256'] = hashlib.sha256(encoded.encode()).hexdigest()
                target.write_text(json.dumps(document))
                with self.assertRaisesRegex(ValueError, 'trace_pair|recomputed'):
                    load_lock(target)
