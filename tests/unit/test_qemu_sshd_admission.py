"""Offline checks for the owned guest sshd attestation."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from infrastructure.qemu.qemu import BoundDomain
from modules.infrastructure.qemu import sshd_admission
from modules.infrastructure.qemu.deployment_state import GuestAllocation, GuestBinding, OwnerWorkspace
from modules.infrastructure.qemu.runtime import Deployment


_FOCAL_EXEC_STATUS = (
    " ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; "
    "pid=0 ; code=(null) ; status=0/0 }"
)
# Captured from systemd 245; unset optional Exec properties are omitted even with --all.
_FOCAL_UNIT_SHOW = "\n".join((
    "MainPID=753",
    "ExecStartPre={ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -t" + _FOCAL_EXEC_STATUS,
    "ExecStart={ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D $SSHD_OPTS" + _FOCAL_EXEC_STATUS,
    "ExecReload={ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -t" + _FOCAL_EXEC_STATUS,
    "ExecReload={ path=/bin/kill ; argv[]=/bin/kill -HUP $MAINPID" + _FOCAL_EXEC_STATUS,
    "Environment=",
    "EnvironmentFiles=/etc/default/ssh (ignore_errors=yes)",
    "RootDirectory=",
    "RootImage=",
    "TriggeredBy=",
    "LoadState=loaded",
    "ActiveState=active",
    "SubState=running",
    "FragmentPath=/lib/systemd/system/ssh.service",
    "DropInPaths=",
    "NeedDaemonReload=no",
    "",
))
_FOCAL_LISTENERS = (
    'LISTEN  0       128      0.0.0.0:22   0.0.0.0:*  users:(("sshd",pid=753,fd=3))  \n'
    'LISTEN  0       128         [::]:22      [::]:*  users:(("sshd",pid=753,fd=4))  \n'
)


class QemuSshdGuestParserTests(unittest.TestCase):
    """Exercise stock Focal serialization without relaxing daemon policy checks."""

    def setUp(self):
        self.namespace = {"__name__": "fixture"}
        # Exercise the embedded guest program without connecting to a guest.
        exec(sshd_admission._PROBE, self.namespace)  # pylint: disable=exec-used,protected-access

    def service(self, output):
        """Parse supplied systemctl output through the real guest probe."""
        self.namespace["command"] = lambda *_args: output.encode()
        return self.namespace["unit_properties"]("ssh.service", self.namespace["PROPERTIES"])

    def test_focal_repeated_reload_and_omitted_optional_commands(self):
        """Actual systemd 245 records preserve both ordered reload commands."""
        service = self.service(_FOCAL_UNIT_SHOW)
        self.assertEqual(service["ExecCondition"], "")
        self.assertEqual(service["ExecStartPost"], "")
        self.assertEqual(self.namespace["validate_service"](service, "inactive"), 753)

    def test_focal_listener_trailing_whitespace(self):
        """Actual ss rows with trailing blanks retain exact process ownership."""
        self.namespace["validate_listeners"](_FOCAL_LISTENERS, 753, "192.168.100.2", 22)

    def test_combined_reload_and_explicit_empty_optional_properties(self):
        """The modern single-line command list remains an accepted stock unit."""
        output = _FOCAL_UNIT_SHOW.replace(
            _FOCAL_EXEC_STATUS + "\nExecReload={ path=/bin/kill",
            _FOCAL_EXEC_STATUS + " { path=/bin/kill",
        )
        output += "ExecCondition=\nExecStartPost=\n"
        output = output.replace("/lib/systemd/", "/usr/lib/systemd/")
        output = output.replace("/bin/kill", "/usr/bin/kill")
        self.assertEqual(self.namespace["validate_service"](self.service(output), "inactive"), 753)

    def test_unit_properties_reject_missing_required_or_invalid_records(self):
        """Only the two optional command properties may be absent."""
        rows = _FOCAL_UNIT_SHOW.strip().splitlines()
        required = set(self.namespace["PROPERTIES"]) - {"ExecCondition", "ExecStartPost"}
        invalid = [
            "\n".join(row for row in rows if not row.startswith(key + "="))
            for key in sorted(required)
        ]
        invalid.extend("\n".join(rows + [row]) for row in (
            "MainPID=753", "Environment=", "Unrequested=", "malformed", "=value",
        ))
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.service(output)

    def test_optional_properties_are_only_defaulted_when_requested(self):
        """A socket-only query must retain its exact requested property set."""
        self.namespace["command"] = lambda *_args: b"ActiveState=inactive\n"
        self.assertEqual(
            self.namespace["unit_properties"]("ssh.socket", ("ActiveState",)),
            {"ActiveState": "inactive"},
        )

    def test_focal_serialization_preserves_override_and_command_rejection(self):
        """Repeated records must not erase extra, reordered or overridden commands."""
        rows = _FOCAL_UNIT_SHOW.strip().splitlines()
        reloads = [row for row in rows if row.startswith("ExecReload=")]
        invalid = [
            "\n".join([row for row in rows if not row.startswith("ExecReload=")] + reloads[::-1]),
        ]
        invalid.extend("\n".join(rows + [row]) for row in (
            reloads[0],
            "ExecStartPre={ path=/bin/true ; argv[]=/bin/true ; }",
            "ExecStart={ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D ; }",
            "ExecCondition={ path=/bin/true ; argv[]=/bin/true ; }",
            "ExecStartPost={ path=/bin/true ; argv[]=/bin/true ; }",
        ))
        invalid.append(_FOCAL_UNIT_SHOW.replace("DropInPaths=", "DropInPaths=/tmp/override"))
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.namespace["validate_service"](self.service(output), "inactive")

    def test_focal_listeners_reject_wrong_pid_or_multiple_owners(self):
        """Whitespace tolerance must not loosen the exact ownership expression."""
        for output in (
            _FOCAL_LISTENERS.replace("pid=753", "pid=754"),
            _FOCAL_LISTENERS.replace('fd=3))', 'fd=3),("sshd",pid=754,fd=5))'),
        ):
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.namespace["validate_listeners"](output, 753, "192.168.100.2", 22)


def _deployment():
    workspace = Path("/allocation")
    base = workspace / ".continuum"
    name = "cloud1_operator"
    disk = base / "images" / f"{name}.qcow2"
    seed = base / "images" / f"user_data_{name}.img"
    guest = GuestBinding(1, "local", "operator", name, "test-uuid", "192.168.100.2", disk, seed)
    return Deployment(
        (OwnerWorkspace("local", "operator", workspace),),
        (GuestAllocation(1, "local", name, guest.ip),),
        (guest,),
        (BoundDomain("local", guest.uuid, name, (str(disk), str(seed))),),
        base / "ssh/id_rsa_continuum",
        base / "ssh/known_hosts",
    )


def _capture_rows(digest="a"):
    identity = {
        "pid": 41, "start_ticks": 991, "effective_sha256": "sha256:" + digest * 64,
        "connection": ["192.168.0.1", "192.168.100.2", 22],
        "boot_id": "8dbb0f0c-7c9a-469f-a986-e0c67689108a",
    }
    return (
        json.dumps(dict(identity, reload_after=20)).encode(),
        json.dumps(dict(identity, reloaded=True)).encode(),
    )


class QemuSshdAdmissionTests(unittest.TestCase):
    """Test exact guest scoping, fresh SSH proof and fixed guest-side checks."""

    def multi_owner(self):
        """Foreign disk paths remain literal owner-local identities."""
        local = _deployment()
        guest = replace(local.bindings[0], vm_id=2, owner_id='operator@worker',
                        name='cloud2_operator', ip='192.168.100.3', uuid='remote-uuid',
                        overlay_path=Path('/foreign/real-root/cloud2.qcow2'),
                        cloud_init_path=Path('/foreign/real-root/cloud2.img'))
        return replace(local, owners=(*local.owners, OwnerWorkspace(
            guest.owner_id, 'operator', Path('/remote/allocation'))),
            allocations=(*local.allocations, GuestAllocation(
                2, guest.owner_id, guest.name, guest.ip)), bindings=(*local.bindings, guest),
            domains=(*local.domains, BoundDomain(guest.owner_id, guest.uuid, guest.name,
                (str(guest.overlay_path), str(guest.cloud_init_path)))), guard_check=Mock())

    def test_multi_owner_scope_keeps_central_trust_and_proves_each_guest(self):
        deployment = self.multi_owner()
        rows = [*_capture_rows(), *(json.dumps({**json.loads(raw),
            'connection': ['192.168.0.1', '192.168.100.3', 22]}).encode()
            for raw in _capture_rows())]
        with patch.object(sshd_admission, '_ssh', return_value=['/usr/bin/ssh']) as trust, \
             patch.object(sshd_admission, '_capture', side_effect=rows) as capture:
            proofs = sshd_admission.attest_sshd(deployment, (1, 2))
        self.assertEqual(proofs[2].guest, deployment.bindings[1])
        trust.assert_called_once_with(deployment.ssh_key, deployment.known_hosts)
        self.assertEqual(capture.call_count, 4)
        self.assertIn('cloud2_operator@192.168.100.3', capture.call_args.args[0])
        self.assertGreaterEqual(deployment.guard_check.call_count, 4)

    def test_multi_owner_mismatches_and_lost_guard_precede_transport(self):
        deployment = self.multi_owner()
        guest = deployment.bindings[1]
        variants = [replace(deployment, owners=deployment.owners + deployment.owners[1:]),
                    replace(deployment, owners=deployment.owners[1:]),
                    replace(deployment, guard_check=None),
                    replace(deployment, ssh_key=Path('/remote/allocation/.continuum/ssh/key')),
                    replace(deployment, allocations=deployment.allocations[:1])]
        variants.extend(replace(deployment, bindings=(deployment.bindings[0], replace(guest,
            **change))) for change in ({'owner_id': 'unadmitted'}, {'owner_login': 'foreign'},
                {'overlay_path': Path('/foreign/other.qcow2')}, {'uuid': 'wrong-uuid'}))
        for changed in variants:
            with self.subTest(changed=changed), patch.object(sshd_admission, '_capture') as capture:
                with self.assertRaises(ValueError):
                    sshd_admission.attest_sshd(changed, (1, 2))
                capture.assert_not_called()
        deployment.guard_check.side_effect = RuntimeError('owner lock lost')
        with patch.object(sshd_admission, '_capture') as capture:
            with self.assertRaisesRegex(RuntimeError, 'owner lock lost'):
                sshd_admission.attest_sshd(deployment, (1, 2))
        capture.assert_not_called()

    def test_attestation_requires_a_second_pinned_connection(self):
        """The forwarding proof binds the same live daemon and config."""
        deployment = _deployment()
        with (
            patch.object(sshd_admission, "_ssh", return_value=["/usr/bin/ssh", "-F", "/dev/null"]),
            patch.object(sshd_admission, "_capture", side_effect=_capture_rows()) as capture,
        ):
            proofs = sshd_admission.attest_sshd(deployment, (1,))
        self.assertEqual(tuple(proofs), (1,))
        self.assertEqual(proofs[1].guest, deployment.bindings[0])
        self.assertEqual(proofs[1].daemon_pid, 41)
        self.assertEqual(proofs[1].daemon_start_ticks, 991)
        self.assertEqual(proofs[1].effective_config_sha256, "sha256:" + "a" * 64)
        self.assertEqual(capture.call_count, 2)
        for item in capture.call_args_list:
            argv, _environment, timeout, limit = item.args
            self.assertIn("HostKeyAlgorithms=ssh-ed25519", argv)
            self.assertIn("cloud1_operator@192.168.100.2", argv)
            self.assertGreater(timeout, 0)
            self.assertLessEqual(limit, 8192)

    def test_admission_rejects_drift_or_missing_reload(self):
        """A successful SSH connection alone cannot attest a loaded policy."""
        first, second = _capture_rows()
        observed = json.loads(second)
        for change in (
            {"effective_sha256": "sha256:" + "b" * 64},
            {"start_ticks": 992},
            {"connection": ["192.168.0.4", "192.168.100.2", 22]},
            {"reloaded": False},
        ):
            with self.subTest(change=change):
                with (
                    patch.object(sshd_admission, "_ssh", return_value=["/usr/bin/ssh"]),
                    patch.object(sshd_admission, "_capture",
                                 side_effect=(first, json.dumps(observed | change).encode())),
                    self.assertRaisesRegex(RuntimeError, "sshd.*(changed|reload)"),
                ):
                    sshd_admission.attest_sshd(_deployment(), (1,))

    def test_mismatched_binding_rejects_before_transport(self):
        """A guest omitted from exact libvirt bindings cannot be touched."""
        deployment = replace(_deployment(), domains=())
        with patch.object(sshd_admission, "_capture") as capture:
            with self.assertRaisesRegex(ValueError, "binding"):
                sshd_admission.attest_sshd(deployment, (1,))
        capture.assert_not_called()

    def test_guest_script_rejects_overrides_socket_activation_and_wrong_listener(self):
        """Evaluate the real guest-side parser against representative outputs."""
        namespace = {"__name__": "fixture"}
        exec(sshd_admission._PROBE, namespace)  # pylint: disable=exec-used
        service = {
            "FragmentPath": "/lib/systemd/system/ssh.service", "DropInPaths": "",
            "NeedDaemonReload": "no", "LoadState": "loaded", "ActiveState": "active",
            "SubState": "running", "MainPID": "41", "Environment": "",
            "EnvironmentFiles": "/etc/default/ssh (ignore_errors=yes)",
            "RootDirectory": "", "RootImage": "", "TriggeredBy": "",
            "ExecCondition": "", "ExecStartPost": "",
            "ExecStartPre": "{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -t ; }",
            "ExecStart": "{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D $SSHD_OPTS ; }",
            "ExecReload": "{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -t ; } "
                          "{ path=/bin/kill ; argv[]=/bin/kill -HUP $MAINPID ; }",
        }
        self.assertEqual(namespace["validate_service"](service, "inactive"), 41)
        for change, socket in (
            ({"DropInPaths": "/etc/systemd/system/ssh.service.d/local.conf"}, "inactive"),
            ({"ExecStart": "{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D -f /tmp/x ; }"},
             "inactive"),
            ({"TriggeredBy": "ssh.socket"}, "inactive"),
            ({}, "active"),
        ):
            with self.subTest(change=change, socket=socket), self.assertRaises(ValueError):
                namespace["validate_service"](service | change, socket)
        validate = namespace["validate_listeners"]
        row = 'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=41,fd=3))'
        validate(row, 41, "192.168.100.2", 22)
        with self.assertRaises(ValueError):
            validate(row.replace("pid=41", "pid=42"), 41, "192.168.100.2", 22)

    def test_reload_requires_fresh_ordered_logs_from_same_daemon_and_boot(self):
        """A stale or unrelated listening message is insufficient."""
        namespace = {"__name__": "fixture"}
        exec(sshd_admission._PROBE, namespace)  # pylint: disable=exec-used
        snapshot = json.loads(_capture_rows()[0])
        boot = snapshot["boot_id"].replace("-", "")

        def entry(stamp, message, *, pid="41", boot_id=boot):
            return json.dumps({
                "_PID": pid, "_BOOT_ID": boot_id,
                "__MONOTONIC_TIMESTAMP": str(stamp), "MESSAGE": message,
            })

        listen = "Server listening on 0.0.0.0 port 22."
        restart = "Received SIGHUP; restarting."
        proof = namespace["reload_observed"]
        self.assertTrue(proof("\n".join((entry(21, restart), entry(22, listen))), snapshot, 20))
        for evidence in (
            (entry(20, restart), entry(22, listen)),
            (entry(21, restart, pid="42"), entry(22, listen)),
            (entry(21, restart, boot_id="stale"), entry(22, listen)),
            (entry(22, listen), entry(21, restart)),
        ):
            with self.subTest(evidence=evidence):
                self.assertFalse(proof("\n".join(evidence), snapshot, 20))

    def test_reload_runs_config_test_before_the_only_mutation(self):
        """A failed stock sshd config test cannot reload the guest service."""
        namespace = {"__name__": "fixture"}
        exec(sshd_admission._PROBE, namespace)  # pylint: disable=exec-used
        snapshot = json.loads(_capture_rows()[0])
        calls = []
        namespace["snapshot"] = lambda *_args: dict(snapshot)
        namespace["await_reload"] = lambda *_args: calls.append(("wait for proof",))
        namespace["command"] = lambda *args: calls.append(args)
        namespace["probe"]({"mode": "reload"}, "fixture")
        self.assertEqual(calls, [
            ("/usr/sbin/sshd", "-t"),
            ("/usr/bin/systemctl", "reload", "ssh.service"),
            ("wait for proof",),
        ])
        calls.clear()

        def failed_test(*args):
            calls.append(args)
            raise subprocess.CalledProcessError(1, args)

        namespace["command"] = failed_test
        with self.assertRaises(subprocess.CalledProcessError):
            namespace["probe"]({"mode": "reload"}, "fixture")
        self.assertEqual(calls, [("/usr/sbin/sshd", "-t")])
