"""Offline R06 HTTP contracts; native ML stays outside unit tests."""
import base64
from contextlib import nullcontext, redirect_stdout
import hashlib
import http.client
import importlib
import io
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace


class SignalFunctionTests(unittest.TestCase):
    """Exercise wire contracts and real HTTP with an explicit inference double."""

    def setUp(self):
        try:
            self.protocol = importlib.import_module(
                'applications.signal_classification.src.protocol')
            self.function = importlib.import_module(
                'applications.signal_classification.src.knative_function')
        except ModuleNotFoundError:
            self.fail('R06 serving protocol and function are not implemented')
        self.temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tensors = [struct.pack('<1001f', *([index / 32] * 1001)) for index in range(32)]
        self.rows = [{'sample_id': f'tomato:{index + 1}:1', 'dataset_label': int(index >= 16),
                      'tensor_sha256': hashlib.sha256(tensor).hexdigest(),
                      'probability': 0.75, 'predicted_label': 1}
                     for index, tensor in enumerate(self.tensors)]
        document = {'kind': 'R06OfflineReferences', 'model_sha256': '1' * 64,
                    'recipe_sha256': self.protocol.RECIPE_SHA256, 'fixture': self.rows}
        self.reference = self.root / 'completion.json'
        self.reference.write_bytes(json.dumps(document).encode())
        self.digest = hashlib.sha256(self.reference.read_bytes()).hexdigest()
        self.fixture = self.protocol.load_fixture(self.reference, self.digest)

    def request(self, index=0):
        """Build one byte-verified request with its own invocation identity."""
        return self.protocol.encode_request(f'invocation-{index}', self.rows[index]['sample_id'],
                                            self.tensors[index], self.fixture)

    def test_all_32_tensor_requests_and_actual_float32_response_roundtrip(self):
        """Unique request identity survives without replacing scores with references."""
        for index in range(32):
            request = self.protocol.decode_request(self.request(index), self.fixture)
            result = self.protocol.prediction(request.identity, 0.375, 123)
            actual = self.protocol.decode_response(self.protocol.encode_response(result),
                                                   request, self.fixture)
            self.assertEqual(actual.identity.request_id, f'invocation-{index}')
            self.assertEqual(actual.probability_f32le, struct.pack('<f', 0.375).hex())
            self.assertEqual(actual.probability, 0.375)
            self.assertEqual(actual.predicted_label, 0)
        tie = self.protocol.prediction(request.identity, 0.5, 0)
        self.assertEqual(tie.predicted_label, 1)

    def test_bad_json_base64_shape_hash_ids_and_model_are_rejected(self):
        """Malformed wire data never reaches inference."""
        good = json.loads(self.request())
        changes = [{'schema_version': True}, {'sample_id': 'tomato:9999:1'},
                   {'request_id': ''}, {'model_sha256': '2' * 64},
                   {'tensor_sha256': '0' * 64}, {'tensor_base64': '!'},
                   {'tensor_base64': base64.b64encode(b'wrong').decode()}, {'extra': 1}]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(self.protocol.ProtocolError):
                self.protocol.decode_request(json.dumps(dict(good, **change)).encode(),
                                             self.fixture)
        for raw in (b'{"x":1,"x":2}', b'{"x":NaN}', b'[]', b'\xff', b'x' * 8193):
            with self.assertRaises(self.protocol.ProtocolError):
                self.protocol.decode_request(raw, self.fixture)
        with self.assertRaises(self.protocol.ProtocolError):
            self.protocol.load_fixture(self.reference, '0' * 64)
        self.reference.write_bytes(json.dumps(dict(json.loads(self.reference.read_bytes()),
                                                    fixture=self.rows[:-1])).encode())
        with self.assertRaises(self.protocol.ProtocolError):
            self.protocol.load_fixture(self.reference,
                                       hashlib.sha256(self.reference.read_bytes()).hexdigest())

    def test_response_rejects_identity_bytes_class_and_tolerance_drift(self):
        """The client checks actual scores against the frozen numerical rule."""
        request = self.protocol.decode_request(self.request(), self.fixture)
        result = self.protocol.prediction(request.identity, 0.75, 1)
        self.protocol.compare_reference(result, self.rows[0])
        near = self.protocol.prediction(request.identity, 0.750001, 1)
        self.protocol.compare_reference(near, self.rows[0])
        with self.assertRaises(self.protocol.ProtocolError):
            self.protocol.compare_reference(self.protocol.prediction(request.identity, 0.751, 1),
                                             self.rows[0])
        document = json.loads(self.protocol.encode_response(result))
        for change in ({'request_id': 'other'}, {'probability_f32le': '00000000'},
                       {'predicted_label': 0}, {'service_duration_ns': True}):
            with self.assertRaises(self.protocol.ProtocolError):
                self.protocol.decode_response(json.dumps(dict(document, **change)).encode(),
                                               request, self.fixture)

    def server(self, scorer):
        """Run an already initialized explicit scorer behind real local HTTP."""
        server = self.function.make_server(('127.0.0.1', 0), scorer, self.fixture)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_http_readiness_and_actual_scorer_with_fixed_failures(self):
        """Bad requests do not call the scorer, and inference failure is not success."""
        scorer = Mock()
        scorer.classify.side_effect = lambda req: self.protocol.prediction(req.identity, 0.375, 0)
        server = self.server(scorer)
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        connection.request('GET', '/healthz')
        response = connection.getresponse()
        self.assertEqual((response.status, response.read()), (200, b'{"ready":true}'))
        for index in range(32):
            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            connection.request('POST', '/classify', self.request(index),
                               {'Content-Type': 'application/json'})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            request = self.protocol.decode_request(self.request(index), self.fixture)
            actual = self.protocol.decode_response(response.read(), request, self.fixture)
            self.assertEqual(actual.probability, 0.375)
            connection.close()
        self.assertEqual(scorer.classify.call_count, 32)
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        connection.request('POST', '/classify', b'{}', {'Content-Type': 'application/json'})
        response = connection.getresponse()
        self.assertEqual(response.status, 400)
        response.read()
        self.assertEqual(scorer.classify.call_count, 32)
        scorer.classify.side_effect = RuntimeError('private backend detail')
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        connection.request('POST', '/classify', self.request(),
                           {'Content-Type': 'application/json'})
        response = connection.getresponse()
        self.assertEqual((response.status, response.read()),
                         (500, b'{"error":"inference failed"}'))

    def test_http_framing_rejects_duplicates_transfer_encoding_and_truncation(self):
        """HTTP framing failures preserve small non-success responses."""
        scorer = Mock()
        server = self.server(scorer)
        headers = [b'Content-Length: 2\r\nContent-Length: 2',
                   b'Content-Length: 2\r\nTransfer-Encoding: chunked',
                   b'Content-Length: +2', b'Content-Length: 8193', b'Content-Length: 20']
        for header in headers:
            with socket.create_connection(server.server_address, timeout=2) as stream:
                stream.sendall(b'POST /classify HTTP/1.1\r\nHost: localhost\r\n'
                               b'Content-Type: application/json\r\n' + header + b'\r\n\r\n{}')
                stream.shutdown(socket.SHUT_WR)
                self.assertIn(b' 400 ', stream.recv(4096).split(b'\r\n')[0])
        scorer.classify.assert_not_called()

    def test_help_and_rejected_assets_do_not_import_native_or_bind_server(self):
        """Discovery stays lightweight and source rejection precedes native imports."""
        with patch.object(self.function.importlib, 'import_module') as importer:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(self.function.main(['--help']), 0)
            with self.assertRaises((OSError, self.protocol.ProtocolError)):
                self.function.load_classifier(self.root / 'absent', self.reference, '0' * 64,
                                              self.root / 'recipe.json')
            importer.assert_not_called()
        self.assertFalse({'tensorflow', 'numpy'} & set(sys.modules))

    def test_native_settings_precede_imports_and_model_load_checks_frozen_architecture(self):
        """Loading cannot initialize native ML before CPU and determinism settings."""
        recipe_path = (Path(__file__).resolve().parents[2]
                       / 'projects/edgeless-signal/training_recipe.json')
        recipe = json.loads(recipe_path.read_bytes())
        model_path = self.root / 'model.keras'
        model_path.write_bytes(b'explicit native model double')
        document = json.loads(self.reference.read_bytes())
        document['model_sha256'] = hashlib.sha256(model_path.read_bytes()).hexdigest()
        self.reference.write_bytes(json.dumps(document).encode())
        digest = hashlib.sha256(self.reference.read_bytes()).hexdigest()
        layers = []
        for row in recipe['layers']:
            config = {key: value for key, value in row.items() if key != 'class'}
            layer = type(row['class'], (), {})()
            layer.get_config = lambda value=config: value
            layers.append(layer)
        model = SimpleNamespace(input_shape=(None, 1001, 1), output_shape=(None, 1),
                                compute_dtype='float32', layers=layers)
        tensorflow = Mock()
        tensorflow.sysconfig.get_build_info.return_value = {'is_cuda_build': False,
                                                            'is_rocm_build': False}
        tensorflow.test.is_built_with_cuda.return_value = False
        tensorflow.config.list_physical_devices.return_value = []

        def imported(name):
            self.assertEqual({key: os.environ.get(key) for key in self.function.CPU_SETTINGS},
                             self.function.CPU_SETTINGS)
            return tensorflow if name == 'tensorflow' else Mock()

        def loaded(*_args, **kwargs):
            self.assertEqual(kwargs, {'safe_mode': True, 'compile': False})
            tensorflow.config.threading.set_intra_op_parallelism_threads.assert_called_once_with(1)
            tensorflow.config.threading.set_inter_op_parallelism_threads.assert_called_once_with(1)
            tensorflow.keras.utils.set_random_seed.assert_called_once_with(20261107)
            return model

        tensorflow.keras.models.load_model.side_effect = loaded
        with patch.dict(os.environ, {}, clear=True), patch.object(
                self.function.importlib, 'import_module', side_effect=imported):
            classifier, fixture = self.function.load_classifier(
                model_path, self.reference, digest, recipe_path)
            self.assertIs(classifier.model, model)
            self.assertEqual(fixture.model_sha256, document['model_sha256'])
        model.input_shape = (None, 1000, 1)
        with self.assertRaises(self.protocol.ProtocolError):
            self.function._check_model(model, recipe)  # pylint: disable=protected-access

    def test_classifier_evaluates_supplied_tensor_instead_of_reference_probability(self):
        """The native boundary consumes the request and exposes the model's real score."""
        request = self.protocol.decode_request(self.request(), self.fixture)
        # A simple array double avoids importing NumPy in offline discovery.
        class Values:  # pylint: disable=too-few-public-methods
            """One finite float32 model output."""
            shape = (1, 1)
            dtype = 'float32'

            def __getitem__(self, _key):
                return 0.375

        numpy = Mock()
        numpy.asarray.return_value = Values()
        model = Mock()
        tensorflow = Mock()
        tensorflow.device.return_value = nullcontext()
        classifier = self.function.SignalClassifier(model, numpy, tensorflow)
        result = classifier.classify(request)
        numpy.frombuffer.assert_called_once_with(request.tensor, dtype='<f4')
        model.assert_called_once_with(numpy.frombuffer.return_value.reshape.return_value,
                                      training=False)
        tensorflow.device.assert_called_once_with('/CPU:0')
        self.assertEqual(result.probability, 0.375)

    def test_socket_inactivity_is_408_without_inference(self):
        """A stalled body fails while the server's native lifetime is bounded separately."""
        scorer = Mock()
        with patch.object(self.function, 'SOCKET_INACTIVITY_SECONDS', 0.05):
            server = self.server(scorer)
            with socket.create_connection(server.server_address, timeout=2) as stream:
                stream.sendall(b'POST /classify HTTP/1.1\r\nHost: localhost\r\n'
                               b'Content-Type: application/json\r\nContent-Length: 10\r\n\r\n{')
                self.assertIn(b' 408 ', stream.recv(4096).split(b'\r\n')[0])
        scorer.classify.assert_not_called()


if __name__ == '__main__':
    unittest.main()
