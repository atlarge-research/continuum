"""Persistent CPU signal HTTP component; Knative deployment is qualified separately."""
import argparse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import json
import os
from pathlib import Path
import time

if __package__:
    from . import protocol
else:
    import protocol  # pylint: disable=import-error

SOCKET_INACTIVITY_SECONDS = 5
CPU_SETTINGS = {'CUDA_VISIBLE_DEVICES': '-1', 'KERAS_BACKEND': 'tensorflow',
                'TF_DETERMINISTIC_OPS': '1', 'TF_ENABLE_ONEDNN_OPTS': '0',
                'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
                'TF_NUM_INTRAOP_THREADS': '1', 'TF_NUM_INTEROP_THREADS': '1'}


class SignalClassifier:  # pylint: disable=too-few-public-methods
    """One initialized model performs one real forward evaluation per request."""

    def __init__(self, model, numpy, tensorflow):
        self.model = model
        self.numpy = numpy
        self.tensorflow = tensorflow

    def classify(self, request):
        """Use the frozen PCM conversion tensor directly, without fitted preprocessing."""
        started = time.monotonic_ns()
        tensor = self.numpy.frombuffer(request.tensor, dtype='<f4').reshape((1, 1001, 1))
        with self.tensorflow.device('/CPU:0'):
            values = self.numpy.asarray(self.model(tensor, training=False).numpy())
        protocol.require(list(values.shape) == [1, 1] and str(values.dtype) == 'float32',
                         'Unsupported model output shape or dtype')
        return protocol.prediction(request.identity, float(values[0, 0]),
                                   time.monotonic_ns() - started)


def _check_model(model, recipe):
    """Validate standard loaded configuration against the exact frozen recipe."""
    protocol.require(list(model.input_shape) == recipe['input_shape']
                     and list(model.output_shape) == recipe['output_shape']
                     and model.compute_dtype == recipe['dtype']
                     and len(model.layers) == len(recipe['layers']), 'Model shape or dtype differs')
    for layer, expected in zip(model.layers, recipe['layers']):
        config = layer.get_config()
        actual = {'class': type(layer).__name__}
        actual.update({key: list(config[key]) if isinstance(config[key], tuple) else config[key]
                       for key in expected if key != 'class'})
        protocol.require(actual == expected, 'Model architecture differs')


def load_classifier(model_path, reference_path, reference_sha256, recipe_path):
    """Verify assets before native imports; initialize a CPU-only frozen model once."""
    fixture = protocol.load_fixture(reference_path, reference_sha256)
    recipe = protocol.decode_json(protocol.verified_file(
        recipe_path, protocol.RECIPE_SHA256, 65536), 65536)
    protocol.verified_file(model_path, fixture.model_sha256, 64 * 1024**2)
    # These settings must precede either import: TensorFlow itself imports NumPy.
    os.environ.update(CPU_SETTINGS)
    tensorflow = importlib.import_module('tensorflow')
    numpy = importlib.import_module('numpy')
    tensorflow.config.threading.set_intra_op_parallelism_threads(1)
    tensorflow.config.threading.set_inter_op_parallelism_threads(1)
    build = tensorflow.sysconfig.get_build_info()
    protocol.require(not tensorflow.test.is_built_with_cuda()
                     and build.get('is_cuda_build') is False
                     and not build.get('is_rocm_build', False)
                     and not tensorflow.config.list_physical_devices('GPU'),
                     'CPU TensorFlow build and devices required')
    tensorflow.keras.backend.clear_session()
    tensorflow.keras.backend.set_floatx('float32')
    tensorflow.keras.utils.set_random_seed(20261107)
    tensorflow.config.experimental.enable_op_determinism()
    model = tensorflow.keras.models.load_model(model_path, safe_mode=True, compile=False)
    # The native loader consumes a path; reject observed changes before readiness.
    protocol.verified_file(model_path, fixture.model_sha256, 64 * 1024**2)
    _check_model(model, recipe)
    return SignalClassifier(model, numpy, tensorflow), fixture


def make_server(address, classifier, fixture):
    """Bind only an initialized classifier; serialize HTTP inference with HTTPServer."""

    class Handler(BaseHTTPRequestHandler):
        """Fixed endpoints with close-after-response bounded JSON framing."""
        protocol_version = 'HTTP/1.1'

        def setup(self):
            self.request.settimeout(SOCKET_INACTIVITY_SECONDS)
            super().setup()

        def log_message(self, format, *args):  # pylint: disable=redefined-builtin
            """Keep bodies and invocation identifiers out of ambient server logs."""

        def _reply(self, status, payload):
            self.close_connection = True  # pylint: disable=attribute-defined-outside-init
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(payload)

        def send_error(self, code, message=None, explain=None):
            """Bound standard-library method and request-line failures too."""
            self._reply(code, b'{"error":"unsupported HTTP request"}')

        def do_GET(self):  # pylint: disable=invalid-name
            """A reachable health endpoint follows successful model initialization."""
            self._reply(200 if self.path == '/healthz' else 404,
                        b'{"ready":true}' if self.path == '/healthz' else b'{"error":"path"}')

        def do_POST(self):  # pylint: disable=invalid-name
            """Reject invalid framing and data before actual inference."""
            if self.path != '/classify':
                self._reply(404, b'{"error":"path"}')
                return
            try:
                lengths = self.headers.get_all('Content-Length', [])
                types = self.headers.get_all('Content-Type', [])
                protocol.require(not self.headers.get_all('Transfer-Encoding')
                                 and len(lengths) == 1 and lengths[0].isascii()
                                 and lengths[0].isdigit() and len(lengths[0]) <= 10
                                 and types == ['application/json'], 'Invalid HTTP framing')
                length = int(lengths[0])
                protocol.require(0 < length <= protocol.MAX_REQUEST_BYTES, 'Request byte limit')
                payload = self.rfile.read(length)
                protocol.require(len(payload) == length, 'Truncated request')
                request = protocol.decode_request(payload, fixture)
            except TimeoutError:
                self._reply(408, b'{"error":"request timeout"}')
                return
            except protocol.ProtocolError:
                self._reply(400, b'{"error":"invalid signal request"}')
                return
            try:
                started = time.monotonic_ns()
                result = classifier.classify(request)
                result = replace(result, service_duration_ns=time.monotonic_ns() - started)
                encoded = protocol.encode_response(result)
                protocol.decode_response(encoded, request, fixture)
            except Exception:  # Ordinary inference failures fail closed; cancellation propagates.
                self._reply(500, b'{"error":"inference failed"}')
                return
            self._reply(200, encoded)

    return HTTPServer(address, Handler)


def main(argv=None):
    """Start a component with explicit pinned assets; discovery imports no native ML."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--references', type=Path, required=True)
    parser.add_argument('--references-sha256', required=True)
    parser.add_argument('--recipe', type=Path, required=True)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=None)
    try:
        args = parser.parse_args(argv)
    except SystemExit as result:
        return int(result.code)
    port = int(os.environ.get('PORT', '8080')) if args.port is None else args.port
    protocol.require(0 <= port <= 65535, 'Invalid port')
    classifier, fixture = load_classifier(args.model, args.references, args.references_sha256,
                                         args.recipe)
    with make_server((args.host, port), classifier, fixture) as server:
        print(json.dumps({'ready': True, 'port': server.server_address[1],
                          'model_sha256': fixture.model_sha256,
                          'reference_sha256': fixture.reference_sha256}), flush=True)
        server.serve_forever()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
