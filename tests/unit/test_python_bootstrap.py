"""Offline admission and transport checks for the private Focal Python bundle."""

from dataclasses import FrozenInstanceError, replace
import hashlib
import io
import json
from pathlib import Path
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from modules.infrastructure.qemu import python_bootstrap as bootstrap


def _fixture():
    payload = b"reviewed fixture executable\n"
    files = ["python/bin/python3.12", "python/lib/libapt-pkg.so.6.0.0"] + [
        "python/lib/python3.12/site-packages/" + name + ".cpython-312-x86_64-linux-gnu.so"
        for name in ("apt_pkg", "apt_inst")
    ]
    directories = {str(parent) for file in files for parent in Path(file).parents
                   if str(parent) != "."}
    members = sorted([
        {"path": path, "kind": "directory", "mode": "0755"} for path in directories
    ] + [{"path": path, "kind": "file", "mode": "0755", "size": len(payload),
          "sha256": hashlib.sha256(payload).hexdigest()} for path in files],
                     key=lambda row: row["path"])
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as stream:
        for row in members:
            info = tarfile.TarInfo(row["path"])
            info.mode = int(row["mode"], 8)
            info.type = tarfile.DIRTYPE if row["kind"] == "directory" else tarfile.REGTYPE
            info.size = row.get("size", 0)
            stream.addfile(info, io.BytesIO(payload) if info.isfile() else None)
    return archive.getvalue(), json.dumps(members).encode()


class PythonBootstrapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive, self.manifest = _fixture()
        self.archive_path, self.manifest_path = self.root / "bundle.tar.gz", self.root / "members.json"
        self.archive_path.write_bytes(self.archive)
        self.manifest_path.write_bytes(self.manifest)
        self.target = bootstrap.PythonTarget("cloud1_operator", "192.168.100.3", "cloud1_operator")
        for name, value in (
            ("_ARTIFACT_SHA256", hashlib.sha256(self.archive).hexdigest()),
            ("_MANIFEST_SHA256", hashlib.sha256(self.manifest).hexdigest()),
        ):
            self.enterContext(patch.object(bootstrap, name, value))

    def prepare(self):
        return bootstrap.prepare_bundle(self.archive_path, self.manifest_path)

    def test_prepared_bytes_are_frozen_and_independent_from_source_changes(self):
        prepared = self.prepare()
        self.archive_path.write_bytes(b"changed after prepare")
        self.manifest_path.unlink()
        self.assertEqual(prepared.archive_bytes, self.archive)
        self.assertEqual(prepared.manifest_bytes, self.manifest)
        with self.assertRaises(FrozenInstanceError):
            prepared.archive_bytes = b"foreign"

    def test_public_identity_and_typed_proof_guard_reject_tamper(self):
        bundle = self.prepare()
        identity = bootstrap.cache_identity()
        self.assertEqual(len(identity), 4)
        proof = bootstrap._installation(bundle, self.target, self.ready(bundle))
        self.assertEqual(bootstrap.validate_installation(proof, self.target),
                         proof.ansible_interpreter)
        for damage in (
            {"prefix": "/foreign"}, {"boot_id": str(UUID(int=0))}, {"guest_uid": True},
            {"wrapper_mode": 0o755}, {"artifact_sha256": "0" * 64},
            {"ansible_interpreter": proof.interpreter},
            {"manifest_sha256": "0" * 64}, {"wrapper_sha256": "0" * 64},
            {"interpreter": "/usr/bin/python3"},
            {"target": replace(self.target, ip="192.168.100.4")},
        ):
            with self.subTest(damage=damage), self.assertRaises(ValueError):
                bootstrap.validate_installation(replace(proof, **damage), self.target)
        with self.assertRaisesRegex(ValueError, "typed installation"):
            bootstrap.validate_installation({"target": self.target}, self.target)

    def test_hash_and_symlink_fail_before_transport(self):
        with patch.object(bootstrap, "_capture") as capture:
            for path in (self.archive_path, self.manifest_path):
                with self.subTest(path=path):
                    saved = path.rename(path.with_suffix(".original"))
                    path.write_bytes(b"wrong")
                    with self.assertRaisesRegex(ValueError, "digest"):
                        self.prepare()
                    path.unlink()
                    path.symlink_to(saved)
                    with self.assertRaises(OSError):
                        self.prepare()
                    saved.replace(path)
        capture.assert_not_called()

    def test_target_requires_exact_derived_login_and_canonical_address(self):
        for args in (("cloud1_operator", "192.168.100.03", "cloud1_operator"),
                     ("cloud1_operator", "192.168.100.3", "root"),
                     ("shell;name", "192.168.100.3", "shell;name")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                bootstrap.PythonTarget(*args)

    def test_jammy_proof_and_marker_cannot_adopt_an_unbound_focal_installation(self):
        bundle = self.prepare()
        target = replace(self.target, guest_release="22.04")
        focal = self.ready(bundle)
        with self.assertRaises(ValueError):
            bootstrap._installation(bundle, target, focal)
        jammy = self.ready(bundle)
        jammy["ready"].update(guest_release="22.04", system_python=[3, 10])
        proof = bootstrap._installation(bundle, target, jammy)
        self.assertEqual(bootstrap.validate_installation(proof, target), proof.ansible_interpreter)
        with self.assertRaises(ValueError):
            bootstrap.validate_installation(proof, self.target)
        jammy["ready"]["system_python"] = [3, 8]
        with self.assertRaises(ValueError):
            bootstrap._installation(bundle, target, jammy)
        self.assertEqual(bootstrap.cache_identity("22.04")[
            "continuum_guest_python_system_version"], "3.10")

    def test_initial_guest_identity_checks_the_selected_os_and_system_python_pair(self):
        namespace = {"__name__": "identity_fixture"}
        exec(bootstrap._GUEST_PROGRAM, namespace)  # pylint: disable=exec-used
        for selected, actual, version, accepted in (
            ("20.04", "20.04", (3, 8), True), ("22.04", "22.04", (3, 10), True),
            ("20.04", "22.04", (3, 10), False), ("22.04", "20.04", (3, 8), False),
            ("22.04", "22.04", (3, 8), False),
        ):
            target = {"name": self.target.name, "login": self.target.login, "ip": self.target.ip}
            if selected != "20.04":
                target["guest_release"] = selected
            namespace["sys"] = SimpleNamespace(version_info=version)
            with (
                self.subTest(selected=selected, actual=actual, version=version),
                patch.object(namespace["pwd"], "getpwuid", return_value=SimpleNamespace(
                    pw_name=self.target.login, pw_dir="/home/" + self.target.login)),
                patch.object(namespace["socket"], "gethostname", return_value="cloud1operator"),
                patch.object(namespace["platform"], "machine", return_value="x86_64"),
                patch.object(Path, "read_text", side_effect=[
                    f"ID=ubuntu\nVERSION_ID={actual}\n", str(UUID(int=1))]),
            ):
                request = {"target": target}
                if accepted:
                    self.assertEqual(namespace["identity"](
                        request, "192.168.100.1 3210 192.168.100.3 22")[0], str(UUID(int=1)))
                else:
                    with self.assertRaises(ValueError):
                        namespace["identity"](request, "192.168.100.1 3210 192.168.100.3 22")

    def ready(self, bundle, boot=None):
        prefix, _incoming = bootstrap._locator(bundle, self.target)
        members = json.loads(bundle.manifest_bytes)
        mapped = {prefix + "/" + row["path"]: row["sha256"] for row in members
                  if row["kind"] == "file"}
        mapped["/usr/lib/x86_64-linux-gnu/libstdc++.so.6.0.28"] = "f" * 64
        return {"ready": {
            "boot_id": boot or str(UUID(int=1)), "guest_uid": 1001, "prefix": prefix,
            "interpreter": prefix + "/python/bin/python3.12",
            "ansible_interpreter": prefix + "/ansible-python",
            "wrapper_sha256": hashlib.sha256(bootstrap._ANSIBLE_WRAPPER).hexdigest(),
            "wrapper_mode": 0o700,
            "artifact_sha256": bundle.artifact_sha256, "manifest_sha256": bundle.manifest_sha256,
            "runtime": {
                "mapped_files": mapped,
                "extensions": [prefix + "/python/lib/python3.12/site-packages/" + name
                               + ".cpython-312-x86_64-linux-gnu.so" for name in ("apt_pkg", "apt_inst")],
                "libpython": [], "libpython_kind": "embedded",
                "executable": prefix + "/python/bin/python3.12",
                "private_apt": prefix + "/python/lib/libapt-pkg.so.6.0.0",
                "dlopen_flags": os.RTLD_NOW | os.RTLD_LOCAL,
            },
        }}

    def capture(self, bundle, *, existing=False, fail_upload=False):
        self.calls = []

        def observe(argv, environment, timeout, limit):
            self.calls.append((argv, environment, timeout, limit))
            self.assertEqual(environment, {"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
            if argv[0] == "/usr/bin/scp":
                self.assertNotIn("-T", argv)
                self.assertEqual(Path(argv[-3]).read_bytes(), bundle.archive_bytes)
                self.assertEqual(Path(argv[-2]).read_bytes(), bundle.manifest_bytes)
                self.assertEqual(Path(argv[-3]).stat().st_mode & 0o777, 0o600)
                if fail_upload:
                    raise RuntimeError("scp timed out")
                return b""
            request = json.loads(shlex.split(argv[-1])[-2])
            self.assertLess(len(argv[-1]), 50000)
            self.assertNotIn(bundle.manifest_bytes.decode(), argv[-1])
            if request["mode"] == "begin" and not existing:
                return json.dumps({"incoming": bootstrap._locator(bundle, self.target)[1],
                                   "nonce": str(UUID(int=2)), "boot_id": str(UUID(int=1))}).encode()
            return json.dumps(self.ready(bundle)).encode()
        return observe

    def invoke(self, bundle, **kwargs):
        with patch.object(bootstrap, "_ssh", return_value=["/usr/bin/ssh", "-T", "-F", "/dev/null"]):
            return bootstrap.bootstrap_guest(
                bundle, self.target, ssh_key=self.root / "key", known_hosts=self.root / "trust",
                invocation_dir=self.root, **kwargs,
            )

    def test_upload_uses_frozen_files_separately_and_bounded_transport(self):
        bundle = self.prepare()
        self.archive_path.write_bytes(b"changed")
        with patch.object(bootstrap, "_capture", side_effect=self.capture(bundle)):
            proof = self.invoke(bundle)
        self.assertEqual(proof.target, self.target)
        self.assertEqual([row[0][0] for row in self.calls],
                         ["/usr/bin/ssh", "/usr/bin/scp", "/usr/bin/ssh"])
        self.assertEqual([row[2] for row in self.calls], [60, 120, 180])
        self.assertEqual([row[3] for row in self.calls], [32768, 4096, 32768])
        self.assertEqual(proof.libpython_kind, "embedded")

    def test_existing_prefix_and_verify_only_never_upload(self):
        bundle = self.prepare()
        with patch.object(bootstrap, "_capture", side_effect=self.capture(bundle, existing=True)):
            self.invoke(bundle)
        self.assertEqual(len(self.calls), 1)
        with patch.object(bootstrap, "_capture", side_effect=self.capture(bundle, existing=True)), \
             patch.object(bootstrap, "_ssh", return_value=["/usr/bin/ssh"]):
            bootstrap.verify_guest(bundle, self.target, ssh_key=self.root / "key",
                                   known_hosts=self.root / "trust")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(shlex.split(self.calls[0][0][-1])[-2])["mode"], "verify")

    def test_timeout_retains_locator_and_does_not_retry_or_extract(self):
        bundle = self.prepare()
        with patch.object(bootstrap, "_capture", side_effect=self.capture(bundle, fail_upload=True)):
            with self.assertRaisesRegex(bootstrap.PythonBootstrapError, "timed out") as failure:
                self.invoke(bundle)
        self.assertTrue(failure.exception.effects_uncertain)
        self.assertEqual(failure.exception.incoming, bootstrap._locator(bundle, self.target)[1])
        self.assertEqual(len(self.calls), 2)

    def assert_effect_exception_noted(self, stage, error):
        bundle = self.prepare()
        observe = self.capture(bundle)
        calls = []

        def interrupt(argv, environment, timeout, limit):
            if argv[0] == "/usr/bin/scp":
                current = "upload"
            else:
                current = json.loads(shlex.split(argv[-1])[-2])["mode"]
            calls.append(current)
            if current == stage:
                raise error
            return observe(argv, environment, timeout, limit)

        with patch.object(bootstrap, "_capture", side_effect=interrupt):
            with self.assertRaises(type(error)) as raised:
                self.invoke(bundle)
        self.assertIs(raised.exception, error)
        expected = ["begin", "upload", "install"]
        self.assertEqual(calls, expected[:expected.index(stage) + 1])
        self.assertEqual(len(error.__notes__), 1)
        note, = error.__notes__
        for value in (self.target.name, self.target.ip, bootstrap._locator(bundle, self.target)[1],
                      "effects_uncertain=True"):
            self.assertIn(value, note)
        self.assertFalse(list(self.root.glob("python-upload-*")))

    def test_keyboard_interrupt_preserves_identity_and_locator_at_every_effect_stage(self):
        for stage in ("begin", "upload", "install"):
            with self.subTest(stage=stage):
                self.assert_effect_exception_noted(stage, KeyboardInterrupt("cancelled"))

    def test_system_exit_and_unexpected_bug_preserve_identity_with_uncertainty_note(self):
        self.assert_effect_exception_noted("upload", SystemExit(17))
        self.assert_effect_exception_noted("install", LookupError("unexpected fixture bug"))

    def test_proof_rejects_foreign_origins_hashes_and_boot(self):
        bundle = self.prepare()
        for damage in ("hash", "private apt", "boot", "lazy"):
            result = self.ready(bundle)
            runtime = result["ready"]["runtime"]
            if damage == "hash":
                runtime["mapped_files"][runtime["executable"]] = "0" * 64
            elif damage == "private apt":
                runtime["private_apt"] = "/usr/lib/libapt-pkg.so.6.0.0"
            elif damage == "lazy":
                runtime["dlopen_flags"] = os.RTLD_LAZY
            else:
                result["ready"]["boot_id"] = "not-a-boot"
            with self.subTest(damage=damage), self.assertRaises(ValueError):
                bootstrap._installation(bundle, self.target, result)

    def test_manifest_rejects_escape_duplicate_and_special_members(self):
        """Check manifest paths and member types independently of digest admission."""
        rows = json.loads(self.manifest)
        variants = [rows + [rows[-1]], [{**rows[0], "path": "../outside"}],
                    [{"path": "python", "kind": "device", "mode": "0755"}],
                    rows + [{"path": "python/escape", "kind": "symlink", "mode": "0777",
                             "target": "../../outside"}]]
        for variant in variants:
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                bootstrap._manifest(json.dumps(variant).encode())

    def test_manifest_rejects_symlink_cycles_before_transport(self):
        rows = json.loads(self.manifest) + [
            {"path": "python/first", "kind": "symlink", "mode": "0777", "target": "second"},
            {"path": "python/second", "kind": "symlink", "mode": "0777", "target": "first"},
        ]
        with self.assertRaisesRegex(ValueError, "cycle"):
            bootstrap._manifest(json.dumps(rows).encode())

    def test_prepared_bundle_rejects_replaced_or_mutable_inputs(self):
        """Replacing a field must repeat admission before reusing the file digests."""
        bundle = self.prepare()
        for damage in (
            {"archive_bytes": b"foreign"}, {"manifest_bytes": b"foreign"},
            {"archive_bytes": bytearray(self.archive)},
            {"manifest_bytes": bytearray(self.manifest)},
            {"artifact_sha256": "0" * 64}, {"manifest_sha256": "0" * 64},
        ):
            with self.subTest(field=next(iter(damage))), self.assertRaises(ValueError):
                replace(bundle, **damage)
        with self.assertRaises(TypeError):
            bundle.file_digests["python/bin/python3.12"] = "0" * 64

    def test_foreign_bundle_or_changed_pin_fails_before_either_ssh_route(self):
        """A changed local pin invalidates even a previously admitted bundle."""
        bundle = self.prepare()
        options = {"ssh_key": self.root / "key", "known_hosts": self.root / "trust"}
        with (
            patch.object(bootstrap, "_ssh") as ssh,
            patch.object(bootstrap, "_ARTIFACT_SHA256", "0" * 64),
        ):
            for invalid in (object(), bundle):
                with self.assertRaisesRegex(ValueError, "admitted"):
                    bootstrap.bootstrap_guest(
                        invalid, self.target, invocation_dir=self.root, **options
                    )
                with self.assertRaisesRegex(ValueError, "admitted"):
                    bootstrap.verify_guest(invalid, self.target, **options)
        ssh.assert_not_called()

    def test_system_dependency_bytes_can_differ_while_private_runtime_cannot(self):
        bundle = self.prepare()
        result = self.ready(bundle)
        system = "/usr/lib/x86_64-linux-gnu/libstdc++.so.6.0.28"
        result["ready"]["runtime"]["mapped_files"][system] = "a" * 64
        proof = bootstrap._installation(bundle, self.target, result)
        self.assertIn((system, "a" * 64), proof.mapped_files)


class GuestProgramTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "guest"
        self.home.mkdir(mode=0o700)
        self.archive, self.manifest = _fixture()
        self.boot = str(UUID(int=1))
        self.namespace = {"__name__": "offline_guest_fixture"}
        exec(bootstrap._GUEST_PROGRAM, self.namespace)  # pylint: disable=exec-used
        self.namespace["identity"] = Mock(return_value=(self.boot, os.geteuid(), self.home))
        self.namespace["runtime"] = Mock(return_value={"fixture": "successful import"})
        self.request = {
            "target": {"name": "cloud1_operator", "ip": "192.168.100.3",
                       "login": "cloud1_operator"},
            "artifact_sha256": hashlib.sha256(self.archive).hexdigest(),
            "manifest_sha256": hashlib.sha256(self.manifest).hexdigest(),
            "runtime_program": "fixture", "mode": "begin",
            "wrapper": bootstrap._ANSIBLE_WRAPPER.decode("ascii"),
            "wrapper_sha256": hashlib.sha256(bootstrap._ANSIBLE_WRAPPER).hexdigest(),
        }
        self.begin = self.namespace["main"](self.request, "fixture")
        self.incoming = Path(self.begin["incoming"])
        self.prefix = self.incoming.parent / self.request["artifact_sha256"]

    def upload(self):
        for name, raw in (("archive.tar.gz", self.archive), ("members.json", self.manifest)):
            path = self.incoming / name
            path.write_bytes(raw)
            path.chmod(0o600)
        return {**self.request, "mode": "install", "nonce": self.begin["nonce"],
                "boot_id": self.begin["boot_id"]}

    def test_success_ready_last_and_existing_verification_is_read_only(self):
        result = self.namespace["main"](self.upload(), "fixture")
        self.assertEqual(result["ready"]["boot_id"], self.boot)
        self.assertTrue((self.prefix / ".ready.json").is_file())
        self.assertFalse(self.incoming.exists())
        before = {str(path): path.read_bytes() for path in self.prefix.rglob("*") if path.is_file()}
        with patch.object(os, "mkdir", side_effect=AssertionError("unexpected mkdir")), \
             patch.object(os, "unlink", side_effect=AssertionError("unexpected unlink")):
            self.namespace["main"]({**self.request, "mode": "verify"}, "fixture")
        after = {str(path): path.read_bytes() for path in self.prefix.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(list(self.prefix.rglob("__pycache__")))

    def test_ready_binds_framework_wrapper_bytes_mode_and_distinct_interpreter(self):
        result = self.namespace["main"](self.upload(), "fixture")["ready"]
        wrapper = self.prefix / "ansible-python"
        self.assertTrue(wrapper.is_file())
        self.assertEqual(wrapper.read_bytes(), bootstrap._ANSIBLE_WRAPPER)
        self.assertEqual(wrapper.stat().st_mode & 0o777, 0o700)
        self.assertEqual(result["ansible_interpreter"], str(wrapper))
        self.assertNotEqual(result["interpreter"], result["ansible_interpreter"])
        marker = json.loads((self.prefix / ".ready.json").read_bytes())
        self.assertEqual(marker["wrapper_sha256"], result["wrapper_sha256"])
        self.assertEqual(marker["wrapper_mode"], 0o700)

    def test_missing_or_tampered_wrapper_fails_read_only_verification(self):
        self.namespace["main"](self.upload(), "fixture")
        wrapper = self.prefix / "ansible-python"
        calls = self.namespace["runtime"].call_count
        original = wrapper.read_bytes()
        for damage in ("bytes", "mode", "missing"):
            wrapper.write_bytes(original)
            wrapper.chmod(0o700)
            if damage == "bytes":
                wrapper.write_bytes(b"#!/bin/sh\nexit 0\n")
            elif damage == "mode":
                wrapper.chmod(0o600)
            else:
                wrapper.unlink()
            with self.subTest(damage=damage), self.assertRaises(ValueError):
                self.namespace["main"]({**self.request, "mode": "verify"}, "fixture")
        self.assertEqual(self.namespace["runtime"].call_count, calls)

    def test_old_ready_without_wrapper_is_never_repaired(self):
        self.namespace["main"](self.upload(), "fixture")
        wrapper = self.prefix / "ansible-python"
        wrapper.unlink()
        marker = self.prefix / ".ready.json"
        old = json.loads(marker.read_bytes())
        for key in ("wrapper_sha256", "wrapper_mode", "ansible_interpreter"):
            old.pop(key)
        marker.write_text(json.dumps(old), encoding="utf-8")
        before = marker.read_bytes()
        with self.assertRaisesRegex(ValueError, "ready marker"):
            self.namespace["main"]({**self.request, "mode": "begin"}, "fixture")
        self.assertFalse(wrapper.exists())
        self.assertEqual(marker.read_bytes(), before)
        self.assertFalse(self.incoming.exists())

    def test_wrapper_is_rehashed_after_runtime_before_ready(self):
        def tamper(*_args):
            (self.prefix / "ansible-python").write_bytes(b"modified")
            return {}
        self.namespace["runtime"].side_effect = tamper
        with self.assertRaisesRegex(ValueError, "wrapper changed"):
            self.namespace["main"](self.upload(), "fixture")
        self.assertFalse((self.prefix / ".ready.json").exists())

    def test_prefix_member_check_allows_no_additional_scripts(self):
        self.namespace["main"](self.upload(), "fixture")
        (self.prefix / "extra-wrapper").write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "unexpected"):
            self.namespace["main"]({**self.request, "mode": "verify"}, "fixture")

    def test_uploaded_archive_and_manifest_are_reverified_before_extract(self):
        request = self.upload()
        (self.incoming / "members.json").write_bytes(b"wrong")
        self.namespace["extract"] = Mock(side_effect=AssertionError("must not extract"))
        with self.assertRaisesRegex(ValueError, "source digest"):
            self.namespace["main"](request, "fixture")
        self.assertFalse(self.prefix.exists())
        self.assertTrue(self.incoming.is_dir())

    def test_guest_extraction_rejects_archive_and_manifest_disagreements(self):
        """Exercise member validation independently of the two outer hashes."""
        rows = json.loads(self.manifest)
        unexpected = rows[:-1]
        missing = rows + [{**rows[-1], "path": "python/missing"}]
        changed = [*rows[:-1], {**rows[-1], "sha256": "0" * 64}]
        for expected, members in (
            ("member differs", unexpected),
            ("omits members", missing),
            ("member digest differs", changed),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                self.namespace["extract"](self.archive, members, self.incoming / expected)

    def test_import_failure_leaves_incomplete_prefix_and_blocks_read_only_resume(self):
        self.namespace["runtime"].side_effect = RuntimeError("loader ABI failure")
        with self.assertRaisesRegex(RuntimeError, "loader ABI"):
            self.namespace["main"](self.upload(), "fixture")
        self.assertFalse((self.prefix / ".ready.json").exists())
        self.assertTrue(self.incoming.is_dir())
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.namespace["main"]({**self.request, "mode": "verify"}, "fixture")

    def test_runtime_tamper_is_rehashed_before_ready(self):
        def tamper(*_args):
            (self.prefix / "python/bin/python3.12").write_bytes(b"changed by runtime")
            return {}
        self.namespace["runtime"].side_effect = tamper
        with self.assertRaisesRegex(ValueError, "file changed"):
            self.namespace["main"](self.upload(), "fixture")
        self.assertFalse((self.prefix / ".ready.json").exists())

    def test_ready_sync_uncertainty_does_not_publish_success(self):
        actual_sync = self.namespace["sync"]

        def uncertain(path):
            if path == self.prefix and (path / ".ready.json").exists():
                raise OSError("ready directory sync uncertain")
            actual_sync(path)
        self.namespace["sync"] = uncertain
        with self.assertRaisesRegex(OSError, "sync uncertain"):
            self.namespace["main"](self.upload(), "fixture")
        self.assertTrue(self.incoming.exists())
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.namespace["main"]({**self.request, "mode": "verify"}, "fixture")

    def test_boot_changes_after_runtime_prevent_ready(self):
        self.namespace["identity"].side_effect = [
            (self.boot, os.geteuid(), self.home),
            (str(UUID(int=99)), os.geteuid(), self.home),
        ]
        with self.assertRaisesRegex(ValueError, "boot changed"):
            self.namespace["main"](self.upload(), "fixture")
        self.assertFalse((self.prefix / ".ready.json").exists())

    def test_private_umask_does_not_break_admitted_payload_modes(self):
        old = os.umask(0o077)
        try:
            self.namespace["main"](self.upload(), "fixture")
        finally:
            os.umask(old)
        self.assertEqual((self.prefix / "python/bin/python3.12").stat().st_mode & 0o777, 0o755)

    def test_initial_identity_rejects_other_guest_os_or_interpreter_before_effects(self):
        namespace = {"__name__": "identity_fixture"}
        exec(bootstrap._GUEST_PROGRAM, namespace)  # pylint: disable=exec-used
        namespace["sys"] = SimpleNamespace(version_info=(3, 8))
        with patch.object(namespace["pwd"], "getpwuid", return_value=SimpleNamespace(
            pw_name="cloud1_operator", pw_dir="/home/cloud1_operator",
        )), patch.object(namespace["socket"], "gethostname", return_value="cloud1operator"), \
             patch.object(Path, "read_text", return_value='ID=ubuntu\nVERSION_ID="22.04"\n'), \
             patch.object(os, "mkdir") as mkdir:
            with self.assertRaisesRegex(ValueError, "Focal"):
                namespace["main"](self.request, "192.168.100.1 3210 192.168.100.3 22")
        mkdir.assert_not_called()

    def test_missing_verify_prefix_never_creates_directories(self):
        with patch.object(os, "mkdir", side_effect=AssertionError("unexpected mkdir")):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.namespace["main"]({**self.request, "mode": "verify"}, "fixture")

    def test_fresh_runtime_command_is_isolated_bounded_and_scrubs_environment(self):
        namespace = {"__name__": "offline_runtime_fixture"}
        exec(bootstrap._GUEST_PROGRAM, namespace)  # pylint: disable=exec-used
        result = SimpleNamespace(returncode=0, stdout=b'{"mapped_files":{}}', stderr=b"")
        with patch.object(namespace["subprocess"], "run", return_value=result) as run:
            namespace["runtime"](self.prefix, bootstrap._RUNTIME_PROBE)
        args, kwargs = run.call_args
        self.assertEqual(args[0][:3], [str(self.prefix / "python/bin/python3.12"), "-I", "-B"])
        self.assertEqual(kwargs["timeout"], 25)
        self.assertEqual(kwargs["env"], {"LC_ALL": "C", "PATH": "/usr/bin:/bin"})


class AnsibleWrapperTests(unittest.TestCase):
    """Run the fixed shell wrapper through inert local processes."""

    def test_wrapper_forwards_argv_environment_and_disables_import_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            binary = prefix / "python/bin/python3.12"
            binary.parent.mkdir(parents=True)
            # This fixture checks wrapper execution. The actual bundle proof
            # separately checks runtime origins and admission.
            binary.symlink_to(Path(sys.executable).resolve())
            wrapper = prefix / "ansible-python"
            wrapper.write_bytes(bootstrap._ANSIBLE_WRAPPER)
            wrapper.chmod(0o700)
            payload = prefix / "ansiballz_shaped.py"
            payload.write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).parent))\n"
                "import imported_fixture\n"
                "print(json.dumps({'argv':sys.argv[1:], 'orig_argv':sys.orig_argv,\n"
                "'isolated':sys.flags.isolated,'no_user_site':sys.flags.no_user_site,\n"
                "'dont_write_bytecode':sys.flags.dont_write_bytecode,\n"
                "'KUBECONFIG':os.environ['KUBECONFIG'],'OTHER':os.environ['OTHER'],\n"
                "'overrides':[k for k in os.environ if k.startswith(('PYTHON','_PYTHON','LD_'))]}))\n",
                encoding="utf-8",
            )
            (prefix / "imported_fixture.py").write_text("value = 42\n", encoding="utf-8")
            arguments = ["value with spaces", "$literal;$(never-run)", "--json={x}"]
            kubeconfig = "legitimate value with spaces\nLD_FAKE=inside value"
            environment = {
                **os.environ, "KUBECONFIG": kubeconfig, "OTHER": "keep $literal",
                "PATH": "/not-used-by-wrapper", "PYTHONHOME": "/not-python",
                "PYTHONPATH": "/not-imported", "PYTHONPYCACHEPREFIX": str(prefix / "bad-cache"),
                "PYTHON_CUSTOM": "remove", "_PYTHON_HOST_PLATFORM": "remove",
                "LD_LIBRARY_PATH": "/not-a-library-directory", "LD_CUSTOM": "remove",
            }
            result = subprocess.run(
                [str(wrapper), str(payload), *arguments], env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=15,
            )
            observed = json.loads(result.stdout)
            self.assertEqual(observed["argv"], arguments)
            self.assertEqual(observed["orig_argv"][1:3], ["-I", "-B"])
            self.assertEqual(observed["KUBECONFIG"], kubeconfig)
            self.assertEqual(observed["OTHER"], "keep $literal")
            self.assertEqual(observed["overrides"], [])
            for key in ("isolated", "no_user_site", "dont_write_bytecode"):
                self.assertEqual(observed[key], 1)
            self.assertFalse(list(prefix.rglob("__pycache__")))
            self.assertFalse(list(prefix.rglob("*.pyc")))
            self.assertFalse((prefix / "bad-cache").exists())


if __name__ == "__main__":
    unittest.main()
