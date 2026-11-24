"""Inert guest replay ownership, routing and recovery checks; never mutate a host network."""

# Native fixture callbacks run synchronously before their surrounding loop advances.
# pylint: disable=cell-var-from-loop

from copy import deepcopy
from contextlib import redirect_stdout
import ast
import hashlib
import json
import io
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from infrastructure import replay


RUN_ID = '12345678-1234-4234-8234-123456789abc'


def namespace_ready(context):
    """The owned callback reports native interface/namespace and exact knob readbacks."""
    main = os.stat('/proc/1/ns/net').st_ino
    return {'spec_sha256': context.digest, 'router_discovery': {
        'interface': {'name': 'ingress', 'ifindex': 3, 'address': replay.INNER,
                      'netns_inode': main + 1, 'main_netns_inode': main},
        'kernel_release': '5.4-fixture',
        'before': {'router_solicitations': -1, 'accept_ra': 1},
        'after': {'router_solicitations': 0, 'accept_ra': 0}, 'observations': []}}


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


class ReplayLifecycleTests(unittest.TestCase):  # pylint: disable=too-many-public-methods
    """Exercise actual lifecycle logic with native process/network calls replaced by fixtures."""

    def setUp(self):
        actual_stat = os.stat
        def native_namespace(path, *args, **kwargs):
            if path in ('/proc/self/ns/net', '/proc/1/ns/net'):
                return SimpleNamespace(st_ino=400)
            return actual_stat(path, *args, **kwargs)
        self.enterContext(patch.object(replay.os, 'stat', side_effect=native_namespace))
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.enterContext(patch.object(replay, 'RUNTIME_ROOT', self.root))
        self.context = replay.Replay(spec())
        self.context.directory.mkdir(mode=0o700)

    def test_router_discovery_controls_only_the_bound_tun_and_retains_native_reads(self):
        """No physical, global or default knob is changed; negative kernel default is valid."""
        # pylint: disable=protected-access
        writes = []
        def native(argv, check=True):
            del check
            if argv[0] == 'ip':
                row = {'ifname': 'tun7', 'ifindex': 7,
                       'linkinfo': {'info_kind': 'tun'},
                       'addr_info': [{'local': replay.OUTER}]}
                output = json.dumps([row])
            elif argv[1] == '-w':
                writes.append(argv[2])
                output = argv[2] + '\n'
            else:
                key = argv[2].rsplit('.', 1)[1]
                output = '0\n' if writes else '-1\n' if key == 'router_solicitations' else '1\n'
            return subprocess.CompletedProcess(argv, 0, output, '')
        with patch.object(replay, 'run', side_effect=native):
            record = self.context._configure_router_discovery('tun7', replay.OUTER)
        self.assertEqual(writes, ['net.ipv6.conf.tun7.router_solicitations=0',
                                  'net.ipv6.conf.tun7.accept_ra=0'])
        self.assertEqual(record['before'], {'router_solicitations': -1, 'accept_ra': 1})
        self.assertEqual(record['after'], {'router_solicitations': 0, 'accept_ra': 0})
        self.assertEqual(record['interface']['ifindex'], 7)
        self.assertEqual(record['observations'], self.context.observations)
        self.assertEqual(sum(row['argv'][:2] == ['sysctl', '-n']
                             for row in record['observations']), 4)

    def test_router_discovery_refuses_unbound_interface_and_failed_native_readback(self):
        """Write errors, replaced interfaces and nonzero readbacks never grant readiness."""
        # pylint: disable=protected-access
        with patch.object(replay, 'run', side_effect=AssertionError('no native effects')):
            with self.assertRaisesRegex(ValueError, 'TUN'):
                self.context._configure_router_discovery(self.context.interface, replay.OUTER)
        for fault in ('write', 'readback', 'identity'):
            writes = []
            def native(argv, check=True):
                del check
                if argv[0] == 'ip':
                    output = json.dumps([{'ifname': 'tun7',
                        'ifindex': 8 if writes and fault == 'identity' else 7,
                        'linkinfo': {'info_kind': 'tun'},
                        'addr_info': [{'local': replay.OUTER}]}])
                elif argv[1] == '-w':
                    writes.append(argv[2])
                    if fault == 'write':
                        return subprocess.CompletedProcess(argv, 1, '', 'denied')
                    output = argv[2]
                else:
                    output = '1' if writes and fault == 'readback' else '0'
                return subprocess.CompletedProcess(argv, 0, output, '')
            with self.subTest(fault=fault), patch.object(replay, 'run', side_effect=native):
                with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                    self.context._configure_router_discovery('tun7', replay.OUTER)

    def test_namespace_readiness_requires_bounded_exact_native_record(self):
        """Digest text, malformed shapes and absent control proof are never adopted."""
        active = {'LoadState': 'loaded', 'Description': self.context.description,
                  'ActiveState': 'active', 'MainPID': '22', 'ControlPID': '0'}
        valid = namespace_ready(self.context)
        bad = [self.context.digest, [], {**valid, 'spec_sha256': 1},
               {**valid, 'extra': True}]
        for field, value in (('after', {'accept_ra': 0, 'router_solicitations': 1}),
                             ('kernel_release', ''), ('observations', 'not a list')):
            changed = deepcopy(valid)
            changed['router_discovery'][field] = value
            bad.append(changed)
        changed = deepcopy(valid)
        changed['router_discovery']['interface']['ifindex'] = True
        bad.append(changed)
        for value in bad + [valid]:
            self.context.ready_path.write_text(json.dumps(value))
            self.context.ready_path.chmod(0o600)
            with self.subTest(value=value), patch.object(self.context, 'service_properties',
                                                        return_value=active):
                if value == valid:
                    self.assertEqual(self.context.wait_ready(), valid['router_discovery'])
                else:
                    with self.assertRaises((RuntimeError, ValueError)):
                        self.context.wait_ready()
        self.context.ready_path.write_bytes(b'x' * 65537)
        with patch.object(self.context, 'service_properties', return_value=active):
            with self.assertRaisesRegex(RuntimeError, 'readiness'):
                self.context.wait_ready()

    def test_inner_controls_precede_namespace_readiness_and_fail_closed(self):
        """Only the bound inner callback can configure ingress or publish its readbacks."""
        context = self.context
        context.save_state(context.initial_state())
        active = {'LoadState': 'loaded', 'Description': context.description,
                  'ActiveState': 'active', 'MainPID': '22', 'ControlPID': '0'}
        actual_stat = os.stat
        def namespace_stat(path, *args, **kwargs):
            if path in ('/proc/self/ns/net', '/proc/1/ns/net'):
                return SimpleNamespace(st_ino=2 if path == '/proc/self/ns/net'
                                       and fault != 'main-namespace' else 1)
            return actual_stat(path, *args, **kwargs)
        record = namespace_ready(context)['router_discovery']
        actual_dump = json.dump
        def publish(value, stream):
            # Exercise the real waiter while the writer is open, before any buffered flush.
            with (patch.object(replay.time, 'monotonic', side_effect=[0, .1, 2]),
                  patch.object(replay.time, 'sleep')):
                with self.assertRaisesRegex(RuntimeError, 'readiness timed out'):
                    context.wait_ready(timeout=1)
            actual_dump(value, stream)
            self.assertFalse(context.ready_path.exists())
        for fault in (None, 'controls', 'main-namespace', 'foreign-unit'):
            context.ready_path.unlink(missing_ok=True)
            with (self.subTest(fault=fault),
                  patch.object(replay.os, 'stat', side_effect=namespace_stat),
                  patch.object(context, 'service_properties', return_value={
                      **active, 'Description': 'foreign' if fault == 'foreign-unit'
                      else context.description}),
                  patch.object(context, 'read_json', return_value=[{
                      'ifname': 'ingress', 'addr_info': [{'local': replay.INNER}]}]),
                  patch.object(context, '_configure_router_discovery', return_value=record,
                               side_effect=RuntimeError('controls') if fault == 'controls'
                               else None) as configure,
                  patch.object(context, 'command') as command,
                  patch.object(replay.json, 'dump', side_effect=publish),
                  patch.object(replay.signal, 'pause', side_effect=StopIteration('fixture'))):
                with self.assertRaises(RuntimeError if fault else StopIteration):
                    context.namespace_setup()
                if fault in ('main-namespace', 'foreign-unit'):
                    configure.assert_not_called()
                else:
                    configure.assert_called_once_with('ingress', replay.INNER)
                if fault:
                    command.assert_not_called()
                    self.assertFalse(context.ready_path.exists())
                else:
                    self.assertEqual(json.loads(context.ready_path.read_bytes()), {
                        'spec_sha256': context.digest, 'router_discovery': record})
            if fault is None:
                with patch.object(context, 'service_properties', return_value=active):
                    self.assertEqual(context.wait_ready(), record)

    def test_outer_control_failure_stops_owned_unit_before_any_outer_routing(self):
        """Actual start/stop retain the primary failure and never install target routes."""
        context = self.context
        active = {'LoadState': 'loaded', 'Description': context.description,
                  'ActiveState': 'active', 'MainPID': '22', 'ControlPID': '0'}
        user = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name='endpoint')
        primary = RuntimeError('owned TUN control readback failed')
        seen = []
        def native(argv, check=True):
            del check
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')
        with (patch.object(context, 'service_properties', side_effect=[
                {'LoadState': 'not-found'}, active,
                {**active, 'ActiveState': 'inactive', 'MainPID': '0'}]),
              patch.object(context, 'preflight', return_value={}),
              patch.object(context, 'check_build', return_value={}),
              patch.object(context, 'wait_ready',
                           return_value=namespace_ready(context)['router_discovery']),
              patch.object(context, 'route', return_value={'prefsrc': replay.OUTER,
                                                          'dev': 'tun7'}),
              patch.object(context, '_configure_router_discovery', side_effect=primary)
              as configure,
              patch.object(context, 'apply_routing') as routing,
              patch.object(context, 'read_json', return_value=[]),
              patch.object(replay, 'validate_trace', side_effect=lambda path, _sha: {'path': path}),
              patch.object(replay.pwd, 'getpwuid', return_value=user),
              patch.dict(os.environ, {'SUDO_UID': '1001'}),
              patch.object(replay, 'run', side_effect=native)):
            with self.assertRaises(RuntimeError) as caught:
                context.start()
        self.assertIs(caught.exception, primary)
        configure.assert_called_once_with('tun7', replay.OUTER)
        routing.assert_not_called()
        self.assertIn(['systemctl', 'stop', context.unit], seen)
        self.assertFalse(context.state_path.exists())

    def test_failed_readiness_retains_bounded_unit_journal_without_masking_primary(self):
        """Native journal success, nonzero and timeout all leave startup rollback intact."""
        context = self.context
        journal = ['journalctl', '--boot', '--unit='+context.unit, '--lines=16',
                   '--output=json',
                   '--output-fields=MESSAGE,_SYSTEMD_UNIT,INVOCATION_ID,_SYSTEMD_INVOCATION_ID',
                   '--no-pager']
        for outcome in ('success', 'nonzero', 'timeout'):
            with self.subTest(outcome=outcome):
                context = replay.Replay({**spec(), 'validation': True})
                context.queue_directory = self.root/('queue-'+outcome)
                (context.directory/'validation-stopped').unlink(missing_ok=True)
                primary = RuntimeError('replay service exited before namespace readiness')
                context.observations.clear()
                calls = []
                active = {'LoadState': 'loaded', 'Description': context.description,
                          'ActiveState': 'active', 'MainPID': '22', 'ControlPID': '0'}
                def native(argv, check=True):
                    del check
                    calls.append(argv)
                    if argv == journal:
                        if outcome == 'timeout':
                            raise subprocess.TimeoutExpired(argv, 30)
                        return subprocess.CompletedProcess(
                            argv, int(outcome == 'nonzero'), '{"MESSAGE":"native reason"}\n',
                            'journal failure' if outcome == 'nonzero' else '')
                    return subprocess.CompletedProcess(argv, 0, '', '')
                with (patch.object(context, 'service_properties', side_effect=[
                        {'LoadState': 'not-found'}, active,
                        {**active, 'ActiveState': 'inactive', 'MainPID': '0'}]),
                      patch.object(context, 'preflight', return_value={}),
                      patch.object(context, 'check_build', return_value={}),
                      patch.object(context, 'capture_tool'),
                      patch.object(replay.os, 'chown'),
                      patch.object(context, 'wait_ready', side_effect=primary),
                      patch.object(context, 'read_json', return_value=[]),
                      patch.object(context, 'apply_routing') as routing,
                      patch.object(replay, 'validate_trace',
                                   side_effect=lambda path, _sha: {'path': path}),
                      patch.object(replay.pwd, 'getpwuid', return_value=SimpleNamespace(
                          pw_uid=1001, pw_gid=1001, pw_name='endpoint')),
                      patch.dict(os.environ, {'SUDO_UID': '1001'}),
                      patch.object(replay, 'run', side_effect=native)):
                    with self.assertRaises(RuntimeError) as caught:
                        context.start()
                self.assertIs(caught.exception, primary)
                self.assertEqual(calls.count(journal), 1)
                self.assertLess(calls.index(journal),
                                calls.index(['systemctl', 'stop', context.unit]))
                record, = (row for row in context.observations if row['argv'] == journal)
                self.assertEqual(record['returncode'],
                                 None if outcome == 'timeout' else int(outcome == 'nonzero'))
                routing.assert_not_called()
                self.assertFalse(context.state_path.exists())
                with (patch.object(context, 'service_properties',
                                   return_value={'LoadState': 'not-found'}),
                      patch.object(context, 'read_json', return_value=[]),
                      patch.object(replay, 'run', side_effect=native)):
                    retried = context.stop()
                self.assertEqual(retried['routing_absence'], 'verified')
                self.assertEqual(retried['spec_sha256'], context.digest)
                self.assertEqual(calls.count(['systemctl', 'stop', context.unit]), 1)

    def test_finite_stop_retries_exact_closed_receipt_with_current_absence(self):
        """A startup rollback receipt authorizes only a read-only absence acknowledgement."""
        context = replay.Replay({**spec(), 'validation': True})
        receipt = context.directory/'validation-stopped'
        receipt.write_text(context.digest)
        receipt.chmod(0o600)
        owned = {'LoadState': 'loaded', 'Description': context.description,
                 'ActiveState': 'inactive', 'MainPID': '0', 'ControlPID': '0'}
        for properties in ({'LoadState': 'not-found'}, owned,
                           {**owned, 'ActiveState': 'failed'}):
            with (self.subTest(properties=properties),
                  patch.object(context, 'service_properties', return_value=properties),
                  patch.object(context, 'read_json', return_value=[]),
                  patch.object(replay, 'run', return_value=subprocess.CompletedProcess(
                      [], 0, '', '')) as native):
                result = context.stop()
                self.assertEqual(result, {'status': 'stopped', 'invocation_id': RUN_ID,
                                          'spec_sha256': context.digest,
                                          'routing_absence': 'verified'})
                self.assertTrue(native.called)
                self.assertTrue(all(call.args[0][0] == 'iptables'
                                    and call.args[0][-1] == '-S'
                                    for call in native.call_args_list))
        self.assertEqual(receipt.read_text(), context.digest)

    def test_finite_stop_retry_refuses_unbound_receipts_and_residual_resources(self):
        """No missing, malformed, linked or foreign state becomes a successful retry."""
        context = replay.Replay({**spec(), 'validation': True})
        receipt = context.directory/'validation-stopped'
        missing = {'LoadState': 'not-found'}
        owned = {'LoadState': 'loaded', 'Description': context.description,
                 'ActiveState': 'inactive', 'MainPID': '0', 'ControlPID': '0'}
        for problem in ('missing', 'short', 'long', 'foreign-digest', 'mode', 'ordinary', 'symlink',
                        'hardlink', 'state-link', 'ready-link', 'foreign-unit',
                        'active-unit', 'remaining-pid', 'missing-pid', 'namespace'):
            with self.subTest(problem=problem):
                receipt.unlink(missing_ok=True)
                context.state_path.unlink(missing_ok=True)
                context.ready_path.unlink(missing_ok=True)
                receipt.write_text(context.digest)
                receipt.chmod(0o600)
                context.validation = problem != 'ordinary'
                properties, addresses = missing, []
                if problem == 'missing':
                    receipt.unlink()
                elif problem in ('short', 'long', 'foreign-digest'):
                    receipt.write_text(context.digest[:-1] if problem == 'short'
                                       else context.digest+'x' if problem == 'long' else 'f'*64)
                elif problem == 'mode':
                    receipt.chmod(0o644)
                elif problem == 'symlink':
                    receipt.unlink()
                    receipt.symlink_to(self.root/'absent-receipt')
                elif problem == 'hardlink':
                    link = self.root/'receipt-link'
                    link.unlink(missing_ok=True)
                    os.link(receipt, link)
                elif problem in ('state-link', 'ready-link'):
                    (context.state_path if problem == 'state-link'
                     else context.ready_path).symlink_to(self.root/'absent-state')
                elif problem == 'foreign-unit':
                    properties = {**owned, 'Description': 'another invocation'}
                elif problem == 'active-unit':
                    properties = {**owned, 'ActiveState': 'active'}
                elif problem == 'remaining-pid':
                    properties = {**owned, 'ControlPID': '12'}
                elif problem == 'missing-pid':
                    properties = {key: value for key, value in owned.items() if key != 'MainPID'}
                elif problem == 'namespace':
                    addresses = [{'addr_info': [{'local': replay.INNER}]}]
                with (patch.object(context, 'service_properties', return_value=properties),
                      patch.object(context, 'read_json', return_value=addresses),
                      patch.object(replay, 'run', return_value=subprocess.CompletedProcess(
                          [], 0, '', '')) as native):
                    with self.assertRaises((OSError, RuntimeError, ValueError)):
                        context.stop()
                    self.assertFalse(any(call.args[0][:2] == ['systemctl', 'stop']
                                         for call in native.call_args_list))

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
            self.context.ready_path.write_text(json.dumps(namespace_ready(self.context)))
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
                self.assertFalse(any(argv[0] == 'journalctl' for argv in calls))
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
        self.context.ready_path.write_text(json.dumps(namespace_ready(self.context)))
        self.context.ready_path.chmod(0o600)
        with (patch.object(self.context, 'service_properties', return_value={
            'LoadState': 'not-found'}), patch.object(self.context, 'preflight',
            side_effect=AssertionError('stale readiness must fail before preparation'))):
            with self.assertRaisesRegex(RuntimeError, 'cleanup|readiness|already'):
                self.context.start()

    def test_activating_unit_waits_for_active_before_accepting_bound_readiness(self):
        """An expected startup transition is bounded waiting, not an immediate failure."""
        self.context.ready_path.write_text(json.dumps(namespace_ready(self.context)))
        self.context.ready_path.chmod(0o600)
        active = {'LoadState': 'loaded', 'Description': self.context.description,
                  'ActiveState': 'active', 'MainPID': '22', 'ControlPID': '0'}
        with (patch.object(self.context, 'service_properties', side_effect=[
            {**active, 'ActiveState': 'activating'}, active]),
              patch.object(replay.time, 'sleep'),
              patch.object(replay.time, 'monotonic', side_effect=[0, 0.1, 0.2])):
            self.context.wait_ready()

class ReplayValidationTests(unittest.TestCase):
    """Reuse the existing inert guest layout for finite validation additions."""

    def setUp(self):
        fixture = ReplayLifecycleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root, self.context = fixture.root, fixture.context

    def test_only_internal_validation_adds_logs_limits_and_user_writable_queue_directory(self):
        """The ordinary service argv stays unlogged; finite validation has separate owned paths."""
        user = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_name='endpoint')
        for validation in (False, True):
            values = spec()
            if validation:
                values['validation'] = True
            context = replay.Replay(values)
            context.queue_directory = self.root/('queue-'+str(validation))
            seen = []
            with (self.subTest(validation=validation),
                  patch.object(context, 'service_properties',
                               return_value={'LoadState': 'not-found'}),
                  patch.object(context, 'preflight', return_value={}),
                  patch.object(context, 'check_build', return_value={}),
                  patch.object(context, 'capture_tool') as tool,
                  patch.object(context, 'save_state'), patch.object(context, 'stop'),
                  patch.object(context, 'wait_ready', side_effect=RuntimeError('stop fixture')),
                  patch.object(context, 'command',
                               side_effect=lambda argv, check=True: seen.append(argv)),
                  patch.object(replay.os, 'chown') as chown,
                  patch.object(replay.pwd, 'getpwuid', return_value=user),
                  patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}),
                  patch.object(replay, 'validate_trace',
                               side_effect=lambda path, _pin: {'path': path})):
                with self.assertRaisesRegex(RuntimeError, 'stop fixture'):
                    context.start()
                self.assertEqual(len(seen), 2)
                self.assertEqual(seen[1][0], 'journalctl')
                argv = seen[0]
                self.assertEqual(any('RuntimeMaxSec' in part for part in argv), validation)
                self.assertEqual(any('--uplink-log=' in part for part in argv), validation)
                self.assertEqual(any('--downlink-log=' in part for part in argv), validation)
                self.assertEqual(tool.call_count, int(validation))
                self.assertEqual(chown.call_count, int(validation))
                if validation:
                    self.assertEqual(context.queue_directory.stat().st_mode & 0o777, 0o700)
                    self.assertNotIn(context.directory, context.queue_directory.parents)

    def test_missing_native_capture_tool_fails_before_validation_journal_or_service(self):
        """Missing tcpdump cannot leave a replay process or an ownership journal."""
        values = spec()
        values['validation'] = True
        context = replay.Replay(values)
        with (patch.object(context, 'service_properties', return_value={'LoadState': 'not-found'}),
              patch.object(context, 'preflight', return_value={}),
              patch.object(context, 'check_build', return_value={}),
              patch.object(replay, '_protected_file', side_effect=FileNotFoundError('tcpdump')),
              patch.object(context, 'save_state') as save,
              patch.object(context, 'command') as native):
            with self.assertRaisesRegex(FileNotFoundError, 'tcpdump'):
                context.start()
        save.assert_not_called()
        native.assert_not_called()

    def test_capture_version_may_be_printed_on_stderr_with_zero_exit(self):
        """Accept the actual existing Focal tool's native version stream convention."""
        with (patch.object(replay, '_protected_file'),
              patch.object(replay, 'TCPDUMP', self.root/'native-tcpdump')):
            replay.TCPDUMP.write_bytes(b'inert tool identity')
            with patch.object(self.context, 'command', return_value=subprocess.CompletedProcess(
                [], 0, '', 'tcpdump version 4.9.3\nlibpcap version 1.9.1\n')):
                self.assertIn('tcpdump version 4.9.3', self.context.capture_tool()['version'])

    def test_physical_interface_identity_requires_exact_native_ethernet_binding(self):
        """Require one named Ethernet device with a native unicast identity."""
        identity = {'ifname': 'enp7s0', 'ifindex': 2, 'link_type': 'ether',
                    'address': '52:54:00:12:34:56'}
        with patch.object(self.context, 'read_json', return_value=[identity]) as native:
            self.assertEqual(self.context.physical_interface_identity(), {
                'ifname': 'enp7s0', 'ifindex': 2, 'mac': '52:54:00:12:34:56'})
        native.assert_called_once_with(['ip', '-j', 'link', 'show', 'dev', 'enp7s0'])
        for change in ({'ifname': 'foreign'}, {'ifindex': False}, {'link_type': 'loopback'},
                       {'address': '00:00:00:00:00:00'}, {'address': '01:00:5e:00:00:01'},
                       {'address': 'malformed'}):
            with self.subTest(change=change), patch.object(self.context, 'read_json',
                return_value=[{**identity, **change}]), self.assertRaises(RuntimeError):
                self.context.physical_interface_identity()

    def test_observer_requires_actual_attachment_and_final_drop_accounting(self):
        """An alive Popen alone is insufficient; every owned child is stopped on failure."""
        values = spec()
        values['validation'] = True
        for attached, dropped, changed in ((True, 0, False), (False, 0, False),
                                          (True, 1, False), (True, 0, True)):
            context = replay.Replay(values)
            suffix = str(attached)+'-'+str(dropped)+'-'+str(changed)
            context.directory = self.root/('journal-'+suffix)
            context.directory.mkdir(mode=0o700)
            context.capture_directory = self.root/('capture-'+suffix)
            context.queue_directory = self.root/('queue-'+suffix)
            context.queue_directory.mkdir()
            children = []

            class Child:
                """One inert owned tcpdump child with its own native diagnostic stream."""

                # pylint: disable=missing-function-docstring
                def __init__(self, argv, **kwargs):
                    if '--immediate-mode' not in argv or '-U' not in argv:
                        raise AssertionError('captures require immediate delivery and packet flush')
                    if argv[-1] != 'ip or ip6':
                        raise AssertionError('validation must capture all IPv4/IPv6 L3 traffic')
                    self.returncode, self.diagnostic = None, kwargs['stderr']
                    if attached:
                        interface = argv[argv.index('-i')+1]
                        self.diagnostic.write(('listening on '+interface
                                               +', link-type RAW\n').encode())
                        self.diagnostic.flush()
                    children.append(self)

                def poll(self):
                    return self.returncode

                def send_signal(self, _number):
                    self.diagnostic.write(('4 packets captured\n4 packets received by filter\n'
                                           +str(dropped)+' packets dropped by kernel\n').encode())
                    self.diagnostic.flush()
                    self.returncode = 0

                def wait(self, timeout):
                    del timeout
                    return self.returncode

            output = io.StringIO()
            clock = iter((0, 0, 9)) if not attached else iter((0, 0, 1, 1))
            identity = {'ifname': 'enp7s0', 'ifindex': 2, 'mac': '52:54:00:12:34:56'}
            with (self.subTest(attached=attached, dropped=dropped), redirect_stdout(output),
                  patch.object(context, 'load_state', return_value={'tun': 'tun7'}),
                  patch.object(context, 'check'),
                  patch.object(context, 'capture_tool', return_value={}),
                  patch.object(context, 'physical_interface_identity', side_effect=[
                      identity, {**identity, 'mac': '52:54:00:23:45:67'} if changed else identity]),
                  patch.object(context, 'counter_snapshot', return_value={}),
                  patch.object(replay.subprocess, 'Popen', Child),
                  patch.object(replay.time, 'monotonic', side_effect=lambda: next(clock)),
                  patch.object(replay.time, 'sleep'),
                  patch.object(replay.select, 'select', return_value=([True], [], [])),
                  patch.object(replay.sys, 'stdin', io.StringIO('stop\n'))):
                if attached and not dropped and not changed:
                    result = context.observe()
                    self.assertTrue(result['stopped'])
                    self.assertEqual(result['physical_interface'], {
                        'before': identity, 'after': identity})
                    self.assertTrue(json.loads(output.getvalue())['ready'])
                else:
                    with self.assertRaisesRegex((RuntimeError, TimeoutError),
                                                'attach|drop|identity'):
                        context.observe()
                    if not attached:
                        self.assertEqual(output.getvalue(), '')
            self.assertEqual([child.returncode for child in children], [0, 0])

    def test_validation_collection_requires_verified_stop_and_preserves_final_native_bytes(self):
        """Post-stop collection binds every complete raw file instead of a live prefix."""
        values = spec()
        values['validation'] = True
        context = replay.Replay(values)
        context.capture_directory, context.queue_directory = self.root/'capture', self.root/'queue'
        context.capture_directory.mkdir()
        context.queue_directory.mkdir()
        context.save_state(context.initial_state())
        with self.assertRaisesRegex(RuntimeError, 'shutdown'):
            context.collect()
        context.state_path.unlink()
        receipt = context.directory/'validation-stopped'
        receipt.write_text(context.digest)
        receipt.chmod(0o600)
        context.state_path.symlink_to(self.root/'absent-state')
        with self.assertRaisesRegex(RuntimeError, 'shutdown'):
            context.collect()
        context.state_path.unlink()
        capture_receipt = context.directory/'capture-closed'
        capture_receipt.write_text(context.digest)
        capture_receipt.chmod(0o600)
        for directory, names in (
                (context.queue_directory, ('uplink.log', 'downlink.log')),
                (context.capture_directory, ('physical.pcap', 'tun.pcap',
                                             'physical.stderr', 'tun.stderr')),
                (context.directory, ('observation.json',))):
            for name in names:
                (directory/name).write_bytes(b'finalized '+name.encode())
        with patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}):
            result = context.collect()
        self.assertEqual(len(result['files']), 7)
        for name, row in result['files'].items():
            raw = replay.gzip.decompress(replay.base64.b64decode(row['gzip_base64']))
            self.assertEqual(raw, b'finalized '+name.encode())
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row['sha256'])

    def test_partial_diagnostics_keep_safe_closed_files_without_granting_complete_proof(self):
        """Missing files remain explicit, and open capture writers never authorize prefix reads."""
        values = {**spec(), 'validation': True}
        context = replay.Replay(values)
        context.capture_directory, context.queue_directory = self.root/'capture', self.root/'queue'
        context.capture_directory.mkdir()
        context.queue_directory.mkdir()
        (context.queue_directory/'uplink.log').write_bytes(b'final queue after failed probe\n')
        (context.capture_directory/'physical.pcap').write_bytes(b'closed truncated PCAP diagnostic')
        (context.capture_directory/'physical.stderr').write_bytes(b'1 packets dropped by kernel\n')
        receipt = context.directory/'validation-stopped'
        receipt.write_text(context.digest)
        receipt.chmod(0o600)
        capture_receipt = context.directory/'capture-closed'
        capture_receipt.write_text(context.digest)
        capture_receipt.chmod(0o600)
        with patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}):
            partial = context.collect_diagnostic()
            self.assertTrue(partial['diagnostic_only'])
            self.assertEqual(set(partial['files']),
                             {'uplink.log', 'physical.pcap', 'physical.stderr'})
            self.assertIn('downlink.log', partial['unavailable'])
            self.assertIn('observation.json', partial['unavailable'])
            with self.assertRaises(FileNotFoundError):
                context.collect()
            capture_receipt.unlink()
            uncertain = context.collect_diagnostic()
            self.assertEqual(set(uncertain['files']), {'uplink.log'})
            self.assertIn('writers are not verified closed',
                          uncertain['unavailable']['physical.pcap'])
            receipt.unlink()
            with self.assertRaises(FileNotFoundError):
                context.collect_diagnostic()
