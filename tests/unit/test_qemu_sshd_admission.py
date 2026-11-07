"""Offline checks for the owned guest sshd attestation."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from infrastructure.qemu.qemu import BoundDomain
from modules.infrastructure.qemu import sshd_admission
from modules.infrastructure.qemu.deployment_state import GuestAllocation, GuestBinding, OwnerWorkspace
from modules.infrastructure.qemu.runtime import Deployment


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
