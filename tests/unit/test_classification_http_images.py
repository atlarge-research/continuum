"""Exercise actual HTTP image package paths with small offline asset substitutes."""
# Exercise the existing standalone helper's fixed source and dependency boundaries.
# pylint: disable=protected-access

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from application.image_classification.src import build_image as recipe
from application.image_classification.src import knative_protocol as protocol


class ClassificationHTTPImageTests(unittest.TestCase):
    """Reuse existing acquisition/build boundaries without downloading or building images."""

    def setUp(self):
        # unittest owns this context until test cleanup, including setup failures.
        # pylint: disable-next=consider-using-with
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = (recipe._SRC / "assets/inputs.json").read_bytes()
        self.fixture = protocol.load_fixture(recipe._SRC / "assets/inputs.json")
        self.photo = self.fixture.samples[0]
        self.assets = {"src/classification-inputs.json": self.manifest,
                       self.photo.context_path: b"small offline JPEG substitute",
                       "src/model.tflite": b"small offline model substitute",
                       "src/labels.txt": b"fixture label"}
        self.source_patch = mock.patch.object(recipe, "_source_git", return_value={
            "revision": "a" * 40, "epoch": 1234567890, "full_status": "",
            "relevant_status": "", "relevant_diff_sha256": "b" * 64})
        self.source_patch.start()
        self.acquire = mock.patch.object(recipe, "_asset_inputs", return_value=(
            self.assets, "test-only", hashlib.sha256(self.manifest).hexdigest())).start()
        self.wheels = mock.patch.object(recipe, "_wheel_inputs",
                                        return_value=(("test.whl", b"test wheel"),)).start()
        self.addCleanup(mock.patch.stopall)

    def _prepare(self, role):
        expected_path = recipe.prepare(role, self.root / "unused-wheels", self.root / role)
        return expected_path.parent / "context", json.loads(expected_path.read_text())

    def _help(self, context, component):
        return subprocess.run([sys.executable, "-B", "-m", component, "--help"],
            cwd=context / "src", env={"PATH": os.defpath}, check=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)

    def test_function_packages_actual_protocol_source_and_selected_dependency_lock(self):
        """The prepared package imports without needing native inference dependencies yet."""
        binding = json.loads(self.manifest)["model_labels"]["notice_binding"]
        notices = recipe._model_label_notices(binding)
        self.assets.update(notices)
        context, expected = self._prepare("function")
        prefix = "src/application/image_classification/src/"
        for name in ("knative_protocol.py", "knative_function.py"):
            self.assertEqual((context / (prefix + name)).read_bytes(),
                             (recipe._SRC / name).read_bytes())
        lock = (recipe._SRC / "subscriber/src/requirements.txt").read_bytes()
        self.assertEqual((context / "src/requirements.txt").read_bytes(), lock)
        self.wheels.assert_called_once_with(self.root / "unused-wheels", lock)
        self.acquire.assert_called_once_with("subscriber")
        self.assertIn("src/notices/Continuum-MIT.txt", expected["files"])
        self.assertEqual(set(expected["model_labels_notice_binding"]["files"]), set(notices))
        self.assertFalse(expected["distribution"]["publication_authorized"])
        dockerfile = (context / "Dockerfile").read_text()
        self.assertIn("WORKDIR /function/src", dockerfile)
        self.assertIn("COPY src/ /function/src/", dockerfile)
        self.assertIn('"/function/src/model.tflite"', dockerfile)
        self.assertIn('CMD ["--threads", "1"]', dockerfile)
        self.assertEqual(self._help(context,
            "application.image_classification.src.knative_function").returncode, 0)

    def test_http_publisher_uses_no_dependency_install_and_keeps_fixture_src_prefix(self):
        """The Docker copy layout and image root resolve the recorded fixture paths."""
        context, expected = self._prepare("http_publisher")
        self.assertIn("src/notices/Continuum-MIT.txt", expected["files"])
        self.assertIsNone(expected["model_labels_notice_binding"])
        self.wheels.assert_not_called()
        self.acquire.assert_called_once_with("publisher")
        dockerfile = (context / "Dockerfile").read_text()
        self.assertIn("WORKDIR /function/src", dockerfile)
        self.assertIn("COPY src/ /function/src/", dockerfile)
        self.assertIn('"--images-root", "/function"', dockerfile)
        self.assertNotIn("RUN ", dockerfile)
        self.assertTrue((context / self.photo.context_path).is_file())
        self.assertFalse(any(name.startswith("wheels/") for name in expected["files"]))
        self.assertEqual(expected["distribution"]["photos"],
                         "approved-flower60-attribution-included")
        self.assertEqual(self._help(context,
            "application.image_classification.src.knative_publisher").returncode, 0)

    def test_selected_http_sources_and_lock_participate_in_git_provenance(self):
        """The context cannot silently omit changed shared protocol or dependency inputs."""
        self.source_patch.stop()
        with mock.patch.object(recipe.subprocess, "check_output", side_effect=(
                b"a" * 40, b"1234567890", b"", b"", b"")) as git:
            recipe._source_git("function")
        arguments = git.call_args_list[-1].args[0]
        for path in (recipe._SRC / "knative_function.py", recipe._SRC / "knative_protocol.py",
                     recipe._SRC / "subscriber/src/requirements.txt", recipe._REPO / "LICENSE",
                     recipe._REPO / "docs/applications/image_classification.md"):
            self.assertIn(str(path), arguments)

    def test_unsupported_role_still_fails_before_acquisition(self):
        """Fixed HTTP roles do not admit arbitrary source paths or recipes."""
        with self.assertRaises(ValueError):
            recipe.prepare("../arbitrary", self.root / "unused", self.root / "bad")
        self.acquire.assert_not_called()
        self.wheels.assert_not_called()
