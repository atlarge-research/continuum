"""Synthetic signal image contexts and existing private-build interfaces, without builds."""
# The standalone recipe exposes its small internal boundary for offline regression tests.
# pylint: disable=protected-access
from contextlib import redirect_stdout
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch

from applications.signal_classification.src import build_image as recipe
from infrastructure import oci_image_build as oci_build
from tests.unit.test_classification_image_inputs import oci_archive

ROOT = Path(__file__).resolve().parents[2]
REAL_SOURCE = ROOT / 'applications/signal_classification/src'


def record(path):
    """Bind small synthetic input bytes exactly like the real metadata recipe."""
    data = path.read_bytes()
    return {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


class SignalImageBuildTests(unittest.TestCase):
    """Use tiny declared fixtures, never the real acquired model or wheels."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir(mode=0o700)
        self.source = self.repo / 'source'
        self.source.mkdir(mode=0o700)
        self.wheels = self.root / 'wheels'
        self.wheels.mkdir(mode=0o700)
        self.model = self.root / 'model.keras'
        self.model.write_bytes(b'fixture model bytes, not executable')
        self.references = self.root / 'completion.json'
        self.tensor_path = self.root / 'fixture.f32le'
        rows = [{'sample_id': f'tomato:{index + 1}:1', 'dataset_label': int(index >= 16),
                 'tensor_sha256': hashlib.sha256(str(index).encode()).hexdigest()}
                for index in range(32)]
        self.references.write_text(json.dumps({'kind': 'R06OfflineReferences', 'fixture': rows,
            'model_sha256': record(self.model)['sha256'],
            'recipe_sha256': recipe.protocol.RECIPE_SHA256}))
        self.lock = self.root / 'cpu-lock.json'
        self.lock_rows = []
        for index in range(38):
            filename = f'pkg{index}-1.0-py3-none-any.whl'
            wheel = self.wheels / filename
            wheel.write_bytes(f'unexecuted wheel fixture {index}'.encode())
            self.lock_rows.append(dict(record(wheel), distribution=f'pkg{index}', version='1.0',
                                       filename=filename, requires=[]))
        for name in ('protocol.py', 'knative_function.py'):
            shutil.copyfile(REAL_SOURCE / name, self.source / name)
        docker = (REAL_SOURCE / 'Dockerfile').read_text()
        docker = docker.replace('94a5c7b0c46fc103e8f72870ecacf38b59bf5c6112da424c2ad09b7d56c52555',
                                record(self.references)['sha256'])
        (self.source / 'Dockerfile').write_text(docker)
        for relative in ('projects/edgeless-signal/training_recipe.json',
                         'projects/edgeless-signal/NOTICE.md', 'LICENSE'):
            target = self.repo / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        self.manifest = json.loads((REAL_SOURCE / 'image_inputs.json').read_bytes())
        self.manifest['model'] = record(self.model)
        self.manifest['references'] = record(self.references)
        self.update_lock()
        self.manifest['sources'] = {name: record(self.source / name) for name in (
            'Dockerfile', 'protocol.py', 'knative_function.py', 'requirements.txt')}
        self.save_manifest()
        for name, value in (('_SRC', self.source), ('_REPO', self.repo), ('_source_git', lambda: {
                'revision': 'a' * 40, 'epoch': 123, 'full_status': '', 'relevant_status': '',
                'relevant_diff_sha256': 'b' * 64})):
            change = patch.object(recipe, name, value)
            change.start()
            self.addCleanup(change.stop)

    def save_manifest(self):
        """Only the test's temporary source recipe changes."""
        (self.source / 'image_inputs.json').write_text(json.dumps(self.manifest))

    def update_lock(self):
        """Render exact synthetic requirement and lock representations."""
        self.lock.write_text(json.dumps({'kind': 'R06CPUWheelLock', 'complete': True,
            'python': '3.12.16', 'platform': 'linux/amd64', 'wheels': self.lock_rows}))
        requirements = ''.join(row['distribution'] + '==' + row['version'] + ' --hash=sha256:'
                               + row['sha256'] + '\n' for row in self.lock_rows)
        (self.source / 'requirements.txt').write_text(requirements)
        self.manifest['cpu_lock'] = dict(record(self.lock), wheels=len(self.lock_rows),
                                         wheel_bytes=sum(row['bytes'] for row in self.lock_rows))

    def prepare(self, name='prepared'):
        """Invoke only preparation and return the private expected-receipt path."""
        return recipe.prepare(self.model, self.references, self.lock, self.wheels, self.root / name)

    def test_all_38_wheels_context_identities_notices_and_normalized_files(self):
        """Preparation consumes acquired bytes only and preserves every required attribution."""
        with patch.object(recipe.subprocess, 'Popen', side_effect=AssertionError('no effects')):
            expected_path = self.prepare()
        expected = json.loads(expected_path.read_bytes())
        self.assertEqual(expected['kind'], 'R06SignalBuildInputs')
        self.assertEqual(expected['role'], 'function')
        wheels = [name for name in expected['files'] if name.startswith('wheels/')]
        self.assertEqual(len(wheels), 38)
        self.assertFalse(expected['distribution']['publication_authorized'])
        self.assertIsNone(expected['consumer_git'])
        self.assertIn('src/notices/R06-NOTICE.md', expected['files'])
        self.assertIn('src/notices/Continuum-MIT.txt', expected['files'])
        for name, wanted in expected['files'].items():
            path = expected_path.parent / 'context' / name
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), wanted['sha256'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(path.stat().st_mtime, 123)

    def test_changed_model_reference_lock_wheel_source_or_notice_preserves_failure(self):
        """Mismatches never fall back to downloads or overwrite existing allocations."""
        targets = [self.model, self.references, self.lock,
                   self.wheels / self.lock_rows[0]['filename'], self.source / 'protocol.py',
                   self.repo / 'projects/edgeless-signal/NOTICE.md']
        for index, target in enumerate(targets):
            before = target.read_bytes()
            target.write_bytes(before + b'changed')
            try:
                with self.subTest(target=target), self.assertRaises(ValueError):
                    self.prepare(f'failed-{index}')
                failure = json.loads((self.root / f'failed-{index}/failure.json').read_bytes())
                self.assertEqual(failure['stage'], 'prepare')
            finally:
                target.write_bytes(before)
        self.prepare()
        with self.assertRaises(FileExistsError):
            self.prepare()

    def test_base_missing_notice_and_requirements_mismatch_are_rejected(self):
        """Recipe structure does not silently drop a required notice or dependency pin."""
        original = copy.deepcopy(self.manifest)
        changes = ('base', 'notices', 'notice-path', 'requirements', 'escaped-from')
        for index, change in enumerate(changes):
            self.manifest = copy.deepcopy(original)
            if change == 'base':
                self.manifest['base']['reference'] = 'python:latest'
            elif change == 'notices':
                self.manifest['notices'].pop()
            elif change == 'notice-path':
                self.manifest['notices'][0]['context'] = 'src/model.keras'
            elif change == 'requirements':
                (self.source / 'requirements.txt').write_text('different')
                self.manifest['sources']['requirements.txt'] = record(
                    self.source / 'requirements.txt')
            else:
                docker = self.source / 'Dockerfile'
                docker.write_text(docker.read_text() + '\nFRO\\\nM scratch\n')
                self.manifest['sources']['Dockerfile'] = record(docker)
            self.save_manifest()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.prepare(f'bad-recipe-{index}')

    def test_lock_closure_count_total_and_single_file_limits_precede_wheel_reads(self):
        """Large limits use declared metadata rather than giant unit-test payloads."""
        original = copy.deepcopy(self.lock_rows)
        for index, change in enumerate(('requires', 'count', 'total', 'single')):
            self.lock_rows = copy.deepcopy(original)
            if change == 'requires':
                self.lock_rows[0]['requires'] = ['missing-distribution']
            elif change == 'count':
                self.lock_rows = self.lock_rows[:1] * 49
            elif change == 'total':
                for row in self.lock_rows:
                    row['bytes'] = 32 * 1024**2
            else:
                self.lock_rows[0]['bytes'] = 320 * 1024**2 + 1
            self.update_lock()
            self.manifest['sources']['requirements.txt'] = record(self.source / 'requirements.txt')
            self.save_manifest()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.prepare(f'bad-lock-{index}')

    def test_build_uses_existing_binding_and_export_with_signal_identity_and_limits(self):
        """Only a synthetic OCI export is produced at the mocked existing client boundary."""
        expected = self.prepare()
        output = self.root / 'build'

        def exported(_argv, directory, _timeout):
            (directory / 'buildkit-metadata.json').write_text('{}')
            oci_archive(directory / 'image.oci.tar')

        with (
            patch.object(oci_build, '_admit_builder', return_value={
                'client': '/private/buildctl', 'address': 'unix:///private/socket',
            }) as binding,
            patch.object(oci_build, '_invoke', side_effect=exported) as invoke,
            patch.object(recipe, '_snapshot', wraps=recipe._snapshot) as snapshot,
            patch.object(oci_build, 'verify_oci_archive',
                         wraps=oci_build.verify_oci_archive) as verification,
        ):
            result = recipe.build(expected.parent, record(expected)['sha256'],
                                  self.root / 'builder',
                                  'c' * 64, output, 300)
        observed = json.loads(result.read_bytes())
        self.assertEqual(observed['kind'], 'R06SignalBuildObservation')
        self.assertEqual(observed['status'], 'observed')
        self.assertTrue(observed['image']['manifest_digest'].startswith('sha256:'))
        self.assertTrue(all(value is False for value in observed['qualification'].values()))
        snapshot.assert_called_once_with(expected.parent, json.loads(expected.read_bytes()),
                                         output, max_file_bytes=320 * 1024**2)
        verification.assert_called_once_with(output / 'image.oci.tar',
                                             max_expanded_bytes=3 * 1024**3)
        binding.assert_called_once()
        self.assertIn('platform=linux/amd64', invoke.call_args.args[0])
        self.assertIn('attest:provenance=mode=max', invoke.call_args.args[0])

    def test_changed_prepared_bytes_and_cancelled_build_preserve_truthful_receipts(self):
        """Context changes stop before builder effects; cancellation remains primary."""
        expected = self.prepare()
        path = expected.parent / 'context/src/model.keras'
        original = path.read_bytes()
        path.write_bytes(b'changed')
        with patch.object(oci_build, '_admit_builder') as binding, (
                self.assertRaises(oci_build.BuildFailure)):
            recipe.build(expected.parent, record(expected)['sha256'], self.root / 'builder',
                         'c' * 64, self.root / 'failed-build')
        binding.assert_not_called()
        path.write_bytes(original)
        cancellation = KeyboardInterrupt('stop owned build')
        with (
            patch.object(oci_build, '_admit_builder', return_value={'client': 'x', 'address': 'y'}),
            patch.object(oci_build, '_invoke', side_effect=cancellation),
            self.assertRaises(KeyboardInterrupt) as raised,
        ):
            recipe.build(expected.parent, record(expected)['sha256'], self.root / 'builder',
                         'c' * 64, self.root / 'cancelled-build')
        self.assertIs(raised.exception, cancellation)
        observed = json.loads((self.root / 'cancelled-build/observed.json').read_bytes())
        self.assertEqual(observed['status'], 'failed')
        self.assertIn('builder effects remain uncertain', observed['detail'])

    def test_help_does_not_prepare_or_invoke_builder(self):
        """The normal command exposes its interface without native or builder execution."""
        with (
            patch.object(recipe, 'prepare') as prepare,
            patch.object(oci_build, '_invoke') as invoke,
        ):
            with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
                recipe.main(['--help'])
        self.assertEqual(raised.exception.code, 0)
        prepare.assert_not_called()
        invoke.assert_not_called()

    def publisher_inputs(self, name="publisher-prepared"):
        """Bind synthetic 32-tensor inputs to a separate recipe without model or wheel reads."""
        self.assertTrue(hasattr(recipe, "prepare_publisher"), "Publisher image preparation missing")
        tensors = [struct.pack("<1001f", *([index / 32] * 1001)) for index in range(32)]
        self.tensor_path.write_bytes(b"".join(tensors))
        reference = json.loads(self.references.read_bytes())
        for row, tensor in zip(reference["fixture"], tensors):
            row.update(tensor_sha256=hashlib.sha256(tensor).hexdigest(),
                       probability=.75, predicted_label=1)
        self.references.write_text(json.dumps(reference))
        for source in ("knative_publisher.py", "Dockerfile.publisher"):
            shutil.copyfile(REAL_SOURCE / source, self.source / source)
        docker = self.source / "Dockerfile.publisher"
        docker.write_text(docker.read_text().replace(
            "94a5c7b0c46fc103e8f72870ecacf38b59bf5c6112da424c2ad09b7d56c52555",
            record(self.references)["sha256"]))
        manifest = copy.deepcopy(self.manifest)
        for key in ("model", "cpu_lock"):
            del manifest[key]
        manifest.update(role="publisher", tensors=record(self.tensor_path),
                        references=record(self.references), sources={source: record(
                            self.source / source) for source in
                            ("Dockerfile.publisher", "protocol.py", "knative_publisher.py")})
        (self.source / "publisher_inputs.json").write_text(json.dumps(manifest))
        return recipe.prepare_publisher(self.references, self.tensor_path, self.root / name)

    def test_publisher_context_is_separate_and_needs_no_model_or_wheels(self):
        """The old function manifest stays fixed and the publisher contains verified tensors."""
        original = (self.source / "image_inputs.json").read_bytes()
        self.model.unlink()
        shutil.rmtree(self.wheels)
        result = self.publisher_inputs()
        expected = json.loads(result.read_bytes())
        self.assertEqual(expected["role"], "publisher")
        self.assertEqual(set(expected["files"]), {
            "Dockerfile", "src/protocol.py", "src/knative_publisher.py", "src/completion.json",
            "src/fixture.f32le", "src/publisher_inputs.json", "src/notices/R06-NOTICE.md",
            "src/notices/Continuum-MIT.txt"})
        self.assertEqual((self.source / "image_inputs.json").read_bytes(), original)
        self.assertFalse(expected["distribution"]["publication_authorized"])

    def test_changed_publisher_notice_preserves_only_failure_receipt(self):
        """A changed license fails publisher preparation before the context is published."""
        (self.repo / "LICENSE").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Changed pinned input"):
            self.publisher_inputs()
        directory = self.root / "publisher-prepared"
        failure = json.loads((directory / "failure.json").read_bytes())
        self.assertEqual(failure["stage"], "prepare-publisher")
        self.assertFalse((directory / "expected.json").exists())

    def test_publisher_build_role_uses_publisher_recipe_and_rejects_changed_prepared_role(self):
        """Prepared role and exact asset manifest must agree before admitting the builder."""
        expected = self.publisher_inputs()

        def exported(_argv, directory, _timeout):
            (directory / "buildkit-metadata.json").write_text("{}")
            oci_archive(directory / "image.oci.tar")

        with (
            patch.object(oci_build, "_admit_builder", return_value={"client": "x", "address": "y"}),
            patch.object(oci_build, "_invoke", side_effect=exported),
        ):
            observed = recipe.build(expected.parent, record(expected)["sha256"],
                self.root / "admission", "c" * 64, self.root / "publisher-build")
        self.assertEqual(json.loads(observed.read_bytes())["role"], "publisher")
        raw = json.loads(expected.read_bytes())
        for role in ("function", "other"):
            raw["role"] = role
            expected.write_text(json.dumps(raw))
            with self.subTest(role=role), patch.object(oci_build, "_admit_builder") as binding, \
                 self.assertRaises(oci_build.BuildFailure):
                recipe.build(expected.parent, record(expected)["sha256"],
                    self.root / "admission", "c" * 64, self.root / ("bad-" + role))
            binding.assert_not_called()

    def test_publisher_corrupt_tensor_is_rejected_before_a_build(self):
        """A changed fixture remains rejected even when its whole-file metadata is rebound."""
        self.publisher_inputs()
        self.tensor_path.write_bytes(b"x" * (32 * 4004))
        manifest = json.loads((self.source / "publisher_inputs.json").read_bytes())
        manifest["tensors"] = record(self.tensor_path)
        (self.source / "publisher_inputs.json").write_text(json.dumps(manifest))
        with self.assertRaises(ValueError):
            recipe.prepare_publisher(self.references, self.tensor_path, self.root / "bad-tensors")
        failure = json.loads((self.root / "bad-tensors/failure.json").read_bytes())
        self.assertEqual(failure["stage"], "prepare-publisher")


if __name__ == '__main__':
    unittest.main()
