"""Offline classification build contexts, builder bindings and OCI byte verification."""

# Directly test the small standalone helper's admission and immutable constants.
# pylint: disable=protected-access

import ast
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import tarfile
import traceback
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "application/image_classification/src/build_image.py"


def digest(data):
    """Return the SHA-256 spelling used by image descriptors."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def oci_archive(path, *, wrong_diff=False, corrupt_layer=False, attestation=False):
    """Write an actual small OCI tar layout without executing any image content."""
    raw = b"fixture root filesystem bytes\n" * 20
    layer = gzip.compress(raw, mtime=0)
    config = json.dumps({
        "os": "linux", "architecture": "amd64",
        "rootfs": {"type": "layers", "diff_ids": [digest(b"wrong" if wrong_diff else raw)]},
    }).encode()
    leaf = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"digest": digest(config), "size": len(config),
                   "mediaType": "application/vnd.oci.image.config.v1+json"},
        "layers": [{"digest": digest(layer), "size": len(layer),
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"}],
    }).encode()
    descriptor = {"digest": digest(leaf), "size": len(leaf),
                  "mediaType": "application/vnd.oci.image.manifest.v1+json",
                  "platform": {"os": "linux", "architecture": "amd64"}}
    manifests = [descriptor]
    blobs = {digest(config): config, digest(leaf): leaf, digest(layer): layer}
    if attestation:
        provenance = b'{"predicateType":"fixture"}'
        metadata = b'{"architecture":"unknown","os":"unknown"}'
        attested = json.dumps({
            "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": digest(metadata), "size": len(metadata),
                       "mediaType": "application/vnd.oci.image.config.v1+json"},
            "layers": [{"digest": digest(provenance), "size": len(provenance),
                        "mediaType": "application/vnd.in-toto+json"}],
        }).encode()
        blobs.update({digest(provenance): provenance, digest(metadata): metadata,
                      digest(attested): attested})
        manifests.append({
            "digest": digest(attested), "size": len(attested),
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "platform": {"os": "unknown", "architecture": "unknown"},
            "annotations": {"vnd.docker.reference.type": "attestation-manifest",
                            "vnd.docker.reference.digest": digest(leaf)},
        })
    index = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": manifests,
    }).encode()
    with tarfile.open(path, "w") as archive:
        contents = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}', "index.json": index}
        contents.update({f"blobs/sha256/{key[7:]}": value for key, value in blobs.items()})
        if corrupt_layer:
            contents[f"blobs/sha256/{digest(layer)[7:]}"] = b"corrupt"
        for name, data in contents.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return digest(leaf), digest(config), digest(raw)


class ClassificationImageInputsTests(unittest.TestCase):
    """Exercise only private filesystem fixtures and mocked buildctl invocations."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("classification_build_recipe", HELPER)
        cls.recipe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.recipe)

    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workspace)
        self.source = self.workspace / "source"
        self.source.mkdir()
        self.wheels = self.workspace / "wheels"
        self.wheels.mkdir()
        wheel = b"hashed fixture wheel bytes"
        (self.wheels / "fixture-1-py3-none-any.whl").write_bytes(wheel)
        lock = "fixture==1 --hash=sha256:" + hashlib.sha256(wheel).hexdigest() + "\n"
        for role in ("publisher", "subscriber"):
            directory = self.source / role
            (directory / "src").mkdir(parents=True)
            (directory / "Dockerfile").write_text("FROM " + self.recipe._BASE_REF + "\n")
            (directory / "docker.sh").write_text("wrapper")
            (directory / "src" / (role + ".py")).write_text("print('source')\n")
            (directory / "src/requirements.txt").write_text(lock)
            (directory / "src/requirements.in").write_text("fixture==1\n")
        (self.source / "model").mkdir()
        self.model = {"model.tflite": b"model fixture", "labels.txt": b"label fixture"}
        for name, data in self.model.items():
            (self.source / "model" / name).write_bytes(data)
        (self.source / "images").mkdir()
        for index in range(1, 61):
            (self.source / "images" / f"ILSVRC2012_val_{index:08d}.JPEG").write_bytes(
                f"unit fixture {index}".encode()
            )
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(self.recipe, "_SRC", self.source).start()
        mock.patch.object(self.recipe, "_MODEL_HASHES", {
            name: hashlib.sha256(data).hexdigest() for name, data in self.model.items()
        }).start()
        mock.patch.object(self.recipe, "_source_git", return_value={
            "revision": "a" * 40, "epoch": 1234567890,
            "full_status": " M unrelated", "relevant_status": "",
            "relevant_diff_sha256": hashlib.sha256(b"").hexdigest(),
        }).start()

    def prepare(self, role="publisher", name="prepared"):
        """Enter the shared prepare API with a fresh output allocation."""
        return self.recipe.prepare(role, self.wheels, self.workspace / name)

    def test_prepare_has_only_role_inputs_and_preserves_source(self):
        """The source tree stays intact while exact files enter a private context."""
        before = {str(p.relative_to(self.source)): p.read_bytes()
                  for p in self.source.rglob("*") if p.is_file()}
        receipt = self.prepare()
        expected = json.loads(receipt.read_bytes())
        paths = set(expected["files"])
        self.assertIn("src/publisher.py", paths)
        self.assertEqual(sum(path.endswith(".JPEG") for path in paths), 60)
        self.assertNotIn("src/model.tflite", paths)
        self.assertNotIn("src/subscriber.py", paths)
        self.assertEqual(expected["producer_git"]["full_status"], " M unrelated")
        self.assertEqual(expected["producer_git"]["relevant_status"], "")
        self.assertIsNone(expected["consumer_git"])
        self.assertEqual(receipt.parent.stat().st_mode & 0o777, 0o700)
        after = {str(p.relative_to(self.source)): p.read_bytes()
                 for p in self.source.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        subscriber = json.loads(self.prepare("subscriber", "subscriber").read_bytes())
        self.assertIn("src/model.tflite", subscriber["files"])
        self.assertFalse(any(path.endswith(".JPEG") for path in subscriber["files"]))

    def test_missing_changed_and_symlink_inputs_fail_without_valid_expected_receipt(self):
        """Input failure retains diagnostics and cannot publish valid build intent."""
        for mode in ("missing_photo", "wheel", "model", "symlink"):
            with self.subTest(mode=mode):
                target = self.workspace / mode
                if mode == "missing_photo":
                    file = self.source / "images/ILSVRC2012_val_00000001.JPEG"
                elif mode == "wheel":
                    file = next(self.wheels.iterdir())
                else:
                    file = self.source / "model/model.tflite"
                saved = file.read_bytes()
                file.unlink()
                if mode == "symlink":
                    other = self.workspace / "external"
                    other.write_bytes(saved)
                    file.symlink_to(other)
                elif mode != "missing_photo":
                    file.write_bytes(b"changed")
                try:
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        self.recipe.prepare(
                            "subscriber" if mode in ("model", "symlink") else "publisher",
                            self.wheels, target,
                        )
                    self.assertFalse((target / "expected.json").exists())
                    self.assertTrue((target / "failure.json").is_file())
                finally:
                    file.unlink(missing_ok=True)
                    file.write_bytes(saved)

    def test_existing_output_is_never_overwritten(self):
        """A repeated invocation must choose a fresh allocation."""
        receipt = self.prepare()
        original = receipt.read_bytes()
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual(receipt.read_bytes(), original)

    def test_prepare_rejects_changed_or_additional_from_before_publishing(self):
        """A base declaration cannot claim the constant pin for another Dockerfile."""
        invalid = (
            "FROM other@sha256:" + "a" * 64 + "\n",
            "FROM " + self.recipe._BASE_REF + "\nFROM scratch\n",
            "ARG BASE=" + self.recipe._BASE_REF + "\nFROM ${BASE}\n",
        )
        for index, dockerfile in enumerate(invalid):
            with self.subTest(dockerfile=dockerfile):
                (self.source / "publisher/Dockerfile").write_text(dockerfile)
                output = self.workspace / f"invalid-base-{index}"
                with self.assertRaisesRegex(ValueError, "FROM"):
                    self.recipe.prepare("publisher", self.wheels, output)
                self.assertFalse((output / "expected.json").exists())

    def test_build_rechecks_from_before_contacting_builder(self):
        """Even an independently hashed modified context must obey the fixed recipe base."""
        prepared = self.prepare()
        for index, dockerfile in enumerate((
            b"FROM scratch\n",
            ("FROM " + self.recipe._BASE_REF + "\nFROM scratch\n").encode(),
        )):
            with self.subTest(dockerfile=dockerfile):
                source = prepared.parent / "context/Dockerfile"
                source.write_bytes(dockerfile)
                expected = json.loads(prepared.read_bytes())
                expected["files"]["Dockerfile"]["size"] = len(dockerfile)
                expected["files"]["Dockerfile"]["sha256"] = hashlib.sha256(dockerfile).hexdigest()
                prepared.write_text(json.dumps(expected))
                with (
                    mock.patch.object(self.recipe, "_admit_builder", return_value={
                        "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
                    }) as admission,
                    mock.patch.object(self.recipe, "_invoke") as invoke,
                    self.assertRaises(self.recipe.BuildFailure) as raised,
                ):
                    self.recipe.build(
                        "publisher", prepared.parent,
                        hashlib.sha256(prepared.read_bytes()).hexdigest(),
                        self.workspace / "unused", "a" * 64,
                        self.workspace / f"build-base-{index}",
                    )
                self.assertIn("FROM", str(raised.exception))
                admission.assert_not_called()
                invoke.assert_not_called()

    def test_cancellation_retains_original_and_failed_partial_evidence(self):
        """Cancellation remains the primary exception after failed receipt publication."""
        prepared = self.prepare()
        for index, cancellation in enumerate((KeyboardInterrupt("cancel"), SystemExit(23))):
            with self.subTest(cancellation=type(cancellation).__name__):
                output = self.workspace / f"cancel-{index}"

                def invocation(_argv, directory, _timeout, cancellation=cancellation):
                    (directory / "build.stdout").write_bytes(b"partial stdout")
                    (directory / "build.stderr").write_bytes(b"partial stderr")
                    (directory / "image.oci.tar").write_bytes(b"partial OCI")
                    raise cancellation

                with (
                    mock.patch.object(self.recipe, "_admit_builder", return_value={
                        "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
                    }),
                    mock.patch.object(self.recipe, "_invoke", side_effect=invocation) as invoke,
                ):
                    try:
                        self.recipe.build(
                            "publisher", prepared.parent,
                            hashlib.sha256(prepared.read_bytes()).hexdigest(),
                            self.workspace / "unused", "a" * 64, output,
                        )
                    except BaseException as caught:
                        self.assertIs(caught, cancellation)
                        self.assertIn("invocation", [frame.name for frame in
                                      traceback.extract_tb(caught.__traceback__)])
                    else:
                        self.fail("Build cancellation was swallowed")
                self.assertEqual(invoke.call_count, 1)
                self.assertTrue(any(str(output / "observed.json") in note
                                    for note in getattr(cancellation, "__notes__", [])))
                result = json.loads((output / "observed.json").read_bytes())
                self.assertEqual(result["status"], "failed")
                self.assertIn("uncertain", result["detail"])
                self.assertEqual((output / "image.oci.tar").read_bytes(), b"partial OCI")
                self.assertEqual((output / "build.stdout").read_bytes(), b"partial stdout")

    def test_receipt_writer_failure_cannot_replace_cancellation(self):
        """A failed observation write is secondary to an interrupted build."""
        prepared = self.prepare()
        cancellation = KeyboardInterrupt("cancel")
        output = self.workspace / "writer-failure"
        with mock.patch.object(self.recipe, "_admit_builder", return_value={
            "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
        }), mock.patch.object(self.recipe, "_invoke", side_effect=cancellation), (
            mock.patch.object(self.recipe, "_publish", side_effect=OSError("receipt disk failed"))
        ), self.assertRaises(KeyboardInterrupt) as raised:
            self.recipe.build(
                "publisher", prepared.parent, hashlib.sha256(prepared.read_bytes()).hexdigest(),
                self.workspace / "unused", "a" * 64, output,
            )
        self.assertIs(raised.exception, cancellation)
        self.assertTrue(any("receipt disk failed" in note
                            for note in getattr(cancellation, "__notes__", [])))

    def test_client_cleanup_failure_cannot_replace_cancellation(self):
        """The exact child's failed termination stays secondary to interruption."""
        output = self.workspace / "cleanup-failure"
        output.mkdir(mode=0o700)
        cancellation = KeyboardInterrupt("cancel during wait")
        child = mock.MagicMock()
        child.__enter__.return_value = child
        child.poll.side_effect = [None, None]
        child.terminate.side_effect = OSError("termination failed")
        with mock.patch.object(self.recipe.subprocess, "Popen", return_value=child), (
            mock.patch.object(self.recipe.time, "monotonic", side_effect=[0, cancellation])
        ), self.assertRaises(KeyboardInterrupt) as raised:
            self.recipe._invoke(["/private/buildctl"], output, 1)
        self.assertIs(raised.exception, cancellation)
        self.assertTrue(any("termination failed" in note
                            for note in getattr(cancellation, "__notes__", [])))

    def test_oci_hashes_raw_layers_diff_ids_and_separates_attestation(self):
        """Attestation manifests are authenticated metadata, never the runnable image."""
        archive = self.workspace / "image.tar"
        leaf, config, diff_id = oci_archive(archive, attestation=True)
        result = self.recipe.verify_oci_archive(archive)
        self.assertEqual(result["manifest_digest"], leaf)
        self.assertEqual(result["config_digest"], config)
        self.assertEqual(result["layers"][0]["verified_diff_id"], diff_id)
        self.assertEqual(len(result["attestations"]), 1)
        for change in ({"wrong_diff": True}, {"corrupt_layer": True}):
            oci_archive(archive, **change)
            with self.assertRaises(ValueError):
                self.recipe.verify_oci_archive(archive)
        oci_archive(archive)
        with mock.patch.object(self.recipe, "_MAX_UNCOMPRESSED", 32):
            with self.assertRaisesRegex(ValueError, "budget"):
                self.recipe.verify_oci_archive(archive)

    def test_build_invocation_is_fixed_and_failure_keeps_logs_and_partial_output(self):
        """Only a supplied admitted client/socket may receive the fixed OCI build request."""
        prepared = self.prepare()
        admitted = {"client": "/private/buildctl", "address": "unix:///private/buildkit.sock"}
        proof = self.workspace / "builder.json"
        proof.write_text("{}")
        proof_sha = hashlib.sha256(proof.read_bytes()).hexdigest()

        def invocation(argv, directory, _timeout):
            self.assertEqual(argv[:3], [admitted["client"], "--addr", admitted["address"]])
            self.assertIn("dockerfile.v0", argv)
            self.assertFalse(any("push" in str(arg) or "registry" in str(arg) for arg in argv))
            self.assertNotIn("--allow", argv)
            (directory / "build.stdout").write_bytes(b"partial build")
            (directory / "build.stderr").write_bytes(b"failure evidence")
            (directory / "image.oci.tar").write_bytes(b"partial OCI")
            raise subprocess.TimeoutExpired(argv, 1)

        with mock.patch.object(self.recipe, "_admit_builder", return_value=admitted) as admission, (
            mock.patch.object(self.recipe, "_invoke", side_effect=invocation)
        ), self.assertRaises(self.recipe.BuildFailure) as raised:
            self.recipe.build(
                "publisher", prepared.parent, hashlib.sha256(prepared.read_bytes()).hexdigest(),
                proof, proof_sha, self.workspace / "build", 1,
            )
        admission.assert_called_once()
        receipt = json.loads(raised.exception.receipt.read_bytes())
        self.assertEqual(receipt["status"], "failed")
        self.assertTrue((raised.exception.receipt.parent / "image.oci.tar").exists())
        self.assertEqual((raised.exception.receipt.parent / "build.stderr").read_bytes(),
                         b"failure evidence")

    def test_changed_context_and_bad_admission_reject_before_buildctl(self):
        """An admitted manifest cannot be consumed after its context bytes change."""
        prepared = self.prepare()
        proof = self.workspace / "builder.json"
        proof.write_text("{}")
        source = prepared.parent / "context/src/publisher.py"
        source.write_bytes(b"changed")
        with mock.patch.object(self.recipe, "_invoke") as invoke, (
            self.assertRaises(self.recipe.BuildFailure)
        ):
            self.recipe.build(
                "publisher", prepared.parent, hashlib.sha256(prepared.read_bytes()).hexdigest(),
                proof, hashlib.sha256(proof.read_bytes()).hexdigest(), self.workspace / "build", 1,
            )
        invoke.assert_not_called()

    def test_observed_build_keeps_distinct_identity_and_open_qualification_gates(self):
        """A mocked builder can produce verified fixture bytes but no runtime qualification."""
        prepared = self.prepare()
        proof = self.workspace / "builder.json"
        proof.write_text("{}")

        def invocation(_argv, directory, _timeout):
            oci_archive(directory / "image.oci.tar", attestation=True)
            (directory / "buildkit-metadata.json").write_text("{}")
            (directory / "build.stdout").write_bytes(b"mocked builder stdout")
            (directory / "build.stderr").write_bytes(b"")

        with mock.patch.object(self.recipe, "_invoke", side_effect=invocation), (
            mock.patch.object(self.recipe, "_admit_builder", return_value={
                "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
            })
        ):
            path = self.recipe.build(
                "publisher", prepared.parent, hashlib.sha256(prepared.read_bytes()).hexdigest(),
                proof, hashlib.sha256(proof.read_bytes()).hexdigest(), self.workspace / "build",
            )
        result = json.loads(path.read_bytes())
        self.assertEqual(result["status"], "observed")
        self.assertNotEqual(result["image"]["index_digest"], result["image"]["manifest_digest"])
        self.assertEqual(len(result["image"]["attestations"]), 1)
        self.assertTrue(all(value is False for value in result["qualification"].values()))
        self.assertEqual(result["artifacts"]["build.stdout"]["sha256"],
                         hashlib.sha256(b"mocked builder stdout").hexdigest())

    def test_checked_builder_binding_has_no_lifecycle_or_configuration_guessing(self):
        """Only fixed, current owner/socket/process/root identities satisfy admission."""
        private = self.workspace / "builder"
        private.mkdir(mode=0o700)
        store = private / "store"
        store.mkdir(mode=0o700)
        address = private / "buildkit.sock"
        address.write_bytes(b"mock socket inode")
        tool = private / "buildctl"
        tool.write_bytes(b"pinned client fixture")
        root_stat, store_stat, sock_stat = private.stat(), store.stat(), address.stat()
        proof = {
            "kind": "ContinuumQualifiedPrivateBuildkit", "schema_version": 1,
            "uid": os.getuid(), "root": str(private), "root_dev": root_stat.st_dev,
            "root_ino": root_stat.st_ino, "store": str(store), "store_dev": store_stat.st_dev,
            "store_ino": store_stat.st_ino, "socket": str(address), "socket_dev": sock_stat.st_dev,
            "socket_ino": sock_stat.st_ino, "listener_pid": os.getpid(),
            "listener_start_ticks": self.recipe._start_ticks(os.getpid()),
            "buildctl": str(tool), "buildctl_sha256": hashlib.sha256(tool.read_bytes()).hexdigest(),
            "platform": "linux/amd64", "qualified_rootless_isolation": True,
        }
        file = self.workspace / "admission.json"
        file.write_text(json.dumps(proof))
        output = self.workspace / "invocation"
        output.mkdir(mode=0o700)
        original_stat = Path.stat

        def observed_stat(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == address:
                fields = list(info)
                fields[0] = stat.S_IFSOCK | 0o700
                return os.stat_result(fields)
            return info

        with (
            mock.patch.object(Path, "stat", new=observed_stat),
            mock.patch.object(self.recipe.socket, "socket") as socket_factory,
        ):
            socket_factory.return_value.__enter__.return_value.getsockopt.return_value = (
                struct.pack("3i", os.getpid(), os.getuid(), os.getgid())
            )
            binding = self.recipe._admit_builder(
                file, hashlib.sha256(file.read_bytes()).hexdigest(), output,
            )
            socket_factory.assert_called_once_with(socket.AF_UNIX)
        self.assertEqual(binding["address"], "unix://" + str(address))
        self.assertEqual(Path(binding["client"]).read_bytes(), tool.read_bytes())
        proof["listener_start_ticks"] += 1
        file.write_text(json.dumps(proof))
        with mock.patch.object(Path, "stat", new=observed_stat), self.assertRaises(ValueError):
            self.recipe._admit_builder(file, hashlib.sha256(file.read_bytes()).hexdigest(), output)

    def test_shipped_recipe_is_pinned_offline_and_keeps_source_print_protocol(self):
        """Preserve historical prints and verify the one post-service queue observation."""
        for role in ("publisher", "subscriber"):
            directory = HELPER.parent / role
            dockerfile = (directory / "Dockerfile").read_text()
            self.assertIn(self.recipe._BASE_REF, dockerfile)
            self.assertIn("--network=none", dockerfile)
            self.assertIn("--require-hashes", dockerfile)
            self.assertNotIn("apt install", dockerfile)
            wrapper = (directory / "docker.sh").read_text()
            self.assertNotIn("--push", wrapper)
            self.assertNotIn("cp ", wrapper)
            source = directory / "src" / (role + ".py")
            tree = ast.parse(source.read_bytes())
            calls = [node for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id == "print"]
            if role == "subscriber":
                def containing(call, text):
                    return any(isinstance(node, ast.Constant) and isinstance(node.value, str)
                               and text in node.value for node in ast.walk(call))

                added = [call for call in calls if containing(call, "Queue wait")]
                self.assertEqual(len(added), 1)
                queue_print, = added
                expected = ast.parse(
                    'print("[%s] Queue wait (ns): %i\\n" % '
                    '(current.name, queue_start - item[2]), end="")'
                ).body[0].value
                self.assertEqual(ast.dump(queue_print), ast.dump(expected))
                worker = next(node for node in tree.body
                              if isinstance(node, ast.FunctionDef) and node.name == "do_tflite")
                loop, = [node for node in worker.body if isinstance(node, ast.While)]
                service_end, = [node for node in loop.body if isinstance(node, ast.Assign)
                                and any(isinstance(target, ast.Name) and target.id == "sec_frame"
                                        for target in node.targets)]
                self.assertEqual(ast.dump(service_end),
                                 ast.dump(ast.parse("sec_frame = time.time_ns() - start_time").body[0]))
                processing, = [node for node in loop.body if isinstance(node, ast.Expr)
                               and isinstance(node.value, ast.Call)
                               and containing(node.value, "Processing (ns)")]
                queue_statement, = [node for node in loop.body if isinstance(node, ast.Expr)
                                    and node.value is queue_print]
                send, = [node for node in loop.body if isinstance(node, ast.Expr)
                         and isinstance(node.value, ast.Call)
                         and containing(node.value, "Send result to source")]
                self.assertLess(loop.body.index(service_end), loop.body.index(processing))
                self.assertLess(loop.body.index(processing), loop.body.index(queue_statement))
                self.assertLess(loop.body.index(queue_statement), loop.body.index(send))
                calls = [call for call in calls if call is not queue_print]
            prints = [ast.dump(node, include_attributes=False) for node in calls]
            goldens = {
                "publisher": "9d2d03cd38bf137de920c87c0be259fbcb4b0d818904cd22801c3226cdd71f5c",
                "subscriber": "e2420e6c26e9741754b4210515a63b83d4a0c66b38f8256a95de1960d041995e",
            }
            self.assertEqual(hashlib.sha256("\n".join(prints).encode()).hexdigest(), goldens[role])
            if role == "publisher":
                guard = next(node for node in tree.body if isinstance(node, ast.If)
                             and "__name__" in ast.dump(node.test))
                self.assertEqual(
                    hashlib.sha256(ast.dump(guard, include_attributes=False).encode()).hexdigest(),
                    "b7c8e79f1f532abd25181dd327ff426b8c802b51155f5143e5198313d061ffe6",
                )
            callbacks = {node.name: node for node in tree.body
                         if isinstance(node, ast.FunctionDef) and node.name.startswith("on_")}
            for name in ("on_connect", "on_subscribe", "on_publish"):
                self.assertEqual(len(callbacks[name].args.args), 5)
            numeric = ast.parse("rc = rc.value").body[0]
            self.assertIn(ast.dump(numeric),
                          [ast.dump(node) for node in callbacks["on_connect"].body])
            clients = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                       and isinstance(node.func, ast.Attribute) and node.func.attr == "Client"]
            self.assertEqual(len(clients), 2)
            self.assertTrue(all({key.arg for key in node.keywords}
                                == {"callback_api_version", "protocol"} for node in clients))
