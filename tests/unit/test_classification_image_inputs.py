"""Offline classification build contexts, builder bindings and OCI byte verification."""

# Exercise shared builder admission and the recipe's immutable input constraints.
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
import sys
import tempfile
import tarfile
import time
import traceback
from types import SimpleNamespace
import unittest
from unittest import mock

from infrastructure import oci_image_build as oci_build


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "application/image_classification/src/build_image.py"


def digest(data):
    """Return the SHA-256 spelling used by image descriptors."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def oci_archive(path, *, wrong_diff=False, corrupt_layer=False, attestation=False,
                omit_index_media_type=False, nested=False, omit_nested_media_type=False,
                index_media_type="application/vnd.oci.image.index.v1+json",
                nested_media_type="application/vnd.oci.image.index.v1+json",
                omit_descriptor_media_type=False):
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
    if nested:
        document = {"schemaVersion": 2, "manifests": manifests}
        if not omit_nested_media_type:
            document["mediaType"] = nested_media_type
        raw_index = json.dumps(document).encode()
        blobs[digest(raw_index)] = raw_index
        descriptor = {"digest": digest(raw_index), "size": len(raw_index)}
        if not omit_descriptor_media_type:
            descriptor["mediaType"] = "application/vnd.oci.image.index.v1+json"
        manifests = [descriptor]
    document = {"schemaVersion": 2, "manifests": manifests}
    if not omit_index_media_type:
        document["mediaType"] = index_media_type
    index = json.dumps(document).encode()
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
        for role in ("publisher", "subscriber", "combined"):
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
        self.asset_fixture()
        self.real_popen = subprocess.Popen
        mock.patch.object(self.recipe.subprocess, "Popen",
                          side_effect=AssertionError("Real acquisition/build process forbidden")).start()

    def asset_fixture(self):
        """Small synthetic archives exercise actual preparation without network or real assets."""
        images, payloads = [], {}
        for category in ("daisy", "dandelion", "roses", "sunflowers", "tulips"):
            for rank in range(1, 13):
                name = f"flower_photos/{category}/{rank:02d}.jpg"
                raw = f"synthetic flower bytes {category} {rank}".encode()
                payloads[name] = raw
                images.append({"member": name, "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(), "category": category,
                    "dimensions": [2, 3], "attribution": name + " CC-BY fixture attribution",
                    "context_path": f"src/images/flower_{category}_{rank:02d}.JPEG"})
        license_bytes = ("Fixture license preamble\n" + "\n".join(i["attribution"] for i in images)).encode()
        payloads["flower_photos/LICENSE.txt"] = license_bytes
        assets = self.source / "assets"
        assets.mkdir()
        (assets / "flower60.NOTICE.txt").write_bytes(license_bytes)
        self.cache = self.source / ".asset-cache"
        self.cache.mkdir(mode=0o700)
        self.archives = {}
        self.archive_payloads = {"flower": payloads,
            "model": {"./mobilenet_v1_1.0_224.tflite": self.model["model.tflite"]},
            "labels": {"mobilenet_v1_1.0_224/labels.txt": self.model["labels.txt"]}}
        for kind, files in self.archive_payloads.items():
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w:gz") as archive:
                for name, data in files.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            data = raw.getvalue()
            record = {"url": f"https://storage.googleapis.com/fixture/{kind}.tgz",
                      "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                      "compressed_cap": 65536, "decoded_cap": 131072}
            self.archives[kind] = record
            path = self.cache / (record["sha256"] + ".tgz")
            path.write_bytes(data)
            path.chmod(0o600)
        sources = [{"kind": kind, "url": self.archives[kind]["url"],
                    "archive_sha256": self.archives[kind]["sha256"],
                    "archive_bytes": self.archives[kind]["bytes"], "member": next(iter(files)),
                    "member_sha256": hashlib.sha256(next(iter(files.values()))).hexdigest(),
                    "bytes": len(next(iter(files.values())))}
                   for kind, files in self.archive_payloads.items() if kind != "flower"]
        self.asset_manifest = {"kind": "ContinuumClassificationAssetInputs", "schema_version": 1,
            "input_set": "tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1",
            "photos": {"url": self.archives["flower"]["url"],
                "archive_sha256": self.archives["flower"]["sha256"],
                "archive_bytes": self.archives["flower"]["bytes"], "images": images,
                "license_member": "flower_photos/LICENSE.txt",
                "license_sha256": hashlib.sha256(license_bytes).hexdigest()},
            "model_labels": {"sources": sources, "notice_binding": self.notice_fixture(assets)}}
        (assets / "inputs.json").write_text(json.dumps(self.asset_manifest))
        mock.patch.object(self.recipe, "_ASSET_ARCHIVES", self.archives, create=True).start()

    def notice_fixture(self, assets):
        """Tiny text fixtures exercise finite subscriber notice admission."""
        names = ("model-labels.NOTICE.txt", "licenses/Apache-2.0.txt",
                 "licenses/AOSP-MobileNet-README.txt", "licenses/Arm-labels-MIT.txt",
                 "licenses/Arm-labels.txt.license", "licenses/WordNet-3.0.txt")
        files = []
        for name in names:
            raw = ("synthetic notice " + name + "\n").encode()
            path = assets / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(raw)
            files.append({"path": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        return {"kind": "ContinuumModelLabelsNoticeBinding", "schema_version": 1,
                "publication_authorized": False, "files": files}

    def test_subscriber_notice_bundle_is_verified_packaged_and_receipted(self):
        try:
            receipt = self.prepare("subscriber", "notices")
        except (ValueError, AttributeError) as error:
            self.fail("Versioned recovered notice binding must prepare: " + str(error))
        expected = json.loads(receipt.read_bytes())
        for row in self.asset_manifest["model_labels"]["notice_binding"]["files"]:
            name = "src/notices/" + row["path"]
            self.assertEqual((receipt.parent / "context" / name).read_bytes(),
                             (self.source / "assets" / row["path"]).read_bytes())
            self.assertEqual(expected["model_labels_notice_binding"]["files"][name],
                             expected["files"][name])
        self.assertEqual(len(expected["model_labels_notice_binding"]["files"]), 6)
        self.assertEqual(expected["model_labels_notice_binding"]["schema_version"], 1)
        self.assertEqual(expected["distribution"]["model_labels_notices"],
                         "versioned-source-notices-included")
        self.assertFalse(expected["distribution"]["publication_authorized"])

    def test_subscriber_invalid_notice_bindings_fail_before_asset_acquisition(self):
        manifest = self.source / "assets/inputs.json"
        original = manifest.read_bytes()
        for fault in ("pending", "version", "unknown", "missing", "missing_binding", "missing_file",
                      "changed", "symlink", "duplicate", "cap", "total_cap", "bool_size", "publication"):
            with self.subTest(fault=fault):
                value = json.loads(original)
                binding = value["model_labels"]["notice_binding"]
                row = binding["files"][0]
                notice = self.source / "assets" / row["path"]
                raw = notice.read_bytes()
                if fault == "pending":
                    value["model_labels"]["notice_binding"] = "pending"
                elif fault == "version":
                    binding["schema_version"] = 2
                elif fault == "unknown":
                    row["path"] = "../unlisted.txt"
                elif fault == "missing":
                    binding["files"].pop()
                elif fault == "missing_binding":
                    value["model_labels"].pop("notice_binding")
                elif fault == "missing_file":
                    notice.unlink()
                elif fault == "changed":
                    notice.write_bytes(b"tampered")
                elif fault == "symlink":
                    notice.unlink()
                    notice.symlink_to(self.source / "assets/flower60.NOTICE.txt")
                elif fault == "duplicate":
                    binding["files"].append(row.copy())
                elif fault == "cap":
                    row["bytes"] = 65537
                elif fault == "total_cap":
                    for item in binding["files"]:
                        item["bytes"] = 12000
                elif fault == "bool_size":
                    row["bytes"] = True
                else:
                    binding["publication_authorized"] = True
                manifest.write_text(json.dumps(value))
                try:
                    with mock.patch.object(self.recipe, "_cached_asset") as acquire:
                        with self.assertRaises(ValueError):
                            self.prepare("subscriber", "invalid-notice-" + fault)
                        acquire.assert_not_called()
                    self.assertFalse((self.workspace / ("invalid-notice-" + fault) /
                                      "expected.json").exists())
                finally:
                    if notice.is_symlink():
                        notice.unlink()
                    notice.write_bytes(raw)
                    manifest.write_bytes(original)

    def test_publisher_retains_flower_notices_without_subscriber_notice_files(self):
        for row in self.asset_manifest["model_labels"]["notice_binding"]["files"]:
            (self.source / "assets" / row["path"]).unlink()
        expected = json.loads(self.prepare("publisher", "flowers-only").read_bytes())
        self.assertIn("src/flower60.NOTICE.txt", expected["files"])
        self.assertEqual({name for name in expected["files"] if name.startswith("src/notices/")},
                         {"src/notices/Continuum-MIT.txt"})
        self.assertIsNone(expected["model_labels_notice_binding"])

    def test_tracked_notice_manifest_preserves_exact_wordnet_license_and_rights_limits(self):
        assets = ROOT / "application/image_classification/src/assets"
        manifest = json.loads((assets / "inputs.json").read_bytes())
        binding = manifest["model_labels"]["notice_binding"]
        self.assertLessEqual(sum(row["bytes"] for row in binding["files"]), 65536)
        for row in binding["files"]:
            raw = (assets / row["path"]).read_bytes()
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()),
                             (row["bytes"], row["sha256"]))
        wordnet = next(row for row in binding["files"] if row["path"] == "licenses/WordNet-3.0.txt")
        self.assertEqual(wordnet["sha256"],
                         "7731175a77952e259390b496fab905e57118b8d19ad3a8383c67eee724ff443f")
        provenance = manifest["model_labels"]["notice_provenance"]
        self.assertEqual(provenance["labels"]["LicenseConcluded"], "NOASSERTION")
        self.assertEqual(provenance["wordnet"]["matched_ordered_expressions"], 1000)
        self.assertFalse(binding["publication_authorized"])

    def test_normal_prepare_uses_verified_flower_cache_instead_of_tracked_sentinels(self):
        receipt = self.prepare()
        expected = json.loads(receipt.read_bytes())
        self.assertEqual(expected.get("input_set"), self.asset_manifest["input_set"])
        images = {name for name in expected["files"] if name.endswith(".JPEG")}
        self.assertEqual(images, {i["context_path"] for i in self.asset_manifest["photos"]["images"]})
        self.assertTrue((receipt.parent / "context/src/flower60.NOTICE.txt").is_file())
        for image in self.asset_manifest["photos"]["images"]:
            self.assertEqual((receipt.parent / "context" / image["context_path"]).read_bytes(),
                             self.archive_payloads["flower"][image["member"]])
        (self.source / "model/model.tflite").write_bytes(b"historical tracked weight sentinel")
        subscriber = self.prepare("subscriber", "cached-subscriber")
        self.assertEqual((subscriber.parent / "context/src/model.tflite").read_bytes(),
                         self.model["model.tflite"])
        self.assertEqual((self.source / "model/model.tflite").read_bytes(),
                         b"historical tracked weight sentinel")

    def test_normal_prepare_acquires_missing_pinned_archive_through_supervised_child(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        raw = path.read_bytes()
        path.unlink()
        children = []
        observation = self.download_observation("flower")

        class Child:
            returncode = 0

            def __init__(self, argv, **kwargs):
                children.append((argv, kwargs))
                os.write(int(argv[-4]), raw)

            def communicate(self, timeout):
                if not 0 < timeout <= 600:
                    raise AssertionError("unbounded child deadline")
                return observation, b""

            def poll(self):
                return 0

            def wait(self, timeout):
                return 0

        with mock.patch.object(self.recipe.subprocess, "Popen", Child):
            try:
                receipt = self.prepare()
            except FileNotFoundError:
                self.fail("normal prepare did not acquire the fixed missing archive")
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0][1]["env"], {})
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(path.stat().st_nlink, 1)
        self.assertEqual(json.loads(receipt.read_bytes())["input_set"], self.asset_manifest["input_set"])

    def download_observation(self, kind):
        record = self.archives[kind]
        return json.dumps({"url": record["url"], "final_url": record["url"], "status": 200,
                           "bytes": record["bytes"], "sha256": record["sha256"], "redirects": 0,
                           "certificate_verification": "default verified HTTPS context"}).encode()

    def acquisition_child(self, raw, before_write=None):
        """Fake only the transport; exercise production admission and publication."""
        observation = self.download_observation("flower")

        class Child:
            returncode = 0
            pid = 12345

            def __init__(self, argv, **kwargs):
                if before_write:
                    before_write(argv)
                destination = argv[-4]
                if destination.isdecimal():
                    descriptor = int(destination)
                    if kwargs.get("pass_fds") != (descriptor,):
                        raise AssertionError("Only the held output descriptor may be inherited")
                    os.write(descriptor, raw)
                else:
                    Path(destination).write_bytes(raw)
                    Path(destination).chmod(0o600)

            def communicate(self, timeout):
                if not 0 < timeout <= 600:
                    raise AssertionError("Unbounded fake child timeout")
                return observation, b""

            def poll(self):
                return 0

            def wait(self, timeout):
                return 0

        return Child

    def test_owned_acquisition_close_faults_preserve_exact_cancellation(self):
        """Output and directory teardown cannot replace an operator cancellation."""
        raw = (self.cache / (self.archives["flower"]["sha256"] + ".tgz")).read_bytes()
        for target in ("output", "attempt", "cache"):
            with self.subTest(target=target):
                self.acquisition_close_fault(target, KeyboardInterrupt("exact cancellation"), raw)

    def test_owned_acquisition_standalone_close_faults_surface(self):
        """Successful acquisition cannot hide uncertain descriptor cleanup."""
        raw = (self.cache / (self.archives["flower"]["sha256"] + ".tgz")).read_bytes()
        for target in ("output", "attempt", "cache"):
            with self.subTest(target=target):
                self.acquisition_close_fault(target, None, raw)

    def acquisition_close_fault(self, target, primary, raw):
        """Close the actual owned descriptor before injecting a single close error."""
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        path.unlink(missing_ok=True)
        descriptors, identities, closes = {}, {}, []
        close, check = os.close, self.recipe._asset_check_directory
        close_error = OSError("owned " + target + " close uncertainty")
        def remember(label, descriptor):
            descriptors[label] = descriptor
            info = os.fstat(descriptor)
            identities[label] = (info.st_dev, info.st_ino)

        base = self.acquisition_child(raw, lambda argv: remember("output", int(argv[-4])))

        class Child(base):
            calls = 0

            def communicate(self, timeout):
                self.calls += 1
                if primary is not None and self.calls == 1:
                    raise primary
                return super().communicate(timeout)

        def capture(directory, descriptor):
            if directory == self.cache:
                remember("cache", descriptor)
            elif directory.parent == self.cache and directory.name.startswith("acquire-"):
                remember("attempt", descriptor)
            return check(directory, descriptor)

        def close_fault(descriptor):
            info = os.fstat(descriptor)
            owned = (descriptor == descriptors.get(target)
                     and (info.st_dev, info.st_ino) == identities.get(target))
            close(descriptor)
            if owned:
                closes.append(descriptor)
                raise close_error

        with mock.patch.object(self.recipe, "_asset_check_directory", side_effect=capture), \
                mock.patch.object(self.recipe.subprocess, "Popen", Child), \
                mock.patch.object(self.recipe.os, "close", side_effect=close_fault):
            with self.assertRaises(BaseException) as raised:
                self.prepare(name=f"close-{target}-{primary is not None}")
        self.assertIs(raised.exception, primary if primary is not None else close_error)
        if primary is not None:
            self.assertTrue(any("close" in note and "unverified" in note
                                for note in primary.__notes__))
        self.assertEqual(closes, [descriptors[target]])
        for descriptor in descriptors.values():
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_receipt_close_and_unlink_faults_preserve_body_or_first_cleanup_error(self):
        """Receipt body, temporary unlink and close retain their failure ordering."""
        for body_failure, unlink_failure in ((True, False), (False, False),
                                              (True, True), (False, True)):
            with self.subTest(body=body_failure, unlink=unlink_failure):
                attempt = self.cache / f"receipt-{body_failure}-{unlink_failure}"
                attempt.mkdir(mode=0o700)
                directory = os.open(attempt, os.O_RDONLY | os.O_DIRECTORY)
                descriptor, closes = [], []
                body = KeyboardInterrupt("receipt body cancellation")
                unlink_error = OSError("receipt temporary unlink uncertainty")
                close_error = OSError("receipt close uncertainty")
                opened, close, unlink = os.open, os.close, os.unlink
                link = self.recipe._asset_link

                def capture(name, *args, **kwargs):
                    value = opened(name, *args, **kwargs)
                    descriptor.append(value)
                    return value

                def close_fault(value):
                    close(value)
                    closes.append(value)
                    raise close_error

                def unlink_fault(*args, **kwargs):
                    if unlink_failure:
                        raise unlink_error
                    return unlink(*args, **kwargs)

                try:
                    with mock.patch.object(self.recipe.os, "open", side_effect=capture), \
                            mock.patch.object(self.recipe.os, "close", side_effect=close_fault), \
                            mock.patch.object(self.recipe.os, "unlink", side_effect=unlink_fault), \
                            mock.patch.object(self.recipe, "_asset_link", side_effect=(body
                                               if body_failure else link)):
                        with self.assertRaises(BaseException) as raised:
                            self.recipe._asset_receipt(directory, "stdout", b"fixture")
                    expected = body if body_failure else unlink_error if unlink_failure else close_error
                    self.assertIs(raised.exception, expected)
                    if expected is not close_error:
                        self.assertTrue(any("close" in note
                                            for note in getattr(expected, "__notes__", ())))
                    if body_failure and unlink_failure:
                        self.assertTrue(any("unlink" in note
                                            for note in getattr(body, "__notes__", ())))
                    self.assertEqual(closes, descriptor)
                    for value in descriptor:
                        with self.assertRaises(OSError):
                            os.fstat(value)
                finally:
                    close(directory)

    def test_preservation_close_faults_retain_body_error_and_surface_standalone(self):
        """Bounded diagnostic copying retains a cancellation during FD teardown."""
        for body_failure in (True, False):
            with self.subTest(body=body_failure):
                directory = os.open(self.cache, os.O_RDONLY | os.O_DIRECTORY)
                source = os.open(self.cache / "preserve-source", os.O_RDWR | os.O_CREAT, 0o600)
                os.write(source, b"fixture")
                body = KeyboardInterrupt("preservation body cancellation")
                close_error = OSError("preservation close uncertainty")
                descriptor, closes = [], []
                opened, close, pread = os.open, os.close, os.pread

                def capture(name, *args, **kwargs):
                    value = opened(name, *args, **kwargs)
                    descriptor.append(value)
                    return value

                def close_fault(value):
                    close(value)
                    closes.append(value)
                    raise close_error

                try:
                    with mock.patch.object(self.recipe.os, "open", side_effect=capture), \
                            mock.patch.object(self.recipe.os, "close", side_effect=close_fault), \
                            mock.patch.object(self.recipe.os, "pread", side_effect=(body
                                               if body_failure else pread)), \
                            mock.patch.object(self.recipe, "_asset_link", side_effect=OSError("link")):
                        with self.assertRaises(BaseException) as raised:
                            self.recipe._asset_preserve(source, directory, 100)
                    self.assertIs(raised.exception, body if body_failure else close_error)
                    if body_failure:
                        self.assertTrue(any("close" in note
                                            for note in getattr(body, "__notes__", ())))
                    self.assertEqual(closes, descriptor)
                    for value in descriptor:
                        with self.assertRaises(OSError):
                            os.fstat(value)
                finally:
                    close(source)
                    close(directory)

    def test_cache_replacement_never_redirects_child_or_receipt_writes(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        raw = path.read_bytes()
        path.unlink()
        outside = self.workspace / "outside"
        outside.mkdir(mode=0o700)
        saved = self.source / "original-cache"

        def replace_cache(argv):
            self.cache.rename(saved)
            self.cache.symlink_to(outside, target_is_directory=True)
            if not argv[-4].isdecimal():
                (outside / Path(argv[-4]).parent.name).mkdir(mode=0o700)

        with mock.patch.object(self.recipe.subprocess, "Popen",
                               self.acquisition_child(raw, replace_cache)):
            with self.assertRaises((ValueError, OSError)):
                self.prepare(name="cache-replaced")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.workspace / "cache-replaced/expected.json").exists())
        attempt, = saved.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), raw)
        self.assertTrue((attempt / "acquisition.json").is_file())

    def test_changed_partial_at_link_cannot_publish_success_and_preserves_rejected_bytes(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        raw = path.read_bytes()
        path.unlink()
        rejected = b"changed after full partial verification"
        real_link = os.link

        def mutate_at_link(source, destination, **kwargs):
            if str(destination) == path.name or Path(destination) == path:
                Path(source).write_bytes(rejected)
            return real_link(source, destination, **kwargs)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe.os, "link", side_effect=mutate_at_link):
            with self.assertRaises(ValueError):
                self.prepare(name="partial-mutated")
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), rejected)
        self.assertFalse((self.workspace / "partial-mutated/expected.json").exists())

    def missing_flower(self):
        """Remove only the fixture's flower archive to exercise normal acquisition."""
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        raw = path.read_bytes()
        path.unlink()
        return path, raw

    def test_linux_fd_source_link_binds_held_inode_and_ordinary_cache_rejects_extra_link(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        directory = os.open(self.cache, os.O_RDONLY | os.O_DIRECTORY)
        descriptor = os.open(path, os.O_RDONLY)
        try:
            self.recipe._asset_link(descriptor, directory, "fixture-link")
            self.assertEqual(os.stat("fixture-link", dir_fd=directory).st_ino,
                             os.fstat(descriptor).st_ino)
            self.assertEqual(os.fstat(descriptor).st_nlink, 2)
            with self.assertRaisesRegex(ValueError, "ownership"):
                self.prepare()
            os.unlink("fixture-link", dir_fd=directory)
            self.assertEqual(os.fstat(descriptor).st_nlink, 1)
        finally:
            os.close(descriptor)
            os.close(directory)

    def test_final_full_verification_failure_keeps_named_raw_partial_during_rollback(self):
        path, raw = self.missing_flower()
        archive = self.recipe._asset_archive
        primary = ValueError("final parse failure")

        def fail_final(*args, **kwargs):
            if kwargs.get("promotion"):
                attempt_fd, output_fd = kwargs["promotion"]
                self.assertEqual(os.fstat(output_fd).st_nlink, 2)
                self.assertTrue(self.recipe._asset_same(attempt_fd, "payload.partial", output_fd))
                raise primary
            return archive(*args, **kwargs)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe, "_asset_archive", side_effect=fail_final):
            with self.assertRaises(ValueError) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), raw)
        self.assertEqual((attempt / "payload.partial").stat().st_nlink, 1)

    def test_late_fsync_failure_restores_partial_before_final_rollback(self):
        path, raw = self.missing_flower()
        fsync = os.fsync
        primary = OSError("late attempt fsync")
        injected = []

        def fail_after_unlink(descriptor):
            target = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if target.name.startswith("acquire-") and path.exists() and not (
                    target / "payload.partial").exists() and not injected:
                injected.append(descriptor)
                raise primary
            return fsync(descriptor)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe.os, "fsync", side_effect=fail_after_unlink):
            with self.assertRaises(OSError) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertTrue(injected)
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), raw)
        receipt = json.loads((attempt / "acquisition.json").read_bytes())
        self.assertEqual(receipt["raw_preservation"]["method"], "restored link")

    def test_late_occupied_partial_uses_bounded_diagnostic_and_preserves_foreign_name(self):
        path, raw = self.missing_flower()
        unlink = os.unlink
        primary = KeyboardInterrupt("late cancellation")
        injected = []

        def occupy_partial(name, **kwargs):
            result = unlink(name, **kwargs)
            if name == "payload.partial" and not injected:
                injected.append(name)
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                             dir_fd=kwargs["dir_fd"])
                os.write(fd, b"foreign partial")
                os.close(fd)
                raise primary
            return result

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe.os, "unlink", side_effect=occupy_partial):
            with self.assertRaises(KeyboardInterrupt) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), b"foreign partial")
        diagnostic, = attempt.glob("diagnostic-*.partial")
        self.assertEqual(diagnostic.read_bytes(), raw)
        receipt = json.loads((attempt / "acquisition.json").read_bytes())
        self.assertTrue(receipt["raw_preservation"]["complete"])
        self.assertEqual(receipt["raw_preservation"]["sha256"], hashlib.sha256(raw).hexdigest())

    def test_late_zero_link_and_foreign_final_preserve_fd_bytes_without_foreign_deletion(self):
        path, raw = self.missing_flower()
        unlink = os.unlink
        primary = ValueError("final replaced after partial removal")
        injected = []

        def replace_final(name, **kwargs):
            result = unlink(name, **kwargs)
            if name == "payload.partial" and not injected:
                injected.append(name)
                unlink(path)
                path.write_bytes(b"foreign final")
                path.chmod(0o600)
                raise primary
            return result

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe.os, "unlink", side_effect=replace_final):
            with self.assertRaises(ValueError) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertEqual(path.read_bytes(), b"foreign final")
        attempt, = self.cache.glob("acquire-*")
        diagnostic, = attempt.glob("diagnostic-*.partial")
        self.assertEqual(diagnostic.read_bytes(), raw)
        self.assertTrue(any("named inode changed" in note
                            for note in getattr(primary, "__notes__", [])))

    def test_receipt_failure_after_partial_removal_preserves_bytes_and_closes_output_fd(self):
        path, raw = self.missing_flower()
        publish = self.recipe._asset_receipt
        primary = OSError("stdout receipt disk error")
        output_fds = []

        def fail_stream(directory, name, value):
            if name == "stdout":
                raise primary
            return publish(directory, name, value)

        def capture_descriptor(argv):
            output_fds.append(int(argv[-4]))

        with mock.patch.object(self.recipe.subprocess, "Popen",
                               self.acquisition_child(raw, capture_descriptor)), \
                mock.patch.object(self.recipe, "_asset_receipt", side_effect=fail_stream):
            with self.assertRaises(OSError) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), raw)
        self.assertIs(json.loads((attempt / "acquisition.json").read_bytes())[
            "cache_promoted_or_verified_winner"], False)
        for descriptor in output_fds:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_preservation_failure_keeps_last_link_and_valid_cache_requires_full_revalidation(self):
        path, raw = self.missing_flower()
        primary = OSError("evidence failure")
        publish = self.recipe._asset_receipt

        def fail_stream(directory, name, value):
            if name == "stdout":
                raise primary
            return publish(directory, name, value)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe, "_asset_receipt", side_effect=fail_stream), \
                mock.patch.object(self.recipe, "_asset_preserve", side_effect=OSError("no space")):
            with self.assertRaises(OSError) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertEqual(path.read_bytes(), raw)
        self.assertTrue(any("preservation unverified" in note
                            for note in getattr(primary, "__notes__", [])))
        self.assertTrue(any("final retained" in note
                            for note in getattr(primary, "__notes__", [])))
        self.prepare(name="fully-revalidated-after-evidence-failure")

    def test_partial_name_replaced_at_promotion_does_not_change_fd_source_authority(self):
        path, raw = self.missing_flower()
        link = self.recipe._asset_link
        injected = []

        def replace_partial(descriptor, directory, name):
            if name == path.name and not injected:
                injected.append(name)
                attempt, = self.cache.glob("acquire-*")
                (attempt / "payload.partial").unlink()
                (attempt / "payload.partial").write_bytes(b"foreign partial")
            return link(descriptor, directory, name)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe, "_asset_link", side_effect=replace_partial):
            with self.assertRaises((ValueError, OSError)):
                self.prepare()
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), b"foreign partial")
        diagnostic, = attempt.glob("diagnostic-*.partial")
        self.assertEqual(diagnostic.read_bytes(), raw)

    def test_attempt_replacement_cannot_redirect_partial_or_receipt(self):
        _path, raw = self.missing_flower()
        outside = self.workspace / "outside"
        outside.mkdir(mode=0o700)
        saved = self.cache / "saved-attempt"

        def replace_attempt(argv):
            attempt = Path(os.readlink(f"/proc/self/fd/{argv[-4]}")).parent
            attempt.rename(saved)
            attempt.symlink_to(outside, target_is_directory=True)

        with mock.patch.object(self.recipe.subprocess, "Popen",
                               self.acquisition_child(raw, replace_attempt)):
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual((saved / "payload.partial").read_bytes(), raw)
        self.assertTrue((saved / "acquisition.json").is_file())

    def test_unlinked_fd_diagnostic_copy_records_bounded_prefix(self):
        attempt = self.cache / "owned-diagnostic"
        attempt.mkdir(mode=0o700)
        directory = os.open(attempt, os.O_RDONLY | os.O_DIRECTORY)
        descriptor = os.open(attempt / "raw", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(descriptor, b"more than the bounded prefix")
            os.unlink("raw", dir_fd=directory)
            self.assertEqual(os.fstat(descriptor).st_nlink, 0)
            observed = self.recipe._asset_preserve(descriptor, directory, 4)
            self.assertFalse(observed["complete"])
            self.assertTrue(observed["truncated"])
            self.assertEqual((attempt / observed["name"]).read_bytes(), b"more")
        finally:
            os.close(descriptor)
            os.close(directory)

    def test_cache_replacement_at_attempt_creation_uses_held_cache_only(self):
        _path, _raw = self.missing_flower()
        outside = self.workspace / "outside"
        outside.mkdir(mode=0o700)
        saved = self.source / "saved-cache"
        mkdir = os.mkdir
        swapped = []

        def replace_before_mkdir(name, *args, **kwargs):
            if str(name).startswith("acquire-") and kwargs.get("dir_fd") is not None:
                self.cache.rename(saved)
                self.cache.symlink_to(outside, target_is_directory=True)
                swapped.append(name)
            return mkdir(name, *args, **kwargs)

        with mock.patch.object(self.recipe.os, "mkdir", side_effect=replace_before_mkdir):
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertTrue(swapped)
        self.assertEqual(list(outside.iterdir()), [])
        attempt, = saved.glob("acquire-*")
        self.assertFalse((attempt / "payload.partial").exists())
        self.assertTrue((attempt / "acquisition.json").is_file())

    def test_cache_replacement_during_receipt_publication_never_writes_outside(self):
        path, raw = self.missing_flower()
        outside = self.workspace / "outside"
        outside.mkdir(mode=0o700)
        saved = self.source / "saved-cache"
        publish = self.recipe._asset_receipt
        swapped = []

        def replace_at_receipt(directory, name, value):
            if not swapped:
                self.cache.rename(saved)
                self.cache.symlink_to(outside, target_is_directory=True)
                swapped.append(name)
            return publish(directory, name, value)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe, "_asset_receipt", side_effect=replace_at_receipt):
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((saved / path.name).exists())
        attempt, = saved.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), raw)
        self.assertTrue((attempt / "acquisition.json").is_file())

    def test_final_mutation_during_full_verification_is_rejected_and_raw_bytes_retained(self):
        path, raw = self.missing_flower()
        archive = self.recipe._asset_archive
        rejected = b"invalid post-link bytes"

        def mutate_final(*args, **kwargs):
            if kwargs.get("promotion"):
                path.write_bytes(rejected)
            return archive(*args, **kwargs)

        with mock.patch.object(self.recipe.subprocess, "Popen", self.acquisition_child(raw)), \
                mock.patch.object(self.recipe, "_asset_archive", side_effect=mutate_final):
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertFalse(path.exists())
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "payload.partial").read_bytes(), rejected)
        os.link(attempt / "payload.partial", path)
        (attempt / "payload.partial").unlink()
        with self.assertRaises(ValueError):
            self.prepare(name="invalid-retained-bytes-fail-ordinary-validation")

    def prepare(self, role="publisher", name="prepared"):
        """Enter the shared prepare API with a fresh output allocation."""
        return self.recipe.prepare(role, self.wheels, self.workspace / name)

    def test_combined_preparation_contains_both_verified_asset_and_notice_families(self):
        receipt = self.prepare('combined', 'combined')
        expected = json.loads(receipt.read_bytes())
        context = receipt.parent / 'context'
        self.assertEqual(expected['role'], 'combined')
        self.assertEqual(expected['input_set'], self.asset_manifest['input_set'])
        photos = {row['context_path'] for row in self.asset_manifest['photos']['images']}
        self.assertEqual({name for name in expected['files'] if name.startswith('src/images/')},
                         photos)
        for name, data in self.model.items():
            self.assertEqual((context / 'src' / name).read_bytes(), data)
        self.assertEqual((context / 'src/flower60.NOTICE.txt').read_bytes(),
                         (self.source / 'assets/flower60.NOTICE.txt').read_bytes())
        self.assertEqual((context / "src/notices/Continuum-MIT.txt").read_bytes(),
                         (ROOT / "LICENSE").read_bytes())
        self.assertEqual(len(expected['model_labels_notice_binding']['files']), 6)
        self.assertEqual(expected['distribution'], {
            'photos': 'approved-flower60-attribution-included',
            'model_labels_notices': 'versioned-source-notices-included',
            'publication_authorized': False})
        self.assertEqual((context / 'src/combined.py').read_bytes(),
                         (self.source / 'combined/src/combined.py').read_bytes())
        self.assertEqual(expected['files']['wheels/fixture-1-py3-none-any.whl']['sha256'],
                         hashlib.sha256((self.wheels / 'fixture-1-py3-none-any.whl')
                                        .read_bytes()).hexdigest())

    def test_combined_preparation_rejects_mismatched_union_identities_or_overlapping_bytes(self):
        original = self.recipe._selected_asset_inputs
        for fault in ('input-set', 'manifest', 'overlap'):
            def selected(role, cache, descriptor, **kwargs):
                files, input_set, manifest = original(role, cache, descriptor, **kwargs)
                if role == 'subscriber':
                    if fault == 'input-set':
                        input_set += '-changed'
                    elif fault == 'manifest':
                        manifest = '0' * 64
                    else:
                        files['src/classification-inputs.json'] += b'changed'
                return files, input_set, manifest
            with self.subTest(fault=fault), mock.patch.object(
                    self.recipe, '_selected_asset_inputs', side_effect=selected):
                with self.assertRaisesRegex(ValueError, 'Combined asset'):
                    self.prepare('combined', 'combined-invalid-' + fault)

    def archive_bytes(self, entries, *, tail=None):
        """Make tiny literal headers, including intentionally unsupported records."""
        raw = bytearray()
        for info, data in entries:
            raw.extend(info.tobuf(format=tarfile.USTAR_FORMAT))
            raw.extend(data)
            raw.extend(b"\0" * ((-len(data)) % 512))
        raw.extend(b"\0" * 1024 if tail is None else tail)
        compressed = gzip.compress(raw, mtime=0)
        record = {"sha256": hashlib.sha256(compressed).hexdigest(), "bytes": len(compressed),
                  "compressed_cap": 1024**2, "decoded_cap": 8 * 1024**2}
        path = self.workspace / (record["sha256"] + ".tgz")
        path.write_bytes(compressed)
        path.chmod(0o600)
        return path, record

    def test_archive_rejects_unsupported_headers_and_duplicate_or_escaping_names(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.XHDTYPE, tarfile.XGLTYPE,
                     tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.GNUTYPE_SPARSE,
                     tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE):
            info = tarfile.TarInfo("unselected")
            info.type = kind
            info.size = 128 * 1024**2
            path, record = self.archive_bytes([(info, b"")])
            with self.subTest(type=kind), self.assertRaisesRegex(ValueError, "Unsupported"):
                self.recipe._asset_archive(path, record, {})
        for name in ("../escape", "/absolute", "a/../../escape", "a\\escape"):
            path, record = self.archive_bytes([(tarfile.TarInfo(name), b"")])
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.recipe._asset_archive(path, record, {})
        path, record = self.archive_bytes([(tarfile.TarInfo("same"), b""),
                                           (tarfile.TarInfo("./same"), b"")])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.recipe._asset_archive(path, record, {})

    def test_archive_counts_headers_padding_skipped_payload_and_trailing_stream(self):
        for payload, cap in ((b"x", 700), (b"x" * 8192, 2048)):
            info = tarfile.TarInfo("unselected")
            info.size = len(payload)
            path, record = self.archive_bytes([(info, payload)])
            with self.subTest(cap=cap), self.assertRaisesRegex(ValueError, "decoded"):
                self.recipe._asset_archive(path, {**record, "decoded_cap": cap}, {})
        path, record = self.archive_bytes([], tail=b"\0" * 8192)
        with self.assertRaisesRegex(ValueError, "before EOF"):
            self.recipe._asset_archive(path, {**record, "decoded_cap": 4096}, {})
        path, record = self.archive_bytes([(tarfile.TarInfo(str(i)), b"") for i in range(8193)])
        with self.assertRaisesRegex(ValueError, "member"):
            self.recipe._asset_archive(path, record, {})
        info = tarfile.TarInfo("oversized")
        info.size = 128 * 1024**2 + 1
        path, record = self.archive_bytes([(info, b"")])
        with self.assertRaises(ValueError):
            self.recipe._asset_archive(path, record, {})

    def test_cache_root_and_archives_reject_public_symlink_and_hardlink_entries(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        raw = path.read_bytes()
        for scenario in ("root_mode", "file_mode", "symlink", "hardlink"):
            with self.subTest(scenario=scenario):
                if scenario == "root_mode":
                    self.cache.chmod(0o755)
                elif scenario == "file_mode":
                    path.chmod(0o644)
                elif scenario == "symlink":
                    path.unlink()
                    other = self.workspace / "archive-sentinel"
                    other.write_bytes(raw)
                    path.symlink_to(other)
                else:
                    os.link(path, self.workspace / "hardlink-sentinel")
                try:
                    with self.assertRaises((ValueError, OSError)):
                        self.prepare(name=scenario)
                finally:
                    self.cache.chmod(0o700)
                    if path.is_symlink():
                        path.unlink()
                        path.write_bytes(raw)
                    (self.workspace / "hardlink-sentinel").unlink(missing_ok=True)
                    path.chmod(0o600)

    def test_manifest_notice_member_and_compressed_corruption_cannot_publish_success(self):
        manifest = self.source / "assets/inputs.json"
        notice = self.source / "assets/flower60.NOTICE.txt"
        archive = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        original_manifest, original_notice, original_archive = (
            manifest.read_bytes(), notice.read_bytes(), archive.read_bytes())
        for scenario in ("selected_hash", "notice", "license", "dimension", "category", "archive"):
            with self.subTest(scenario=scenario):
                value = json.loads(original_manifest)
                if scenario == "selected_hash":
                    value["photos"]["images"][0]["sha256"] = "0" * 64
                elif scenario == "license":
                    value["photos"]["license_sha256"] = "0" * 64
                elif scenario == "dimension":
                    value["photos"]["images"][0]["dimensions"] = [False, 3]
                elif scenario == "category":
                    value["photos"]["images"][0]["category"] = "other"
                elif scenario == "notice":
                    notice.write_bytes(b"missing attribution")
                else:
                    archive.write_bytes(original_archive[:-1])
                manifest.write_text(json.dumps(value))
                output = self.workspace / scenario
                try:
                    with self.assertRaises(ValueError):
                        self.recipe.prepare("publisher", self.wheels, output)
                    self.assertFalse((output / "expected.json").exists())
                    self.assertTrue((output / "failure.json").is_file())
                finally:
                    manifest.write_bytes(original_manifest)
                    notice.write_bytes(original_notice)
                    archive.write_bytes(original_archive)

    def test_actual_prepare_main_uses_offline_cache_and_new_input_identity(self):
        output = self.workspace / "main-prepared"
        result = self.recipe.main(["publisher", "prepare", "--wheelhouse", str(self.wheels),
                                   "--output", str(output)])
        self.assertEqual(result, 0)
        expected = json.loads((output / "expected.json").read_bytes())
        self.assertEqual(expected["input_set"], self.asset_manifest["input_set"])
        self.assertEqual(expected["asset_manifest_sha256"],
                         hashlib.sha256((output / "context/src/classification-inputs.json")
                                        .read_bytes()).hexdigest())

    def run_download_worker(self, *, body=b"body", declared=None, status=200, encoding="identity",
                            final_url=None, expected_sha=None, clock=None, open_error=None):
        """Execute the production worker source with fake HTTPS, clocks and signal sinks."""
        import contextlib
        import signal
        import ssl
        import urllib.request
        url = self.archives["flower"]["url"]
        destination = self.workspace / "worker.partial"
        destination.unlink(missing_ok=True)
        output_fd = os.open(destination, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        self.addCleanup(os.close, output_fd)
        raw_stdout, raw_stderr = io.StringIO(), io.StringIO()
        payload = io.BytesIO(body)

        class Response:
            headers = {"Content-Length": str(len(body) if declared is None else declared),
                       "Content-Encoding": encoding}

            def __enter__(self):
                self.status = status
                return self

            def __exit__(self, *_args):
                return False

            def geturl(self):
                return url if final_url is None else final_url

            def read(self, count):
                return payload.read(count)

        opener = mock.Mock()
        opener.open.side_effect = open_error
        opener.open.return_value = Response()
        argv = ["worker", url, str(output_fd), str(len(body) if declared is None else declared),
                expected_sha or hashlib.sha256(body).hexdigest(), "600"]
        namespace = {}
        code = 0
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(urllib.request, "build_opener", return_value=opener) as builder, \
                mock.patch.object(ssl, "create_default_context", return_value=object()) as tls, \
                mock.patch.object(signal, "signal"), mock.patch.object(signal, "setitimer") as timers, \
                mock.patch("time.monotonic", side_effect=clock or [0, 1, 2, 3, 4]), \
                contextlib.redirect_stdout(raw_stdout), contextlib.redirect_stderr(raw_stderr):
            try:
                exec(compile(self.recipe._ASSET_DOWNLOAD, "<actual-fixed-download-worker>", "exec"),
                     namespace)
            except SystemExit as failure:
                code = failure.code
        tls.assert_called_once_with()
        self.assertEqual(builder.call_args.args[0].proxies, {})
        with self.assertRaisesRegex(ValueError, "redirects"):
            namespace["NoRedirect"]().redirect_request(None)
        self.assertEqual(timers.call_args_list[-1].args, (signal.ITIMER_REAL, 0))
        return code, destination, opener, timers, raw_stdout.getvalue(), raw_stderr.getvalue()

    def test_download_worker_uses_verified_tls_no_proxy_no_redirect_and_clipped_deadlines(self):
        code, path, opener, timers, stdout, stderr = self.run_download_worker(
            clock=[0, 595, 596, 599, 599])
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), b"body")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 5)
        self.assertEqual([call.args[1] for call in timers.call_args_list], [5, 4, 1, 0])
        self.assertEqual(json.loads(stdout)["bytes"], 4)
        self.assertEqual(stderr, "")

    def test_download_worker_rejects_http_encoding_size_digest_and_deadline_without_retry(self):
        cases = ({"status": 302}, {"status": 403}, {"encoding": "gzip"},
                 {"final_url": "https://foreign.example/asset"}, {"declared": 3},
                 {"declared": 5}, {"expected_sha": "0" * 64},
                 {"clock": [0, 601]}, {"open_error": TimeoutError("stalled DNS/connect")})
        for options in cases:
            with self.subTest(options=options):
                code, path, opener, _timers, stdout, stderr = self.run_download_worker(**options)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("failure_type", json.loads(stderr))
                self.assertLessEqual(opener.open.call_count, 1)
                self.assertLessEqual(path.stat().st_size if path.exists() else 0, options.get("declared", 4))

    def test_supervised_cache_acquisition_handles_cancellation_timeout_and_concurrent_winners(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        archive = path.read_bytes()
        observation = self.download_observation("flower")
        for scenario in ("cancel", "cancel_and_cleanup", "timeout", "spawn", "stderr", "bad_metadata",
                         "concurrent_valid", "concurrent_invalid"):
            with self.subTest(scenario=scenario):
                path.unlink(missing_ok=True)
                before = set(self.cache.glob("acquire-*"))
                children = []
                primary = KeyboardInterrupt("operator cancellation")

                class Child:
                    returncode = None
                    calls = 0
                    kills = 0
                    pid = 12345

                    def __init__(self, argv, **_kwargs):
                        if scenario == "spawn":
                            raise OSError("failed spawn")
                        self.argv = argv
                        children.append(self)
                        os.write(int(argv[-4]), archive[:17] if scenario in (
                            "cancel", "cancel_and_cleanup", "timeout") else archive)
                        if scenario.startswith("concurrent"):
                            path.write_bytes(archive if scenario == "concurrent_valid" else b"foreign")
                            path.chmod(0o600)

                    def communicate(self, timeout):
                        self.calls += 1
                        if self.calls == 1:
                            if scenario in ("cancel", "cancel_and_cleanup"):
                                raise primary
                            if scenario == "timeout":
                                raise subprocess.TimeoutExpired(self.argv, timeout, output=b"prefix")
                            self.returncode = 0
                        return (b"prefix" if self.kills else b"{}" if scenario == "bad_metadata"
                                else observation, b"diagnostic" if scenario == "stderr" else b"")

                    def poll(self):
                        return self.returncode

                    def kill(self):
                        self.kills += 1

                    def wait(self, timeout):
                        if scenario == "cancel_and_cleanup":
                            raise OSError("owned child wait failed")
                        if self.kills:
                            self.returncode = -9
                        return self.returncode

                with mock.patch.object(self.recipe.subprocess, "Popen", Child):
                    if scenario == "concurrent_valid":
                        self.prepare(name=scenario)
                    else:
                        with self.assertRaises(BaseException) as failure:
                            self.prepare(name=scenario)
                        if scenario in ("cancel", "cancel_and_cleanup"):
                            self.assertIs(failure.exception, primary)
                attempt, = set(self.cache.glob("acquire-*")) - before
                receipt = json.loads((attempt / "acquisition.json").read_bytes())
                self.assertEqual(receipt["cache_promoted_or_verified_winner"],
                                 scenario == "concurrent_valid")
                self.assertTrue((self.workspace / scenario / ("expected.json" if
                                scenario == "concurrent_valid" else "failure.json")).is_file())
                if scenario in ("cancel", "timeout"):
                    self.assertEqual(children[0].kills, 1)
                    self.assertEqual(receipt["returncode"], -9)
                    self.assertEqual((attempt / "stdout").read_bytes(), b"prefix")
                if scenario == "concurrent_invalid":
                    self.assertEqual(path.read_bytes(), b"foreign")
                if scenario == "cancel_and_cleanup":
                    self.assertIs(receipt.get("child_cleanup_verified"), False)
                    self.assertTrue(any("cleanup unverified" in note
                                        for note in receipt.get("secondary_errors", [])))
                path.unlink(missing_ok=True)
                path.write_bytes(archive)
                path.chmod(0o600)

    def test_aggregate_deadline_blocks_new_child_and_cancellation_keeps_identity_if_receipts_fail(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        path.unlink()
        with mock.patch("time.monotonic", return_value=20):
            with self.assertRaisesRegex(TimeoutError, "Aggregate"):
                self.recipe._cached_asset(self.cache, self.archives["flower"], {}, 10)
        self.recipe.subprocess.Popen.assert_not_called()
        primary = KeyboardInterrupt("exact cancellation before spawn")
        with mock.patch.object(self.recipe.subprocess, "Popen", side_effect=primary), \
                mock.patch.object(self.recipe, "_asset_receipt", side_effect=OSError("disk")):
            with self.assertRaises(KeyboardInterrupt) as failure:
                self.prepare()
        self.assertIs(failure.exception, primary)
        self.assertTrue(any("receipt failed" in note for note in getattr(primary, "__notes__")))

    def test_supervisor_terminates_and_reaps_an_actual_owned_stalled_python_fixture(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        path.unlink()
        children = []

        def stalled_child(_argv, **kwargs):
            child = self.real_popen([sys.executable, "-I", "-B", "-c",
                "import time; print('owned stalled I/O fixture',flush=True); time.sleep(30)"], **kwargs)
            children.append(child)
            return child

        started = time.monotonic()
        with mock.patch.object(self.recipe.subprocess, "Popen", side_effect=stalled_child):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.recipe._cached_asset(self.cache, self.archives["flower"], {}, started + .3)
        self.assertLess(time.monotonic() - started, 5)
        self.assertLess(children[0].returncode, 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)
        attempt, = self.cache.glob("acquire-*")
        self.assertEqual((attempt / "stdout").read_bytes(), b"owned stalled I/O fixture\n")

    def test_cache_foreign_uid_and_descriptor_drift_fail_without_success(self):
        path = self.cache / (self.archives["flower"]["sha256"] + ".tgz")
        info = path.stat()
        fields = {key: getattr(info, key) for key in (
            "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink", "st_size",
            "st_mtime_ns", "st_ctime_ns")}
        with mock.patch.object(os, "fstat", return_value=SimpleNamespace(
                **{**fields, "st_uid": os.getuid() + 1})):
            with self.assertRaisesRegex(ValueError, "ownership"):
                self.prepare(name="foreign-cache")
        real_fstat, reads = os.fstat, []

        def changed_archive(descriptor):
            actual = real_fstat(descriptor)
            if (actual.st_dev, actual.st_ino) == (info.st_dev, info.st_ino):
                reads.append(descriptor)
                if len(reads) > 1:
                    return SimpleNamespace(**{**fields, "st_mtime_ns": fields["st_mtime_ns"] + 1})
            return actual

        with mock.patch.object(os, "fstat", side_effect=changed_archive):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                self.prepare(name="changed-cache")



    def test_prepare_has_only_role_inputs_and_preserves_source(self):
        """The source tree stays intact while exact files enter a private context."""
        before = {str(p.relative_to(self.source)): p.read_bytes()
                  for p in self.source.rglob("*") if p.is_file()}
        receipt = self.prepare()
        expected = json.loads(receipt.read_bytes())
        paths = set(expected["files"])
        self.assertIn("src/publisher.py", paths)
        license_text = (ROOT / "LICENSE").read_bytes()
        self.assertEqual((receipt.parent / "context/src/notices/Continuum-MIT.txt").read_bytes(),
                         license_text)
        self.assertEqual(expected["recipe_inputs"]["LICENSE"],
                         hashlib.sha256(license_text).hexdigest())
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
        self.assertEqual(subscriber["files"]["src/notices/Continuum-MIT.txt"]["sha256"],
                         expected["recipe_inputs"]["LICENSE"])
        self.assertFalse(any(path.endswith(".JPEG") for path in subscriber["files"]))

    def test_missing_changed_and_symlink_inputs_fail_without_valid_expected_receipt(self):
        """Input failure retains diagnostics and cannot publish valid build intent."""
        for mode in ("missing_photo", "wheel", "model", "symlink"):
            with self.subTest(mode=mode):
                target = self.workspace / mode
                if mode == "missing_photo":
                    file = self.source / "assets/inputs.json"
                elif mode == "wheel":
                    file = next(self.wheels.iterdir())
                else:
                    file = self.cache / (self.archives["model"]["sha256"] + ".tgz")
                saved = file.read_bytes()
                file.unlink()
                if mode == "symlink":
                    other = self.workspace / "external"
                    other.write_bytes(saved)
                    file.symlink_to(other)
                elif mode == "missing_photo":
                    changed = json.loads(saved)
                    changed["photos"]["images"][0]["member"] = "flower_photos/daisy/00.jpg"
                    file.write_text(json.dumps(changed))
                else:
                    file.write_bytes(b"changed")
                try:
                    with self.assertRaises((ValueError, OSError)):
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
                    mock.patch.object(oci_build, "_admit_builder", return_value={
                        "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
                    }) as admission,
                    mock.patch.object(oci_build, "_invoke") as invoke,
                    self.assertRaises(oci_build.BuildFailure) as raised,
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
                    mock.patch.object(oci_build, "_admit_builder", return_value={
                        "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
                    }),
                    mock.patch.object(oci_build, "_invoke", side_effect=invocation) as invoke,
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
        with mock.patch.object(oci_build, "_admit_builder", return_value={
            "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
        }), mock.patch.object(oci_build, "_invoke", side_effect=cancellation), (
            mock.patch.object(oci_build, "_publish", side_effect=OSError("receipt disk failed"))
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
        with mock.patch.object(oci_build.subprocess, "Popen", return_value=child), (
            mock.patch.object(oci_build.time, "monotonic", side_effect=[0, cancellation])
        ), self.assertRaises(KeyboardInterrupt) as raised:
            oci_build._invoke(["/private/buildctl"], output, 1)
        self.assertIs(raised.exception, cancellation)
        self.assertTrue(any("termination failed" in note
                            for note in getattr(cancellation, "__notes__", [])))

    def test_oci_hashes_raw_layers_diff_ids_and_separates_attestation(self):
        """Attestation manifests are authenticated metadata, never the runnable image."""
        archive = self.workspace / "image.tar"
        leaf, config, diff_id = oci_archive(archive, attestation=True)
        result = oci_build.verify_oci_archive(archive)
        self.assertEqual(result["manifest_digest"], leaf)
        self.assertEqual(result["config_digest"], config)
        self.assertEqual(result["layers"][0]["verified_diff_id"], diff_id)
        self.assertEqual(len(result["attestations"]), 1)
        for change in ({"wrong_diff": True}, {"corrupt_layer": True}):
            oci_archive(archive, **change)
            with self.assertRaises(ValueError):
                oci_build.verify_oci_archive(archive)
        oci_archive(archive)
        with self.assertRaisesRegex(ValueError, "budget"):
            oci_build.verify_oci_archive(archive, max_expanded_bytes=32)
        for limit in (True, 0, -1, 1.5, 3 * 1024**3 + 1):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                oci_build.verify_oci_archive(archive, max_expanded_bytes=limit)

    def test_oci_index_media_type_can_be_absent_only_in_known_index_contexts(self):
        """The layout envelope and an explicitly typed nested index allow omission."""
        archive = self.workspace / "optional-index.tar"
        leaf, config, diff_id = oci_archive(archive, attestation=True)
        baseline = oci_build.verify_oci_archive(archive)
        for options in ({"omit_index_media_type": True},
                        {"nested": True, "omit_nested_media_type": True},
                        {"nested": True, "omit_index_media_type": True,
                         "omit_nested_media_type": True}):
            with self.subTest(options=options):
                oci_archive(archive, attestation=True, **options)
                result = oci_build.verify_oci_archive(archive)
                self.assertEqual(result["manifest_digest"], leaf)
                self.assertEqual(result["config_digest"], config)
                self.assertEqual(result["layers"][0]["verified_diff_id"], diff_id)
                self.assertEqual({key: value for key, value in result.items()
                                  if key != "index_digest"},
                                 {key: value for key, value in baseline.items()
                                  if key != "index_digest"})

    def test_oci_explicit_invalid_index_types_and_missing_descriptor_type_reject(self):
        """Explicit values remain mandatory exact MIME strings at either level."""
        archive = self.workspace / "invalid-index.tar"
        for value in (None, "", 0, False, [], {},
                      "application/vnd.oci.image.manifest.v1+json"):
            for options in ({"index_media_type": value},
                            {"nested": True, "nested_media_type": value}):
                with self.subTest(options=options):
                    oci_archive(archive, **options)
                    with self.assertRaises(ValueError):
                        oci_build.verify_oci_archive(archive)
        oci_archive(archive, nested=True, omit_descriptor_media_type=True,
                    omit_nested_media_type=True)
        with self.assertRaises(KeyError):
            oci_build.verify_oci_archive(archive)
        for options in ({"wrong_diff": True}, {"corrupt_layer": True}):
            oci_archive(archive, nested=True, omit_index_media_type=True,
                        omit_nested_media_type=True, **options)
            with self.assertRaises(ValueError):
                oci_build.verify_oci_archive(archive)
    def test_build_invocation_is_fixed_and_failure_keeps_logs_and_partial_output(self):
        """Only a supplied admitted client/socket may receive the fixed OCI build request."""
        prepared = self.prepare()
        admitted = {"client": "/private/buildctl", "address": "unix:///private/buildkit.sock"}
        proof = self.workspace / "builder.json"
        proof.write_text("{}")
        proof_sha = hashlib.sha256(proof.read_bytes()).hexdigest()

        commands = []

        def invocation(argv, directory, _timeout):
            commands.append((argv, directory))
            self.assertEqual(argv[:3], [admitted["client"], "--addr", admitted["address"]])
            self.assertIn("dockerfile.v0", argv)
            self.assertFalse(any("push" in str(arg) or "registry" in str(arg) for arg in argv))
            self.assertNotIn("--allow", argv)
            (directory / "build.stdout").write_bytes(b"partial build")
            (directory / "build.stderr").write_bytes(b"failure evidence")
            (directory / "image.oci.tar").write_bytes(b"partial OCI")
            raise subprocess.TimeoutExpired(argv, 1)

        with mock.patch.object(oci_build, "_admit_builder", return_value=admitted) as admission, (
            mock.patch.object(oci_build, "_invoke", side_effect=invocation)
        ), self.assertRaises(oci_build.BuildFailure) as raised:
            self.recipe.build(
                "publisher", prepared.parent, hashlib.sha256(prepared.read_bytes()).hexdigest(),
                proof, proof_sha, self.workspace / "build", 1,
            )
        admission.assert_called_once()
        self.assertEqual(len(commands), 1)
        argv, directory = commands[0]
        self.assertEqual(
            argv[argv.index("--output") + 1],
            "type=oci,compression=gzip,rewrite-timestamp=true,dest="
            + str(directory / "image.oci.tar"),
        )
        self.assertIn(
            "build-arg:SOURCE_DATE_EPOCH="
            + str(json.loads(prepared.read_bytes())["producer_git"]["epoch"]), argv,
        )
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
        with mock.patch.object(oci_build, "_invoke") as invoke, (
            self.assertRaises(oci_build.BuildFailure)
        ):
            self.recipe.build(
                "publisher", prepared.parent, hashlib.sha256(prepared.read_bytes()).hexdigest(),
                proof, hashlib.sha256(proof.read_bytes()).hexdigest(), self.workspace / "build", 1,
            )
        invoke.assert_not_called()

    def test_observed_build_keeps_distinct_identity_and_open_qualification_gates(self):
        """A mocked builder can produce verified fixture bytes but no runtime qualification."""
        prepared = self.prepare()
        raw = prepared.read_bytes()
        expected = json.loads(raw)
        expected_sha = hashlib.sha256(raw).hexdigest()
        proof = self.workspace / "builder.json"
        proof.write_text("{}")

        def invocation(_argv, directory, _timeout):
            oci_archive(directory / "image.oci.tar", attestation=True)
            (directory / "buildkit-metadata.json").write_text("{}")
            (directory / "build.stdout").write_bytes(b"mocked builder stdout")
            (directory / "build.stderr").write_bytes(b"")

        with mock.patch.object(oci_build, "_invoke", side_effect=invocation), (
            mock.patch.object(oci_build, "_admit_builder", return_value={
                "client": "/private/buildctl", "address": "unix:///private/buildkit.sock",
            })
        ), (
            mock.patch.object(oci_build, "verify_oci_archive",
                              wraps=oci_build.verify_oci_archive)
        ) as verification:
            path = self.recipe.build(
                "publisher", prepared.parent, expected_sha,
                proof, hashlib.sha256(proof.read_bytes()).hexdigest(), self.workspace / "build",
            )
        result = json.loads(path.read_bytes())
        verification.assert_called_once_with(path.parent / "image.oci.tar",
                                             max_expanded_bytes=1024**3)
        self.assertEqual(result["kind"], "ContinuumClassificationBuildObservation")
        self.assertIs(type(result["schema_version"]), int)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["role"], "publisher")
        self.assertEqual(result["expected_sha256"], expected_sha)
        self.assertEqual(result["input_set"], expected["input_set"])
        self.assertEqual(result["asset_manifest_sha256"], expected["asset_manifest_sha256"])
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
            "listener_start_ticks": oci_build._start_ticks(os.getpid()),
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
            mock.patch.object(oci_build.socket, "socket") as socket_factory,
        ):
            socket_factory.return_value.__enter__.return_value.getsockopt.return_value = (
                struct.pack("3i", os.getpid(), os.getuid(), os.getgid())
            )
            binding = oci_build._admit_builder(
                file, hashlib.sha256(file.read_bytes()).hexdigest(), output,
            )
            socket_factory.assert_called_once_with(socket.AF_UNIX)
        self.assertEqual(binding["address"], "unix://" + str(address))
        self.assertEqual(Path(binding["client"]).read_bytes(), tool.read_bytes())
        proof["listener_start_ticks"] += 1
        file.write_text(json.dumps(proof))
        with mock.patch.object(Path, "stat", new=observed_stat), self.assertRaises(ValueError):
            oci_build._admit_builder(file, hashlib.sha256(file.read_bytes()).hexdigest(), output)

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
