"""Offline local OCI archive source admission and snapshot tests."""

# Exercise transport lifetime internals without requiring an installed regctl binary.
# pylint: disable=protected-access,consider-using-with,missing-function-docstring

import tempfile
import io
import os
import tarfile
import unittest
from pathlib import Path
from unittest import mock

from input.configuration.image_requirements import ImageDeclaration, external_tls_authority
from input.configuration.descriptor_discovery import resolve_image_pins
from infrastructure import pinned_image_registry as registry
from infrastructure import local_oci_source, oci_image_archive
from tests.unit.test_classification_image_inputs import oci_archive


class LocalOciSourceTests(unittest.TestCase):
    """Use real small image archives without executing image contents."""

    def test_source_pin_resolves_but_is_never_an_external_authority_or_local_alias(self):
        source = "oci-archive:/private/image.oci.tar@sha256:" + "a" * 64
        config = "sha256:" + "b" * 64
        self.assertEqual(resolve_image_pins({"publisher": {"source_ref": source,
                         "config_digest": config}}, Path("test.yaml"), "image_pins",
                         {"publisher"})["publisher"]["source_ref"], source)
        declaration = ImageDeclaration("benchmark.stage:test", "publisher", source,
                                       "publisher", (1,), "linux/amd64", config)
        self.assertEqual(declaration.source_digest, "sha256:" + "a" * 64)
        with self.assertRaises(ValueError):
            external_tls_authority(source)
        with self.assertRaises(ValueError):
            ImageDeclaration("benchmark.stage:test", "publisher", source, source,
                             (1,), "linux/amd64", config)

    def test_local_archive_preserves_only_the_verified_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "image.oci.tar"
            leaf, config, _ = oci_archive(archive, nested=True, attestation=True)
            scratch = Path(directory) / "snapshot"
            layout, verified = local_oci_source.freeze_archive(archive, scratch)
            self.assertEqual(verified, oci_image_archive.verify_oci_archive(archive))
            self.assertEqual(verified["manifest_digest"], leaf)
            self.assertEqual(verified["config_digest"], config)
            with tarfile.open(archive, "r:") as source:
                files = [item for item in source if item.isfile()]
                self.assertCountEqual(
                    [path for path in scratch.rglob("*") if path.is_file()],
                    [layout / item.name for item in files],
                )
                for item in files:
                    with source.extractfile(item) as stream:
                        self.assertEqual((layout / item.name).read_bytes(), stream.read())

    def test_failed_freeze_removes_partial_layout_before_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "image.oci.tar"
            leaf, _, _ = oci_archive(archive, wrong_diff=True)
            transport = registry.RegctlTransport(Path("/unused"))
            transport._directory = tempfile.TemporaryDirectory()
            try:
                with self.assertRaisesRegex(ValueError, "diff_id"):
                    transport.source_manifest(f"oci-archive:{archive}@{leaf}")
                self.assertFalse(transport._local_archives)
                self.assertFalse(list(Path(transport._directory.name).iterdir()))
                leaf, config, _ = oci_archive(archive)
                manifest = transport.source_manifest(f"oci-archive:{archive}@{leaf}")
                self.assertEqual(registry.oci.verify_leaf_manifest(manifest, leaf).config.digest,
                                 config)
            finally:
                transport.__exit__(None, None, None)

    def test_source_grammar_and_platform_are_narrow(self):
        for path in ("relative.tar", "/tmp/../image.tar", "/tmp//image.tar", "/tmp/./image.tar",
                     "//tmp/image.tar"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                ImageDeclaration("benchmark.stage:test", "publisher",
                                 f"oci-archive:{path}@sha256:" + "a" * 64,
                                 "publisher", (1,), "linux/amd64")
        with self.assertRaisesRegex(ValueError, "linux/amd64"):
            ImageDeclaration("benchmark.stage:test", "publisher",
                             "oci-archive:/tmp/image.tar@sha256:" + "a" * 64,
                             "publisher", (1,), "wasi/wasm")

    def test_snapshot_is_shared_across_metadata_and_copy_after_source_replacement(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as scratch:
            archive = Path(directory) / "image.oci.tar"
            leaf, config, _ = oci_archive(archive)
            source = f"oci-archive:{archive}@{leaf}"
            transport = registry.RegctlTransport(Path("/unused"))
            transport._directory = tempfile.TemporaryDirectory(dir=scratch)
            with mock.patch.object(transport, "_run") as run:
                try:
                    manifest = transport.source_manifest(source)
                    archive.unlink()
                    archive.write_bytes(b"replacement")
                    self.assertEqual(transport.source_manifest(source), manifest)
                    config_raw = transport.source_config(source, config)
                    self.assertEqual(registry.oci.verify_leaf(manifest, config_raw, leaf,
                                                             "linux/amd64").config_digest, config)
                    binding = registry.OwnedRegistry("127.0.0.1:5000", "192.0.2.1:5000",
                                                     "a" * 64, True)
                    transport.copy(source, binding, "publisher")
                    args = run.call_args.args[0]
                    self.assertEqual(args[:2], ["--host", "reg=127.0.0.1:5000,tls=disabled"])
                    layout = transport._local_source(source)
                    self.assertEqual(args[-2], f"ocidir://{layout}@{leaf}")
                    frozen = Path(transport._directory.name)
                    with self.assertRaisesRegex(ValueError, "leaf differs"):
                        transport.source_manifest(source.rsplit("@", 1)[0] + "@sha256:" + "0" * 64)
                finally:
                    transport.__exit__(None, None, None)
                self.assertFalse(frozen.exists())

    def test_corruption_and_config_pin_mismatch_fail_before_staging(self):
        for options in ({"corrupt_layer": True}, {"wrong_diff": True}, {}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "image.tar"
                leaf, _, _ = oci_archive(archive, **options)
                source = f"oci-archive:{archive}@{leaf}"
                transport = registry.RegctlTransport(Path("/unused"))
                transport._directory = tempfile.TemporaryDirectory()
                try:
                    declaration = ImageDeclaration("benchmark.stage:test", "publisher", source,
                                                   "publisher", (1,), "linux/amd64",
                                                   "sha256:" + "0" * 64)
                    with self.assertRaises(ValueError):
                        registry.preflight_pinned_images([declaration], transport, mode="missing")
                finally:
                    transport.__exit__(None, None, None)

    def test_admission_rejects_symlink_nonprivate_parent_and_foreign_owner(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as scratch:
            archive = Path(directory) / "image.tar"
            oci_archive(archive)
            link = archive.with_name("link.tar")
            link.symlink_to(archive)
            with self.assertRaisesRegex(ValueError, "canonical"):
                local_oci_source.freeze_archive(link, Path(scratch) / "link")
            archive.parent.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "owner-private"):
                local_oci_source.freeze_archive(archive, Path(scratch) / "public")
            archive.parent.chmod(0o700)
            original = os.fstat

            def foreign_file(descriptor):
                info = original(descriptor)
                if info.st_ino == archive.stat().st_ino:
                    fields = list(info)
                    fields[4] = os.getuid() + 1
                    return os.stat_result(fields)
                return info

            with mock.patch.object(local_oci_source.os, "fstat", side_effect=foreign_file):
                with self.assertRaisesRegex(ValueError, "current-user"):
                    local_oci_source.freeze_archive(archive, Path(scratch) / "foreign")

    def test_directory_records_never_materialize_paths_and_traversal_files_fail(self):
        for directory_record in (True, False):
            with self.subTest(directory=directory_record), tempfile.TemporaryDirectory() as root:
                archive = Path(root) / "image.tar"
                oci_archive(archive)
                with tarfile.open(archive, "a") as stream:
                    member = tarfile.TarInfo("../escape")
                    member.type = tarfile.DIRTYPE if directory_record else tarfile.REGTYPE
                    member.size = 0 if directory_record else 1
                    stream.addfile(member, None if directory_record else io.BytesIO(b"x"))
                destination = Path(root) / "frozen"
                if directory_record:
                    layout, _ = local_oci_source.freeze_archive(archive, destination)
                    self.assertTrue((layout / "index.json").is_file())
                    self.assertFalse((destination / "escape").exists())
                else:
                    with self.assertRaisesRegex(ValueError, "Unexpected OCI member path"):
                        local_oci_source.freeze_archive(archive, destination)
