"""Inert guest replay ownership, routing and recovery checks; never mutate a host network."""

# Native fixture callbacks run synchronously before their surrounding loop advances.
# pylint: disable=cell-var-from-loop

from copy import deepcopy
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from infrastructure import replay


RUN_ID = '12345678-1234-4234-8234-123456789abc'


def spec():
    """Provider-supplied layout includes both direct and routed data peers."""
    return {
        'invocation_id': RUN_ID, 'address': '172.20.1.8/24', 'interface': 'enp7s0',
        'targets': [{'address': '172.20.1.10', 'gateway': None},
                    {'address': '203.0.113.20', 'gateway': '172.20.1.1'}],
        'management_destinations': ['172.20.1.1'],
        'traces': {'uplink': {'path': '/home/mahimahi/traces/up', 'sha256': 'sha256:'+'a'*64},
                   'downlink': {'path': '/home/mahimahi/traces/down',
                                'sha256': 'sha256:'+'b'*64}},
        'expected_build_recipe': {
            'source_revision': '42c0e016778e1ad61617b33a7c6758e575599b5d',
            'patch_sha256': 'ac34c7fee63ab89faab14d1b9729777e020393554802403c2ed19bf1279478d5',
            'role_sha256': 'c'*64,
            'compiler_environment': {'CC': '/usr/bin/gcc-7', 'CXX': '/usr/bin/g++-7'},
        },
    }


class ReplayLifecycleTests(unittest.TestCase):
    """Exercise actual lifecycle logic with native process/network calls replaced by fixtures."""

    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.enterContext(patch.object(replay, 'RUNTIME_ROOT', self.root))
        self.context = replay.Replay(spec())
        self.context.directory.mkdir(mode=0o700)

    def test_route_pairs_use_provider_layout_and_exact_inverse_operations(self):
        """Use admitted routes rather than hardcoded guest devices or subnet assumptions."""
        pairs = self.context.routing_commands('tun7')
        additions = [command for command, _undo in pairs]
        self.assertIn(['ip', 'route', 'add', '172.20.1.0/24', 'dev', 'enp7s0',
                       'table', '200'], additions)
        self.assertIn(['ip', 'route', 'add', '203.0.113.20/32', 'via', '172.20.1.1',
                       'dev', 'enp7s0', 'table', '200'], additions)
        self.assertIn(['ip', 'route', 'add', '172.20.1.10/32', 'via', '10.0.0.2'], additions)
        for add, undo in pairs:
            if add[0] == 'ip':
                expected = ['del' if value == 'add' else value for value in add]
            else:
                expected = ['-D' if value in ('-A', '-I') else value for value in add]
                self.assertIn(self.context.comment, add)
            self.assertEqual(undo, expected)
        encoded = json.dumps(pairs)
        self.assertNotIn('ens2', encoded)
        self.assertNotIn('192.168.0.0/16', encoded)

    def test_invalid_layout_and_target_management_overlap_fail_before_commands(self):
        """Ambiguous management/data scope and malformed layouts cannot reach native effects."""
        values = []
        for key, value in (('interface', 'bad;command'), ('address', '10.0.0.8/8'),
                           ('invocation_id', 'not-a-uuid'), ('targets', []),
                           ('invocation_id', None), ('address', None),
                           ('management_destinations', [{}]),
                           ('management_destinations', ['172.20.1.10'])):
            changed = spec()
            changed[key] = value
            values.append(changed)
        duplicate = spec()
        duplicate['targets'].append(deepcopy(duplicate['targets'][0]))
        values.append(duplicate)
        with patch.object(replay, 'run', side_effect=AssertionError('no native effects')):
            for value in values:
                with self.subTest(spec=value), self.assertRaises(ValueError):
                    replay.Replay(value)

    def test_each_failed_add_rolls_back_only_successful_owned_adds_in_reverse(self):
        """Every partial prefix rolls back; the rejected operation's inverse is never acquired."""
        pairs = self.context.routing_commands('tun7')
        for failure in range(len(pairs)):
            state = self.context.initial_state()
            seen = []
            def command(argv, check=True, index=failure):
                seen.append(argv)
                if argv == pairs[index][0]:
                    if check:
                        raise subprocess.CalledProcessError(2, argv, '', 'rejected add')
                    return subprocess.CompletedProcess(argv, 2, '', 'rejected add')
                return subprocess.CompletedProcess(argv, 0, '', '')
            with self.subTest(failure=failure), patch.object(replay, 'run', command):
                with self.assertRaises(subprocess.CalledProcessError):
                    self.context.apply_routing(pairs, state)
                self.assertEqual(state['undo'], [])
                self.assertEqual(seen[failure+1:],
                                 [undo for _add, undo in reversed(pairs[:failure])])

    def test_cleanup_retains_failed_inverses_and_continues_after_launch_failure(self):
        """One failed native cleanup cannot prevent the other inverse attempts."""
        state = self.context.initial_state()
        pairs = self.context.routing_commands('tun7')[:3]
        state['undo'] = [undo for _add, undo in pairs]
        seen = []
        def command(argv, check=True):
            del check  # Match the native process boundary while retaining failure status directly.
            seen.append(argv)
            if argv == pairs[1][1]:
                raise OSError('native launch failed')
            return subprocess.CompletedProcess(argv, 0, '', '')
        with patch.object(replay, 'run', command):
            self.assertEqual(self.context.undo_routing(state), [pairs[1][1]])
        self.assertEqual(seen, [undo for _add, undo in reversed(pairs)])
        self.assertEqual(json.loads(self.context.state_path.read_text())['undo'], [pairs[1][1]])

    def test_unreadable_state_still_stops_only_the_matching_owned_unit_and_fails_visibly(self):
        """Bad state is not authority for routes, and foreign service metadata is never adopted."""
        active = {'LoadState': 'loaded', 'ActiveState': 'active', 'MainPID': '22',
                  'ControlPID': '0', 'Description': self.context.description}
        inactive = {**active, 'ActiveState': 'inactive', 'MainPID': '0'}
        seen = []
        def command(argv, check=True):
            del check
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')
        for contents in ('invalid JSON', 'null', '[]', '"x"', '1'):
            with self.subTest(contents=contents):
                self.context.state_path.write_text(contents)
                self.context.state_path.chmod(0o600)
                seen.clear()
                with (
                    patch.object(self.context, 'service_properties',
                                 side_effect=[active, inactive]),
                    patch.object(replay, 'run', command),
                    patch.object(self.context, 'check_build',
                                 side_effect=AssertionError('stop reads no build')),
                ):
                    with self.assertRaisesRegex(RuntimeError, 'state|routing'):
                        self.context.stop()
                self.assertIn(['systemctl', 'stop', self.context.unit], seen)
                self.assertTrue(self.context.state_path.exists())
        with (patch.object(self.context, 'service_properties', return_value={
            **active, 'Description': 'foreign service'}), patch.object(replay, 'run', command)):
            seen.clear()
            with self.assertRaisesRegex(RuntimeError, 'owned|ownership|foreign'):
                self.context.stop()
            self.assertNotIn(['systemctl', 'stop', self.context.unit], seen)

    def test_failed_mutation_keeps_native_argv_status_and_stderr(self):
        """A native failure must remain diagnosable rather than vanish behind rollback."""
        pairs = self.context.routing_commands('tun7')[:1]
        def command(argv, check=True):
            if check:
                raise subprocess.CalledProcessError(2, argv, '', 'rejected add')
            return subprocess.CompletedProcess(argv, 2, '', 'rejected add')
        with patch.object(replay, 'run', command), self.assertRaises(subprocess.CalledProcessError):
            self.context.apply_routing(pairs, self.context.initial_state())
        self.assertEqual(self.context.observations, [{
            'argv': pairs[0][0], 'returncode': 2, 'stdout': '', 'stderr': 'rejected add'}])

    def test_permission_failure_is_not_routing_absence(self):
        """A failed firewall observation cannot become a successful cleanup verdict."""
        state = {**self.context.initial_state(), 'tun': 'tun7'}
        with (patch.object(replay, 'run', return_value=subprocess.CompletedProcess(
            [], 1, '', 'Permission denied')),
              patch.object(self.context, 'read_json', return_value=[])):
            with self.assertRaisesRegex(RuntimeError, 'firewall|checked|permission'):
                self.context.verify_absence(state)

    def test_firewall_absence_uses_successful_table_listings(self):
        """Missing-rule backend diagnostics cannot replace successful native table reads."""
        seen = []

        def command(argv, check=True):
            del check
            seen.append(argv)
            self.assertNotIn('-C', argv)
            return subprocess.CompletedProcess(argv, 0, '-P FORWARD ACCEPT\n', '')

        state = {**self.context.initial_state(), 'tun': 'tun7'}
        with (patch.object(replay, 'run', command),
              patch.object(self.context, 'read_json', return_value=[])):
            self.context.verify_absence(state)
        self.assertEqual(seen, [['iptables', '-w', '-t', table, '-S']
                                for table in ('filter', 'nat')])

    def test_firewall_absence_rejects_owned_comments_and_unknown_failures(self):
        """Foreign comments remain allowed; owned rules and unreadable tables stay uncertain."""
        state = {**self.context.initial_state(), 'tun': 'tun7'}
        for code, output, error, fails in (
            (0, '-A FORWARD -m comment --comment '+self.context.comment+' -j ACCEPT', '', True),
            (0, '-A FORWARD -m comment --comment '+self.context.comment+'-other -j ACCEPT',
             '', False),
            (2, '', 'No chain/target/match by that name.', True),
            (1, '', 'Permission denied', True),
        ):
            with (self.subTest(code=code, output=output, error=error),
                  patch.object(replay, 'run', return_value=subprocess.CompletedProcess(
                      [], code, output, error)),
                  patch.object(self.context, 'read_json', return_value=[])):
                if fails:
                    with self.assertRaisesRegex(RuntimeError, 'firewall|checked'):
                        self.context.verify_absence(state)
                else:
                    self.context.verify_absence(state)

    def test_stopped_unit_without_a_recorded_tun_still_requires_namespace_address_absence(self):
        """Stopping a process alone does not establish kernel interface cleanup."""
        with patch.object(self.context, 'read_json', return_value=[{
            'ifname': 'tun7', 'addr_info': [{'local': '10.0.0.1', 'prefixlen': 32}],
        }]):
            with self.assertRaisesRegex(RuntimeError, 'namespace|address|interface'):
                self.context.verify_absence(self.context.initial_state())

    def test_trace_bytes_and_schedule_are_verified_without_guest_commands(self):
        """A checksum alone does not establish a usable positive-duration packet schedule."""
        path = self.root/'trace'
        valid = b'0\n1\n1\n9\n'
        path.write_bytes(valid)
        digest = 'sha256:'+hashlib.sha256(valid).hexdigest()
        record = replay.validate_trace(path, digest)
        self.assertEqual((record['packets'], record['duration_ms']), (4, 9))
        with self.assertRaises(ValueError):
            replay.validate_trace(path, 'sha256:'+'0'*64)
        for raw in (b'', b'0\n', b'-1\n9\n', b'2\n1\n', b'1.5\n9\n', b'1\n\n9\n', b'\xb2\n9\n'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    replay.validate_trace(path, 'sha256:'+hashlib.sha256(raw).hexdigest())
        ast.parse(Path(replay.__file__).read_text(encoding='utf-8'), feature_version=(3, 8))

    def test_physical_preflight_then_effective_readbacks_keep_management_unmodified(self):
        """Start inspects physical routes; live checks use TUN routes and original egress facts."""
        physical = {
            '172.20.1.10': {'dev': 'enp7s0', 'prefsrc': '172.20.1.8'},
            '203.0.113.20': {'dev': 'enp7s0', 'prefsrc': '172.20.1.8', 'gateway': '172.20.1.1'},
            '172.20.1.1': {'dev': 'enp7s0', 'prefsrc': '172.20.1.8'},
        }
        live = False
        def command(argv, check=True):
            del check
            if argv[:3] == ['systemctl', 'show', self.context.unit]:
                output = ('LoadState=loaded\nActiveState=active\nMainPID=22\nControlPID=0\n'
                          'Description='+self.context.description+'\n')
            elif argv == ['ip', '-j', '-4', 'address', 'show']:
                output = json.dumps([{'ifname': 'enp7s0', 'addr_info': [
                    {'local': '172.20.1.8', 'prefixlen': 24}]}])
            elif argv[:5] == ['ip', '-j', '-4', 'route', 'get']:
                target = argv[5]
                if live and target != '172.20.1.1' and 'from' not in argv:
                    row = {'dev': 'tun7', 'gateway': '10.0.0.2'}
                else:
                    row = physical[target]
                output = json.dumps([row])
            elif argv == ['ip', '-N', '-j', '-4', 'rule', 'show']:
                output = json.dumps([{'priority': 20000, 'src': '10.0.0.2', 'table': 200}]
                                    if live else [])
            elif argv == ['ip', '-N', '-j', '-4', 'route', 'show', 'table', 'all']:
                output = '[]'
            elif argv == ['ip', '-N', '-j', '-4', 'route', 'show', 'table', '200']:
                output = json.dumps([
                    {'dst': '172.20.1.0/24', 'dev': 'enp7s0'},
                    {'dst': '172.20.1.10', 'dev': 'enp7s0'},
                    {'dst': '203.0.113.20', 'dev': 'enp7s0', 'gateway': '172.20.1.1'},
                ])
            elif argv[:2] == ['sysctl', '-n']:
                output = '1\n' if argv[-1] == 'net.ipv4.ip_forward' else '2\n'
            elif argv[0] == 'iptables' and ('-S' in argv or '-C' in argv):
                output = ''
            else:
                raise AssertionError(('unexpected native command', argv))
            return subprocess.CompletedProcess(argv, 0, output, '')
        with patch.object(replay, 'run', command):
            baseline = self.context.preflight()
            self.assertEqual(baseline['physical_routes']['203.0.113.20'], physical['203.0.113.20'])
            state = {**self.context.initial_state(), **baseline, 'tun': 'tun7',
                     'undo': [undo for _add, undo in self.context.routing_commands('tun7')]}
            self.context.ready_path.write_text(self.context.digest+'\n')
            self.context.ready_path.chmod(0o600)
            live = True
            with patch.object(self.context, 'check_build', return_value={}):
                observed = self.context.check(state)
                self.assertEqual(observed['management_routes']['172.20.1.1'],
                                 physical['172.20.1.1'])
                self.assertEqual(observed['effective_routes']['203.0.113.20'][
                    'outward']['gateway'], '10.0.0.2')
                state['management_routes']['172.20.1.1'] = {'dev': 'changed'}
                with self.assertRaisesRegex(RuntimeError, 'management'):
                    self.context.check(state)

    def test_build_binding_reads_actual_bytes_and_does_not_trust_only_the_marker(self):
        """Simulated root metadata surrounds real temporary marker and binary bytes."""
        build = self.root/'build'
        build.mkdir()
        binary = self.root/'mm-link'
        binary.write_bytes(b'not executed; inert binary identity fixture')
        marker = build/'.continuum-build-identity.json'
        identity = {'recipe': spec()['expected_build_recipe'],
                    'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}
        marker.write_text(json.dumps(identity))
        native = {build: SimpleNamespace(st_mode=0o40755, st_uid=0),
                  binary: SimpleNamespace(st_mode=0o104755, st_uid=0, st_nlink=1),
                  marker: SimpleNamespace(st_mode=0o100644, st_uid=0, st_nlink=1)}
        def metadata(path):
            return native[path]
        with (patch.object(replay, 'BUILD_ROOT', build), patch.object(replay, 'BINARY', binary),
              patch.object(Path, 'lstat', metadata)):
            self.assertEqual(self.context.check_build(), identity)
            binary.write_bytes(b'changed bytes')
            with self.assertRaisesRegex(RuntimeError, 'binary differs'):
                self.context.check_build()

    def test_interrupted_start_stops_owned_service_and_preserves_primary_failure(self):
        """Both full state storage and an interrupted readiness wait still reach shutdown."""
        for failure in ('state-write', 'interruption'):
            with self.subTest(failure=failure):
                context = self.context
                calls = []
                actual_save = context.save_state
                saves = 0
                def save(state):
                    nonlocal saves
                    saves += 1
                    if failure == 'state-write' and saves == 2:
                        raise OSError('state storage full')
                    actual_save(state)
                def command(argv, check=True):
                    del check
                    calls.append(argv)
                    return subprocess.CompletedProcess(argv, 0, '', '')
                missing = {'LoadState': 'not-found'}
                active = {'LoadState': 'loaded', 'ActiveState': 'active', 'MainPID': '22',
                          'ControlPID': '0', 'Description': context.description}
                inactive = {**active, 'ActiveState': 'inactive', 'MainPID': '0'}
                user = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name='endpoint')
                with (
                    patch.object(context, 'service_properties',
                                 side_effect=[missing, active, inactive]),
                    patch.object(context, 'preflight', return_value={}),
                    patch.object(context, 'check_build', return_value={}),
                    patch.object(context, 'read_json', return_value=[]),
                    patch.object(context, 'save_state', side_effect=save),
                    patch.object(context, 'wait_ready',
                                 side_effect=KeyboardInterrupt('interrupted')),
                    patch.object(replay, 'validate_trace',
                                 side_effect=lambda path, _sha: {'path': path}),
                    patch.object(replay.pwd, 'getpwuid', return_value=user),
                    patch.dict(os.environ, {'SUDO_UID': '1001'}),
                    patch.object(replay, 'run', command),
                ):
                    with self.assertRaisesRegex(OSError if failure == 'state-write'
                                                else KeyboardInterrupt,
                                                'state storage full' if failure == 'state-write'
                                                else 'interrupted'):
                        context.start()
                self.assertIn(['systemctl', 'stop', context.unit], calls)
                self.assertFalse(context.state_path.exists())

    def test_stale_namespace_spec_cannot_publish_another_specification_readiness(self):
        """An old callback cannot reuse a new specification's protected invocation directory."""
        changed = spec()
        changed['interface'] = 'enp8s0'
        other = replay.Replay(changed)
        self.assertEqual(other.unit, self.context.unit)
        self.assertNotEqual(other.description, self.context.description)
        other.save_state(other.initial_state())
        with patch.object(replay, 'run', side_effect=AssertionError('no native mutation')):
            with self.assertRaisesRegex(RuntimeError, 'ownership'):
                self.context.namespace_setup()

    def test_stale_readiness_cannot_complete_a_fresh_start(self):
        """A previous callback stamp must not satisfy a new service's readiness wait."""
        self.context.ready_path.write_text(self.context.digest+'\n')
        self.context.ready_path.chmod(0o600)
        with (patch.object(self.context, 'service_properties', return_value={
            'LoadState': 'not-found'}), patch.object(self.context, 'preflight',
            side_effect=AssertionError('stale readiness must fail before preparation'))):
            with self.assertRaisesRegex(RuntimeError, 'cleanup|readiness|already'):
                self.context.start()

    def test_activating_unit_waits_for_active_before_accepting_bound_readiness(self):
        """An expected startup transition is bounded waiting, not an immediate failure."""
        self.context.ready_path.write_text(self.context.digest+'\n')
        self.context.ready_path.chmod(0o600)
        active = {'LoadState': 'loaded', 'Description': self.context.description,
                  'ActiveState': 'active', 'MainPID': '22', 'ControlPID': '0'}
        with (patch.object(self.context, 'service_properties', side_effect=[
            {**active, 'ActiveState': 'activating'}, active]),
              patch.object(replay.time, 'sleep'),
              patch.object(replay.time, 'monotonic', side_effect=[0, 0.1, 0.2])):
            self.context.wait_ready()
