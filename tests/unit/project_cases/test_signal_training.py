"""Offline Stage B contracts. No native ML or acquired training source executes."""
import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
import io
from types import SimpleNamespace
from unittest.mock import Mock, patch


PATH = Path(__file__).resolve().parents[3] / 'projects/edgeless-signal/train.py'
SPEC = importlib.util.spec_from_file_location('r06_training', PATH)
training = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(training)


class SignalTrainingTests(unittest.TestCase):
    """An explicit offline inference double."""
    def test_reference_preserves_exact_float32_identity_and_half_tie(self):
        """Reference preserves exact float32 identity and half tie."""
        rows = [{'sample_id': 'tomato:1:1', 'label': 0},
                {'sample_id': 'tomato:2:1', 'label': 1}]
        result = training.prediction_rows(rows, [0.25, 0.5])
        self.assertEqual([r['predicted_label'] for r in result], [0, 1])
        self.assertEqual(result[1]['probability_f32le'], struct.pack('<f', 0.5).hex())
        for values in ([0.1], [float('nan'), 0.2], [float('inf'), 0.2], [-0.1, 0.2]):
            with self.assertRaises(ValueError):
                training.prediction_rows(rows, values)
        for changed in ([dict(rows[0], label=True)], [dict(rows[0], sample_id='tomato:01:1')],
                        [rows[0], rows[0]]):
            with self.assertRaises(ValueError):
                training.prediction_rows(changed, [0.25] * len(changed))

    def test_training_completion_requires_all_epochs_steps_and_architecture(self):
        """Training completion requires all epochs steps and architecture."""
        recipe = training.recipe()
        description = {'layers': recipe['layers'], 'input_shape': [None, 1001, 1],
                       'output_shape': [None, 1], 'dtype': 'float32', 'optimizer': 'Adam',
                       'loss': 'binary_crossentropy', 'steps': 1000,
                       'history': {'loss': [0.2] * 50, 'binary_accuracy': [0.7] * 50}}
        training.training_complete(description)
        for key, value in [('steps', 999), ('layers', []), ('dtype', 'float64')]:
            with self.assertRaises(ValueError):
                training.training_complete(dict(description, **{key: value}))
        description['history']['loss'] = [0.2] * 49
        with self.assertRaises(ValueError):
            training.training_complete(description)

    def test_comparison_rejects_order_identity_class_and_tolerance_drift(self):
        """Comparison rejects order identity class and tolerance drift."""
        rows = [{'sample_id': 'tomato:1:1', 'label': 0},
                {'sample_id': 'tomato:2:1', 'label': 1}]
        reference = training.prediction_rows(rows, [0.25, 0.75])
        training.compare_predictions(reference, reference)
        for changed in (list(reversed(reference)), reference[:1],
                        training.prediction_rows(rows, [0.26, 0.75]),
                        [dict(reference[0], predicted_label=1), reference[1]]):
            with self.assertRaises(ValueError):
                training.compare_predictions(reference, changed)

    def test_checked_file_rejects_symlink_hash_and_metadata_before_backend(self):
        """Checked file rejects symlink hash and metadata before backend."""
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'data'
            path.write_bytes(b'private')
            path.chmod(0o600)
            self.assertEqual(training.checked_file(path, 32, training.sha(b'private')), b'private')
            with self.assertRaises(ValueError):
                training.checked_file(path, 32, '0' * 64)
            link = Path(root) / 'link'
            link.symlink_to(path)
            with self.assertRaises((ValueError, OSError)):
                training.checked_file(link, 32)

    def test_source_rejection_and_help_never_import_native_or_allocate(self):
        """Source rejection and help never import native or allocate."""
        with tempfile.TemporaryDirectory() as root:
            absent = Path(root) / 'absent'
            with patch.object(training, 'NativeBackend') as backend:
                with self.assertRaises((ValueError, OSError)):
                    training.prepare(absent, absent, absent, absent)
                backend.assert_not_called()
            self.assertFalse(absent.exists())
        before = set(sys.modules)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(training.main(['--help']), 0)
        self.assertFalse({'tensorflow', 'numpy', 'sklearn'} & (set(sys.modules) - before))

    def test_one_fit_uses_only_training_and_rejects_partial_before_export(self):
        """One fit uses only training and rejects partial before export."""
        recipe = training.recipe()
        desc = {'layers': recipe['layers'], 'input_shape': [None, 1001, 1],
                'output_shape': [None, 1], 'dtype': 'float32', 'optimizer': 'Adam',
                'loss': 'binary_crossentropy', 'steps': 1000,
                'history': {'loss': [0.2] * 50, 'binary_accuracy': [0.7] * 50}}
        class Backend:
            """An explicit offline inference double."""
            def __init__(self):
                """An explicit offline inference double."""
                self.calls = []
            def fit(self, inputs):
                """An explicit offline inference double."""
                self.calls.append(('fit', inputs['training']))
                return object()
            def describe(self, _model):
                """An explicit offline inference double."""
                return desc
        backend = Backend()
        with self.assertRaises(ValueError):
            training.fit_once({'source': b'inert', 'training': 'frozen-only-training'}, backend,
                              expected_steps=999)
        self.assertEqual(backend.calls, [('fit', 'frozen-only-training')])

    def test_metadata_is_atomic_and_failed_publication_preserves_partial(self):
        """Metadata is atomic and failed publication preserves partial."""
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            with patch.object(training.os, 'fsync', side_effect=OSError('sync failed')):
                with self.assertRaises(OSError):
                    training.publish(path, 'completion.json', {'status': 'complete'})
            self.assertFalse((path / 'completion.json').exists())
            self.assertTrue((path / '.completion.json.partial').exists())

    def test_full_environment_lock_requires_real_closure_and_module_hashes(self):
        """Full environment lock requires real closure and module hashes."""
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            binary = root / 'python'
            binary.write_bytes(b'qualified-interpreter-fixture')
            binary.chmod(0o600)
            names = ['tensorflow-cpu', 'keras', 'numpy', 'scikit-learn',
                     'scipy', 'h5py', 'ml-dtypes']
            lock = {'kind': 'R06CPUWheelLock', 'complete': True, 'python': '3.12.16',
                'platform': 'linux/amd64', 'wheels': [{'distribution': name, 'version': '1',
                    'filename': name.replace('-', '_') + '-1-py3-none-any.whl',
                    'bytes': 1, 'sha256': 'a' * 64, 'requires': []} for name in names]}
            lock_path = root / 'lock.json'
            lock_path.write_bytes(training.canonical(lock))
            lock_path.chmod(0o600)
            proof = {'kind': 'R06CPUEnvironment', 'schema_version': 1, 'qualified': True,
                'abi_imports_verified': True, 'cpu_only': True, 'review_sha256': 'b' * 64,
                'interpreter': {'path': str(binary), 'prefix': str(root), 'version': [3, 12, 16],
                                'sha256': training.sha(binary.read_bytes())},
                'lock': {'path': str(lock_path), 'sha256': training.sha(lock_path.read_bytes())},
                'modules': {name: {'path': str(binary), 'sha256': training.sha(binary.read_bytes())}
                            for name in training.CORE_MODULES},
                'distributions': {name: '1' for name in names}}
            path = root / 'environment.json'
            path.write_bytes(training.canonical(proof))
            path.chmod(0o600)
            self.assertEqual(training.environment(path)[0], proof)
            proof['qualified'] = False
            path.write_bytes(training.canonical(proof))
            with self.assertRaises(ValueError):
                training.environment(path)
            proof['qualified'] = True
            lock['wheels'][1]['distribution'] = 'replacement'
            proof['distributions']['replacement'] = proof['distributions'].pop('keras')
            lock_path.write_bytes(training.canonical(lock))
            proof['lock']['sha256'] = training.sha(lock_path.read_bytes())
            path.write_bytes(training.canonical(proof))
            with self.assertRaises(ValueError):
                training.environment(path)

    def test_real_training_handoff_with_stub_inference_stays_provisional(self):
        """Real training handoff with stub inference stays provisional."""
        recipe = training.recipe()
        description = {'layers': recipe['layers'], 'input_shape': [None, 1001, 1],
            'output_shape': [None, 1], 'dtype': 'float32', 'optimizer': 'Adam',
            'loss': 'binary_crossentropy', 'steps': 1000,
            'history': {'loss': [0.2] * 50, 'binary_accuracy': [0.7] * 50}}
        fixture = [{'sample_id': 'tomato:' + str(i) + ':1', 'label': i % 2} for i in range(32)]
        validation = [{'sample_id': 'tomato:' + str(1000 + i) + ':1', 'label': i % 2}
                      for i in range(539)]
        inputs = {'source': b'never executed', 'training': {'shape': [1265, 1001, 1]},
            'binding': {'fixture_manifest.json': 'a' * 64},
            'validation': {'shape': [539, 1001, 1]}, 'fixture': {'shape': [32, 1001, 1]},
            'rows': {'fixture': fixture, 'validation': validation}}
        backend = Mock()
        backend.describe.return_value = description
        backend.weights.return_value = [{'shape': [1], 'dtype': 'float32', 'sha256': 'a' * 64}]
        backend.layers.return_value = recipe['layers']
        backend.runtime_facts.return_value = {'offline_test_double': True}
        backend.predict.side_effect = lambda _model, data: [0.25] * data['shape'][0]
        backend.save.side_effect = lambda _model, path: (path.write_bytes(b'inert test artifact'),
                                                       path.chmod(0o600))
        request = {'environment_sha256': 'b' * 64, 'cache': '/unused', 'code': '/unused',
                   'environment': '/unused', 'recipe_sha256': training.RECIPE_SHA}
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            training.publish(root, 'request.json', request)
            proof = {'lock': {'sha256': 'd' * 64}}
            with patch.object(training, 'admitted_job', return_value=(request, inputs, proof)), \
                    patch.object(training, 'NativeBackend') as native:
                record = training.train(root, Path('/unused'), 'c' * 64, backend)
                native.assert_not_called()
                self.assertEqual(record['status'], 'provisional-references-pending')
                self.assertFalse(record['native_outcome_reviewed'])
                self.assertFalse((root / 'completion.json').exists())
                backend.fit.assert_called_once_with({'source': inputs['source'],
                                                     'training': inputs['training']})
                with self.assertRaises(FileExistsError):
                    training.train(root, Path('/unused'), 'c' * 64, backend)
                backend.fit.assert_called_once()
            for slot in (1, 2):
                process = dict(record['process'], pid=record['process']['pid'] + slot,
                               start_ticks=record['process']['start_ticks'] + slot)
                training.publish(root, 'reference-' + str(slot) + '.json', {
                    'model_sha256': record['model_sha256'],
                    'request_sha256': record['request_sha256'],
                    'environment_sha256': record['environment_sha256'],
                    'process': process, 'predictions': record['fixture']})
            with patch.object(training, 'cached_inputs', return_value=inputs), \
                    patch.object(training, 'environment', return_value=(proof, 'b' * 64)):
                complete = training.finalize(root)
            self.assertFalse(complete['native_outcome_reviewed'])
            self.assertFalse(complete['function_image_or_route_qualified'])
            self.assertEqual(complete['fixture_accuracy'], 0.5)

    def test_primary_cancellation_survives_each_independent_finalizer(self):
        """Primary cancellation survives each independent finalizer."""
        primary = KeyboardInterrupt('original')
        one = Mock(side_effect=OSError('one'))
        two = Mock(side_effect=OSError('two'))
        with self.assertRaises(KeyboardInterrupt) as caught:
            training.finish(primary, [one, two])
        self.assertIs(caught.exception, primary)
        one.assert_called_once()
        two.assert_called_once()
        self.assertEqual(len(getattr(primary, '__notes__', [])), 2)

    def test_actual_cli_false_release_precedes_native_import_and_attempt(self):
        """The actual CLI rejects an unreleased job before importing any backend."""
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            training.publish(root, 'request.json', {})
            release = root / 'release.json'
            release.write_bytes(training.canonical({'operation': 'r06-one-fit-and-reference',
                                                    'released': False}))
            release.chmod(0o600)
            with patch.object(training, 'NativeBackend') as native, \
                    redirect_stdout(io.StringIO()), \
                    patch.object(training.sys, 'stderr', io.StringIO()):
                self.assertEqual(training.main([
                    'train', '--job', str(root), '--release', str(release),
                    '--release-sha256', training.sha(release.read_bytes())]), 1)
                native.assert_not_called()
            self.assertFalse((root / 'attempt.json').exists())

    def test_native_resolution_is_rejected_before_any_native_import(self):
        """A shadowed module origin fails before the import function is called."""
        name = 'r06_unqualified_native_fixture'
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            proof = {'interpreter': {'path': str(Path(sys.executable).resolve())},
                     'distributions': {},
                     'modules': {name: {'path': '/expected', 'sha256': 'a' * 64}}}
            runtime = {key: str(root) for key in (
                'HOME', 'TMPDIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'KERAS_HOME')}
            runtime['PYTHONHASHSEED'] = '20261107'
            with patch.object(training, 'CORE_MODULES', (name,)), \
                    patch.object(training.sys, 'version_info', (3, 12, 16)), \
                    patch.object(training.sys, 'flags', SimpleNamespace(
                        ignore_environment=0, no_user_site=1)), \
                    patch.dict(training.os.environ, runtime), \
                    patch.object(training.importlib.util, 'find_spec', return_value=SimpleNamespace(
                        origin='/unapproved')), \
                    patch.object(training.importlib, 'import_module') as load:
                with self.assertRaisesRegex(ValueError, 'Unadmitted native import origin'):
                    training.NativeBackend(proof, root)
                load.assert_not_called()


if __name__ == '__main__':
    unittest.main()
