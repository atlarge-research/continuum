"""Offline tests for exact guest reverse registry forwarding."""

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from dataclasses import replace

from infrastructure import oci_image_identity as oci
from infrastructure import pinned_image_registry as pinned
from infrastructure import registry_forwarding as forwards
from input.configuration.image_requirements import ImageDeclaration
from modules.infrastructure.qemu.deployment_state import GuestBinding
from tests.unit.test_oci_image_identity import WASI_CONFIG, WASI_MANIFEST


AUTHORITY = "127.0.0.1:15243"
NONCE = "c" * 32
OWNER = "benchmark.stage:classify"
LEAF = "sha256:" + "a" * 64
CONFIG = "sha256:" + "b" * 64


def _binding(vm_id):
    name = f"endpoint{vm_id}_owner"
    images = Path("/private/.continuum/images")
    return GuestBinding(
        vm_id, "local", "host-owner", name, f"10000000-0000-0000-0000-{vm_id:012d}",
        f"192.0.2.{vm_id}", images / (name + ".qcow2"), images / f"user_data_{name}.img",
    )


def _images(vm_ids=(2, 4)):
    pin = ImageDeclaration(
        OWNER, "publisher", "docker.io/example/image@" + LEAF, "publisher:pilot",
        vm_ids, "linux/amd64", CONFIG,
    )
    identity = oci.ImageIdentity(
        oci.LeafManifest(LEAF, oci.BlobDescriptor(CONFIG, 8, "config"), ()), "linux/amd64",
    )
    staged = pinned.StagedImage(
        pin.local_name, f"{AUTHORITY}/publisher@{LEAF}", identity, ((OWNER, "publisher"),),
    )
    return (pin,), (staged,)


def _mixed_images():
    """Keep image platform evidence distinct from the admitted Linux execution host."""
    declarations, images = _images((2,))
    linux = replace(declarations[0], owner="software.module:base", role="base")
    image = replace(images[0], bindings=((linux.owner, linux.role),))
    leaf = "sha256:" + hashlib.sha256(WASI_MANIFEST).hexdigest()
    config = "sha256:" + hashlib.sha256(WASI_CONFIG).hexdigest()
    wasm = ImageDeclaration(
        OWNER, "wasm", "docker.io/example/wasm@" + leaf, "wasm:pilot", (2, 4), "wasi/wasm", config
    )
    identity = oci.verify_leaf(
        WASI_MANIFEST, WASI_CONFIG, leaf, "wasi/wasm", expected_config_digest=config
    )
    staged = pinned.StagedImage(
        wasm.local_name, f"{AUTHORITY}/wasm@{leaf}", identity, ((wasm.owner, wasm.role),)
    )
    return (linux, wasm), (image, staged)


class RegistryForwardingTests(unittest.TestCase):
    """Exercise binding, lifecycle and process ownership without real SSH."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.key = self.directory / "private_key"
        self.known = self.directory / "known_hosts"
        for path in (self.key, self.known):
            path.write_text("fixture", encoding="utf-8")
            path.chmod(0o600)
        self.registry = pinned.OwnedRegistry(AUTHORITY, AUTHORITY, "d" * 64, True, NONCE)
        self.guests = {vm_id: _binding(vm_id) for vm_id in (2, 3, 4)}
        self.declarations, self.staged = _images()
        self.children = []

    def _admissions(self):
        return {
            vm_id: forwards.ActiveSSHDProof(
                self.guests[vm_id], 100 + vm_id, 1000 + vm_id, CONFIG,
            )
            for vm_id in (2, 4)
        }

    def _start(self, argv, vm_id):
        handle = mock.Mock(spec=["vm_id", "assert_live", "close"])
        handle.vm_id = vm_id
        handle.assert_live.return_value = None
        self.children.append((argv, handle))
        return handle

    def _context(self, admissions=None):
        return forwards.registry_forwards(
            self.registry, self.declarations, self.staged, self.guests,
            ssh_key=self.key, known_hosts=self.known,
            ssh_admissions=self._admissions() if admissions is None else admissions,
        )

    def test_shared_forward_verifies_mapped_alias_without_owned_nonce(self):
        """Strict SSH proofs also cover shared content under its physical alias."""
        self.registry = pinned.SharedRegistry(AUTHORITY, "continuum/course")
        image = self.staged[0]
        physical = self.registry.destination(self.declarations[0])
        self.staged = (replace(image, immutable_ref=
                              f"{AUTHORITY}/{physical.partition(':')[0]}@{LEAF}"),)
        start = mock.patch.object(forwards, "_start_forward", side_effect=self._start)
        with start, mock.patch.object(forwards, "_probe", return_value=True) as probe:
            with self._context() as active:
                self.assertEqual(active.vm_ids, (2, 4))
        for call in probe.call_args_list:
            payload = call.args[1]
            if payload["mode"] == "verify":
                self.assertIsNone(payload["nonce"])
                self.assertEqual(payload["images"][0]["alias"], physical)
        for _, child in self.children:
            child.close.assert_called_once()

    def test_only_exact_targets_receive_strict_loopback_forwards(self):
        """No host SSH state or unassigned guest can enter the tunnel set."""
        with mock.patch.object(forwards, "_start_forward", side_effect=self._start):
            with mock.patch.object(forwards, "_probe", return_value=True) as probe:
                with self._context() as active:
                    self.assertEqual(active.vm_ids, (2, 4))
                    self.assertIs(active.registry, self.registry)
                    self.assertEqual(active.guests, (self.guests[2], self.guests[4]))
                    active.assert_live()
        self.assertEqual([handle.vm_id for _, handle in self.children], [2, 4])
        for argv, handle in self.children:
            self.assertEqual(argv[:3], ["/usr/bin/ssh", "-F", "/dev/null"])
            for option in (
                "BatchMode=yes", "GlobalKnownHostsFile=/dev/null", "StrictHostKeyChecking=yes",
                "IdentityAgent=none", "IdentitiesOnly=yes", "ControlMaster=no",
                "ControlPath=none", "UpdateHostKeys=no", "ExitOnForwardFailure=yes",
            ):
                self.assertIn(option, argv)
            self.assertIn(str(self.key), argv)
            self.assertIn(f"UserKnownHostsFile={self.known}", argv)
            self.assertEqual(argv[argv.index("-R") + 1], f"{AUTHORITY}:{AUTHORITY}")
            expected = f"endpoint{handle.vm_id}_owner@192.0.2.{handle.vm_id}"
            self.assertEqual(argv[-2:], ["--", expected])
            handle.close.assert_called_once()
        payloads = [call.args[1] for call in probe.call_args_list]
        self.assertEqual([payload["mode"] for payload in payloads],
                         ["admit", "verify", "admit", "verify"])
        self.assertEqual([payload["effective_config_sha256"] for payload in payloads[::2]],
                         [CONFIG, CONFIG])
        self.assertEqual([payload["daemon_pid"] for payload in payloads[::2]], [102, 104])
        self.assertEqual([payload["daemon_start_ticks"] for payload in payloads[::2]],
                         [1002, 1004])
        for payload in payloads[1::2]:
            self.assertEqual(payload["nonce"], NONCE)
            self.assertEqual(payload["images"][0]["leaf"], LEAF)
            self.assertEqual(payload["images"][0]["alias"], "publisher:pilot")

    def test_mixed_platforms_forward_exact_target_union_and_per_guest_metadata(self):
        """WASI adds metadata obligations only on the explicitly assigned Linux guests."""
        self.declarations, self.staged = _mixed_images()
        with mock.patch.object(forwards, "_start_forward", side_effect=self._start), mock.patch.object(
            forwards, "_probe", return_value=True
        ) as probe:
            with self._context() as active:
                self.assertEqual(active.vm_ids, (2, 4))
                self.assertEqual(active.guests, (self.guests[2], self.guests[4]))
        payloads = {
            call.args[2]: call.args[1]
            for call in probe.call_args_list
            if call.args[1]["mode"] == "verify"
        }
        self.assertEqual(
            {row["alias"] for row in payloads[2]["images"]}, {"publisher:pilot", "wasm:pilot"}
        )
        self.assertEqual({row["alias"] for row in payloads[4]["images"]}, {"wasm:pilot"})
        wasm = next(row for row in payloads[4]["images"] if row["alias"] == "wasm:pilot")
        self.assertEqual(
            (wasm["leaf"], wasm["config"], wasm["size"]),
            (self.staged[1].identity.manifest_digest, self.staged[1].identity.config_digest, 654),
        )
        for argv, handle in self.children:
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn(f"UserKnownHostsFile={self.known}", argv)
            self.assertIn("IdentityAgent=none", argv)
            handle.close.assert_called_once()

    def test_mixed_staged_tampering_and_nonforwardable_arm_never_reach_ssh(self):
        """Admission retains every binding, immutable identity and host-scope proof."""
        declarations, staged = _mixed_images()
        linux, wasm = staged
        variants = (
            (
                declarations,
                (linux, replace(wasm, identity=replace(wasm.identity, platform="linux/amd64"))),
            ),
            (
                declarations,
                (linux, replace(wasm, identity=replace(wasm.identity, platform="unknown/unknown"))),
            ),
            (declarations, (linux, replace(wasm, bindings=((OWNER, "wrong"),)))),
            (declarations, (linux,)),
            (declarations, (linux, wasm, wasm)),
            (declarations, (*staged, replace(wasm, local_name="extra", bindings=((OWNER, "extra"),)))),
            (declarations, (linux, replace(wasm, local_name="wrong"))),
            (
                declarations,
                (linux, replace(wasm, immutable_ref=wasm.immutable_ref.replace("/wasm@", "/other@"))),
            ),
            (
                declarations,
                (linux, replace(wasm, immutable_ref=wasm.immutable_ref.replace("15243", "15244"))),
            ),
            (
                declarations,
                (
                    linux,
                    replace(
                        wasm,
                        identity=replace(
                            wasm.identity, manifest=replace(wasm.identity.manifest, digest=LEAF)
                        ),
                    ),
                ),
            ),
            (
                declarations,
                (
                    linux,
                    replace(
                        wasm,
                        identity=replace(
                            wasm.identity,
                            manifest=replace(
                                wasm.identity.manifest,
                                config=replace(wasm.identity.manifest.config, digest=CONFIG),
                            ),
                        ),
                    ),
                ),
            ),
            (
                declarations,
                (
                    linux,
                    replace(
                        wasm,
                        identity=replace(
                            wasm.identity,
                            manifest=replace(
                                wasm.identity.manifest,
                                config=replace(wasm.identity.manifest.config, size=0),
                            ),
                        ),
                    ),
                ),
            ),
        )
        for platform in ("linux/arm64", "linux/arm64/v8"):
            variants += (
                (
                    (replace(declarations[1], platform=platform),),
                    (replace(wasm, identity=replace(wasm.identity, platform=platform)),),
                ),
            )
        for index, (pins, images) in enumerate(variants):
            self.declarations, self.staged = pins, images
            with self.subTest(index=index), mock.patch.object(
                forwards, "_probe"
            ) as probe, mock.patch.object(forwards, "_start_forward") as start:
                with self.assertRaises(ValueError):
                    with self._context():
                        self.fail("Invalid staged metadata reached guests")
                probe.assert_not_called()
                start.assert_not_called()

    def test_wasi_cannot_supply_an_unadmitted_target_or_missing_sshd_proof(self):
        self.declarations, self.staged = _mixed_images()
        for guests, admissions in (
            ({2: self.guests[2]}, self._admissions()),
            (self.guests, {2: self._admissions()[2]}),
        ):
            with mock.patch.object(forwards, "_probe") as probe, mock.patch.object(
                forwards, "_start_forward"
            ) as start:
                with self.assertRaises(ValueError):
                    with forwards.registry_forwards(
                        self.registry,
                        self.declarations,
                        self.staged,
                        guests,
                        ssh_key=self.key,
                        known_hosts=self.known,
                        ssh_admissions=admissions,
                    ):
                        self.fail("Missing admitted target reached guests")
                probe.assert_not_called()
                start.assert_not_called()

    def test_partial_failure_closes_handles_in_reverse_and_preserves_primary_error(self):
        """Cleanup errors cannot replace the failure that stopped startup."""
        closed = []

        def start(argv, vm_id):
            handle = self._start(argv, vm_id)
            def close():
                closed.append(vm_id)
                if vm_id == 4:
                    raise RuntimeError("cleanup")
            handle.close.side_effect = close
            return handle

        with mock.patch.object(forwards, "_start_forward", side_effect=start):
            with mock.patch.object(
                forwards, "_probe", side_effect=[True, True, True, RuntimeError("wrong nonce")],
            ):
                with self.assertLogs(forwards.__name__, level="WARNING"):
                    with self.assertRaisesRegex(RuntimeError, "wrong nonce"):
                        with self._context():
                            self.fail("Partial binding escaped")
        self.assertEqual(closed, [4, 2])

    def test_rejects_unadmitted_vm_and_missing_nonce_before_ssh(self):
        """Exact guest ID and listener evidence are prerequisites for any remote action."""
        with mock.patch.object(forwards, "_start_forward") as start:
            with mock.patch.object(forwards, "_probe") as probe:
                self.guests[4] = _binding(3)
                with self.assertRaisesRegex(ValueError, "VM 4"):
                    with self._context():
                        self.fail("Wrong guest")
                self.guests[4] = _binding(4)
                self.registry = pinned.OwnedRegistry(AUTHORITY, AUTHORITY, "d" * 64, True)
                with self.assertRaisesRegex(ValueError, "nonce"):
                    with self._context():
                        self.fail("Missing nonce")
        start.assert_not_called()
        probe.assert_not_called()

    def test_requires_exact_active_daemon_receipts_and_verifies_each_before_next_start(self):
        """Missing receipts and unsafe first listener cannot affect any later VM."""
        admissions = self._admissions()
        with mock.patch.object(forwards, "_probe") as probe:
            with self.assertRaisesRegex(ValueError, "active sshd"):
                with self._context({2: admissions[2]}):
                    self.fail("Missing daemon proof")
            with self.assertRaisesRegex(ValueError, "active sshd"):
                with self._context({2: admissions[4], 4: admissions[2]}):
                    self.fail("Crossed daemon proof")
        probe.assert_not_called()

        with mock.patch.object(forwards, "_start_forward", side_effect=self._start):
            with mock.patch.object(
                forwards, "_probe", side_effect=[True, RuntimeError("unsafe listener")],
            ):
                with self.assertRaisesRegex(RuntimeError, "unsafe listener"):
                    with self._context(admissions):
                        self.fail("Unsafe listener")
        self.assertEqual([child.vm_id for _, child in self.children], [2])
        self.children[0][1].close.assert_called_once()

    def test_replaced_daemon_refuses_open_for_that_vm(self):
        """Recheck each admitted daemon before opening its forward."""
        def probe(_argv, payload, vm_id, **_options):
            if payload["mode"] == "admit" and vm_id == 4:
                raise RuntimeError("daemon replaced")
            return True

        with mock.patch.object(forwards, "_start_forward", side_effect=self._start):
            with mock.patch.object(forwards, "_probe", side_effect=probe):
                with self.assertRaisesRegex(RuntimeError, "daemon replaced"):
                    with self._context():
                        self.fail("Replacement daemon admitted")
        self.assertEqual([child.vm_id for _, child in self.children], [2])
        self.children[0][1].close.assert_called_once()

    def test_mismatched_staged_authority_never_reaches_guests(self):
        """Require the immutable reference to use this exact owned registry."""
        staged = self.staged[0]
        self.staged = (pinned.StagedImage(
            staged.local_name, staged.immutable_ref.replace("15243", "15244"),
            staged.identity, staged.bindings,
        ),)
        with mock.patch.object(forwards, "_probe") as probe:
            with self.assertRaisesRegex(ValueError, "staged"):
                with self._context():
                    self.fail("Wrong staged registry")
        probe.assert_not_called()


class ChildHandleTests(unittest.TestCase):
    """Verify the real child lifecycle using a local non-SSH subprocess."""

    def test_child_exit_diagnostics_are_bounded_and_handle_is_reaped(self):
        """Retain a fixed amount of stderr while allowing the writer to finish."""
        # pylint: disable=protected-access
        child = forwards._start_forward([
            sys.executable, "-c", "import sys; sys.stderr.write('x' * 12000); sys.exit(6)",
        ], 2)
        self.addCleanup(child.close)
        self.assertEqual(child.process.wait(timeout=5), 6)
        with self.assertRaisesRegex(RuntimeError, r"VM 2 exited \(6\)"):
            child.assert_live()
        self.assertEqual(len(child.diagnostics), 4096)

    def test_child_inherits_the_callers_process_group(self):
        """A runner's process-group termination reaches the actual forward child."""
        # pylint: disable=protected-access
        child = forwards._start_forward([
            sys.executable, "-c", "import time; time.sleep(10)",
        ], 2)
        self.addCleanup(child.close)
        self.assertEqual(os.getpgid(child.process.pid), os.getpgrp())


class GuestProbeTests(unittest.TestCase):
    """Exercise the exact embedded guest program with local fakes."""

    def setUp(self):
        # pylint: disable=protected-access,exec-used
        self.scope = {"__name__": "fixture"}
        exec(forwards._GUEST_PROBE, self.scope)

    def test_policy_uses_connection_match_addresses_and_refuses_wildcard(self):
        """Use actual sshd Match context and fail before a forward can be opened."""
        environment = {"SSH_CONNECTION": "192.0.2.1 43210 192.0.2.2 22"}
        safe = b"usedns no\ngatewayports clientspecified\nallowtcpforwarding remote\n"
        wildcard = safe.replace(b"clientspecified", b"yes")
        digest = "sha256:" + hashlib.sha256(safe).hexdigest()
        with mock.patch.dict(os.environ, environment, clear=True):
            with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_name="guest")), mock.patch(
                "subprocess.run",
            ) as run:
                run.return_value.stdout = safe
                self.scope["policy"]("guest", digest)
                self.assertIn(
                    "user=guest,host=192.0.2.1,addr=192.0.2.1,laddr=192.0.2.2,lport=22",
                    run.call_args.args[0],
                )
                run.return_value.stdout = wildcard
                with self.assertRaisesRegex(ValueError, "active sshd"):
                    self.scope["policy"]("guest", digest)
                with self.assertRaisesRegex(ValueError, "GatewayPorts"):
                    self.scope["policy"]("guest", "sha256:" + hashlib.sha256(wildcard).hexdigest())

    def test_mixed_image_metadata_keeps_guest_execution_host_linux_x86_64_only(self):
        """The guest program verifies registry bytes without executing WASI artifacts."""
        declarations, images = _mixed_images()
        binding = pinned.OwnedRegistry(AUTHORITY, AUTHORITY, "d" * 64, True, NONCE)
        # pylint: disable=protected-access
        assigned = forwards._assigned_images(binding, declarations, images)
        data = {"mode": "verify", "port": 15243, "nonce": NONCE, "images": list(assigned[2].values())}
        read = mock.Mock()
        self.scope["read"] = read
        self.scope["listeners"] = mock.Mock(return_value=[AUTHORITY])
        for system, machine in (("Linux", "aarch64"), ("Darwin", "x86_64"), ("wasi", "wasm")):
            with self.subTest(system=system, machine=machine), mock.patch(
                "os.uname", return_value=mock.Mock(sysname=system, machine=machine)
            ):
                with self.assertRaisesRegex(ValueError, "execution-host platform"):
                    self.scope["probe"](data)
                read.assert_not_called()
        with mock.patch("os.uname", return_value=mock.Mock(sysname="Linux", machine="x86_64")):
            self.assertTrue(self.scope["probe"](data))
        self.assertEqual(read.call_count, 7)
        for call in read.call_args_list:
            self.assertEqual(call.args[0], 15243)
            self.assertEqual(call.args[2], NONCE)
        self.assertEqual(
            {call.args[-1] for call in read.call_args_list if "/blobs/" in call.args[1]}, {8, 654}
        )

    def test_active_daemon_checks_start_ticks_and_available_executable(self):
        """Reject PID reuse and non-stock executables from the actual guest process record."""
        check = self.scope["active_daemon"]
        proc_stat = "102 (sshd) S " + "0 " * 18 + "1002 0\n"
        with mock.patch("builtins.open", mock.mock_open(read_data=proc_stat)) as opened:
            with mock.patch("os.readlink", return_value="/usr/sbin/sshd") as readlink:
                check(102, 1002)
                opened.assert_called_with("/proc/102/stat", encoding="ascii")
                with self.assertRaisesRegex(ValueError, "daemon.*replaced"):
                    check(102, 1003)
                readlink.return_value = "/usr/bin/python3"
                with self.assertRaisesRegex(ValueError, "executable"):
                    check(102, 1002)
                readlink.side_effect = PermissionError
                check(102, 1002)

    def test_exact_byte_and_nonce_checks_reject_wrong_content(self):
        """Verify raw bytes and a single matching run header on every response."""
        blob = b"manifest\n "
        digest = "sha256:" + hashlib.sha256(blob).hexdigest()
        with mock.patch("http.client.HTTPConnection") as connection_type:
            response = connection_type.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = blob
            response.getheaders.return_value = [("X-Continuum-Registry-Run", NONCE)]
            self.scope["read"](15243, "/v2/proof/manifests/pilot", NONCE, digest, len(blob))
            response.read.return_value = blob.rstrip()
            with self.assertRaisesRegex(ValueError, "digest|size"):
                self.scope["read"](15243, "/v2/proof/manifests/pilot", NONCE, digest, len(blob))
            response.getheaders.return_value = [("X-Continuum-Registry-Run", "foreign")]
            with self.assertRaisesRegex(ValueError, "nonce"):
                self.scope["read"](15243, "/v2/proof/manifests/pilot", NONCE, digest, len(blob))
            response.status = 307
            with self.assertRaisesRegex(ValueError, "HTTP 307"):
                self.scope["read"](15243, "/v2/proof/manifests/pilot", NONCE, digest, len(blob))

    def test_shared_probe_checks_content_without_requiring_operator_nonce(self):
        """Operator registries lack run headers but must serve the exact pinned bytes."""
        blob = b"exact shared manifest"
        digest = "sha256:" + hashlib.sha256(blob).hexdigest()
        with mock.patch("http.client.HTTPConnection") as connection_type:
            response = connection_type.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = blob
            response.getheaders.return_value = []
            self.scope["read"](15243, "/v2/continuum/course/image/manifests/pilot",
                                None, digest, len(blob))
            response.read.return_value = blob + b" "
            with self.assertRaisesRegex(ValueError, "digest|size"):
                self.scope["read"](15243, "/v2/continuum/course/image/manifests/pilot",
                                    None, digest, len(blob))

    def test_platform_and_wildcard_listener_fail_before_http(self):
        """A wrong guest platform or wildcard socket cannot establish registry identity."""
        data = {"mode": "verify", "port": 15243, "nonce": NONCE, "images": []}
        with mock.patch("os.uname", return_value=mock.Mock(sysname="Linux", machine="aarch64")):
            with self.assertRaisesRegex(ValueError, "platform"):
                self.scope["probe"](data)
        self.scope["listeners"] = mock.Mock(return_value=["0.0.0.0:15243"])
        with mock.patch("os.uname", return_value=mock.Mock(sysname="Linux", machine="x86_64")):
            with self.assertRaisesRegex(ValueError, "loopback"):
                self.scope["probe"](data)
