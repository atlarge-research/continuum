"""Foreground host-lock transport tests use local owned children, never SSH guests."""

import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from infrastructure.machine import Machine, physical_ssh_arguments
from modules.infrastructure.qemu import host_transport


class QemuHostTransportTests(unittest.TestCase):
    """Preserve explicit SSH policy and fail before subsequent work after lease loss."""

    def setUp(self):
        self.owner = SimpleNamespace(name='alice@worker')
        self.request = {'uid': 1002, 'login': 'alice', 'machine_id': 'a' * 32,
                        'root': '/private/run', 'real_root': '/disk/run', 'libvirt_uid': 64055}

    def child(self, *, wrong_identity=False):
        """A real pipe-driven process speaking only the lock acknowledgement protocol."""
        fields = {key: self.request[key] for key in ('uid', 'login', 'machine_id')}
        if wrong_identity:
            fields['uid'] += 1
        code = ('import json,os,sys\n'
                f'fields=json.loads({json.dumps(json.dumps(fields))})\n'
                'fields.update(held=True,pid=os.getpid(),start_ticks="1")\n'
                'print(json.dumps(fields),flush=True)\n'
                'assert sys.stdin.readline()=="release\\n"\n'
                'print(json.dumps({"released":True}),flush=True)\n')
        return [sys.executable, '-I', '-c', code]

    def test_physical_connection_uses_existing_trust_and_literal_command(self):
        """Physical SSH never substitutes guest keys or disables host-key checking."""
        argv = physical_ssh_arguments({}, self.owner.name, ['printf', 'literal $(text); value'])
        self.assertIn('StrictHostKeyChecking=yes', argv)
        self.assertIn('ControlPath=none', argv)
        self.assertEqual(argv[-2:], ['alice@worker', "printf 'literal $(text); value'"])
        self.assertNotIn('-i', argv)

    def test_foreground_lock_acquires_releases_and_reaps_owned_process(self):
        """The parent holds stdin until release and requires a successful acknowledgement."""
        lease = host_transport.OwnerLease(self.owner, {}, self.request)
        with patch.object(host_transport, 'physical_ssh_arguments', return_value=self.child()):
            with lease:
                lease.check()
                self.assertEqual(lease.observation['uid'], 1002)
            self.assertEqual(lease.process.returncode, 0)

    def test_wrong_owner_identity_and_lost_connection_fail_closed(self):
        """Malformed ownership never opens the body; lost locks reject subsequent effects."""
        lease = host_transport.OwnerLease(self.owner, {}, self.request)
        with patch.object(host_transport, 'physical_ssh_arguments',
                          return_value=self.child(wrong_identity=True)):
            with self.assertRaisesRegex(ValueError, 'identity differs'):
                with lease:
                    self.fail('unverified lease admitted')
        self.assertIsNotNone(lease.process.returncode)
        with patch.object(host_transport, 'physical_ssh_arguments', return_value=self.child()):
            with self.assertRaisesRegex(RuntimeError, 'connection lost'):
                with lease:
                    lease.process.kill()
                    lease.process.wait(timeout=5)
                    lease.check()
        self.assertIsNotNone(lease.process.returncode)

    def test_owner_workspace_response_is_bound_to_request(self):
        """The coordinator compares foreign observations without resolving their paths."""
        response = {key: self.request[key] for key in ('uid', 'login', 'machine_id',
                                                      'root', 'real_root')}
        owner = SimpleNamespace(name='alice@worker', process_on_owner=Mock(
            return_value=[([json.dumps(response)], [])]))
        self.assertEqual(host_transport.query(owner, {}, 'inspect', self.request), response)
        response['real_root'] = '/wrong'
        owner.process_on_owner.return_value = [([json.dumps(response)], [])]
        with self.assertRaisesRegex(ValueError, 'response differs'):
            host_transport.query(owner, {}, 'inspect', self.request)

    def test_lost_lock_release_preserves_original_body_failure_with_uncertainty(self):
        lease = host_transport.OwnerLease(self.owner, {}, self.request)
        failure = ValueError('original workload failure')
        with patch.object(host_transport, 'physical_ssh_arguments', return_value=self.child()):
            with self.assertRaises(ValueError) as raised:
                with lease:
                    lease.process.kill()
                    lease.process.wait(timeout=5)
                    raise failure
        self.assertIs(raised.exception, failure)
        self.assertIn('release failed', ' '.join(failure.__notes__))

    def test_machine_guard_precedes_any_subprocess(self):
        """All commands using an active physical transport see the allocation guard."""
        machine = Machine('local', True)
        machine._continuum_operation_guard = Mock(side_effect=RuntimeError('lost lock'))
        with patch('infrastructure.machine.subprocess.Popen') as process:
            with self.assertRaisesRegex(RuntimeError, 'lost lock'):
                machine.process({}, ['true'])
        process.assert_not_called()
