"""Persistent image HTTP service for later qualified Knative image integration."""
# JSON and tensor contracts deliberately require exact builtin types.
# pylint: disable=unidiomatic-typecheck


import argparse
from dataclasses import replace
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import io
import math
import os
from pathlib import Path
import time
import warnings

from application.image_classification.src import knative_protocol as protocol

MAX_IMAGE_PIXELS = 16777216
SOCKET_TIMEOUT_SECONDS = 5


class ImageClassifier:  # pylint: disable=too-few-public-methods
    """Serialize HTTP invocations, each with its own interpreter and tensor allocation."""

    def __init__(self, *, runtime, numpy, images, model, labels, fixture, num_threads):
        self.runtime = runtime
        self.numpy = numpy
        self.images = images
        self.model = model
        self.labels = labels
        self.fixture = fixture
        self.num_threads = num_threads

    def classify(self, request: protocol.ClassificationRequest) -> protocol.ClassificationResult:
        """Classify verified JPEG bytes with the declared float32 MobileNet preprocessing."""
        started = time.monotonic_ns()
        labels = self.labels.decode("utf-8").splitlines()
        engine = self.runtime.Interpreter(model_content=self.model, num_threads=self.num_threads)
        engine.allocate_tensors()
        inputs, outputs = _tensor_contract(engine, self.numpy, len(labels))
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", self.images.DecompressionBombWarning)
                image = self.images.open(io.BytesIO(request.jpeg))
                try:
                    width, height = image.size
                    protocol.require(image.format == "JPEG" and width > 0 and height > 0
                                      and width * height <= MAX_IMAGE_PIXELS,
                                      "Unsupported image type or dimensions")
                    converted = image.resize((224, 224)).convert(mode="RGB")
                    try:
                        tensor = self.numpy.asarray(converted, dtype=self.numpy.float32)
                    finally:
                        converted.close()
                finally:
                    image.close()
        except (OSError, ValueError, self.images.DecompressionBombWarning,
                self.images.DecompressionBombError) as exc:
            raise protocol.ProtocolError("Invalid bounded JPEG") from exc
        tensor = self.numpy.expand_dims((tensor - 127.5) / 127.5, axis=0)
        engine.set_tensor(inputs["index"], tensor)
        engine.invoke()
        values = self.numpy.squeeze(engine.get_tensor(outputs["index"])).tolist()
        protocol.require(type(values) is list and len(values) == len(labels)
                          and all(type(value) in (int, float) and math.isfinite(value)
                                  and 0 <= value <= 1 for value in values),
                          "Unsupported model output")
        indices = sorted(range(len(values)), key=lambda index: (-values[index], index))[:5]
        predictions = tuple(protocol.Prediction(index, labels[index], float(values[index]))
                            for index in indices)
        return protocol.ClassificationResult(request.identity, self.fixture.model_sha256,
                                             self.fixture.labels_sha256, predictions,
                                             time.monotonic_ns() - started)


def _verified_file(path, expected, limit):
    with Path(path).open("rb") as stream:
        payload = stream.read(limit + 1)
    protocol.require(len(payload) <= limit and hashlib.sha256(payload).hexdigest() == expected,
                      "Model/labels bytes mismatch")
    return payload


def load_classifier(model_path: Path, labels_path: Path, fixture: protocol.FixtureIdentity,
                    *, num_threads: int) -> ImageClassifier:
    """Verify immutable assets and validate the tensor contract without running inference."""
    protocol.require(type(num_threads) is int and 1 <= num_threads <= 64, "Invalid thread count")
    model = _verified_file(model_path, fixture.model_sha256, 32 * 1024 * 1024)
    labels = _verified_file(labels_path, fixture.labels_sha256, 65536)
    decoded_labels = labels.decode("utf-8").splitlines()
    protocol.require(len(decoded_labels) == fixture.class_count
                      and all(0 < len(label) <= 1024 for label in decoded_labels),
                      "Unsupported labels")
    runtime = importlib.import_module("ai_edge_litert.interpreter")
    numpy = importlib.import_module("numpy")
    images = importlib.import_module("PIL.Image")
    # model_content retains the verified bytes across concurrent source-file changes.
    engine = runtime.Interpreter(model_content=model, num_threads=num_threads)
    engine.allocate_tensors()
    _tensor_contract(engine, numpy, fixture.class_count)
    return ImageClassifier(runtime=runtime, numpy=numpy, images=images, model=model, labels=labels,
                           fixture=fixture, num_threads=num_threads)


def _tensor_contract(engine, numpy, class_count):
    """Validate the supported input/output layout for each allocated interpreter."""
    inputs, outputs = engine.get_input_details(), engine.get_output_details()
    protocol.require(len(inputs) == 1 and len(outputs) == 1, "Unsupported tensor count")
    protocol.require(inputs[0]["dtype"] == numpy.float32
                      and list(inputs[0]["shape"]) == [1, 224, 224, 3]
                      and outputs[0]["dtype"] == numpy.float32
                      and list(outputs[0]["shape"]) == [1, class_count],
                      "Unsupported model tensor contract")
    return inputs[0], outputs[0]


def make_server(address: tuple[str, int], classifier: ImageClassifier,
                fixture: protocol.FixtureIdentity) -> HTTPServer:
    """Bind the serialized service only after the caller has loaded its classifier."""

    class Handler(BaseHTTPRequestHandler):
        """Fixed, close-after-response image and health endpoints."""

        protocol_version = "HTTP/1.1"

        def setup(self):
            self.request.settimeout(SOCKET_TIMEOUT_SECONDS)
            super().setup()

        def log_message(self, format, *args):  # pylint: disable=redefined-builtin
            """Keep request bodies and identifiers out of ambient server logs."""

        def _reply(self, status, payload):
            self.close_connection = True  # pylint: disable=attribute-defined-outside-init
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

        def send_error(self, code, message=None, explain=None):
            """Use a fixed small body for stdlib method and framing errors."""
            self._reply(code, b'{"error":"unsupported HTTP request"}')

        def do_GET(self):  # pylint: disable=invalid-name
            """Startup completes before /healthz becomes reachable."""
            self._reply(200 if self.path == "/healthz" else 404,
                        b'{"ready":true}' if self.path == "/healthz" else b'{"error":"path"}')

        def do_POST(self):  # pylint: disable=invalid-name
            """Bound input before decoding and emit only validated structured results."""
            if self.path != "/classify":
                self._reply(404, b'{"error":"path"}')
                return
            try:
                lengths = self.headers.get_all("Content-Length", [])
                types = self.headers.get_all("Content-Type", [])
                protocol.require(not self.headers.get_all("Transfer-Encoding")
                                  and len(lengths) == 1 and lengths[0].isascii()
                                  and lengths[0].isdigit() and len(lengths[0]) <= 10
                                  and types == ["application/json"], "Invalid HTTP framing")
                length = int(lengths[0])
                protocol.require(0 < length <= protocol.MAX_REQUEST_BYTES,
                                  "Request exceeds byte limit")
                payload = self.rfile.read(length)
                protocol.require(len(payload) == length, "Truncated request")
                started = time.monotonic_ns()
                request = protocol.decode_request(payload, fixture)
                result = classifier.classify(request)
                result = replace(result, service_duration_ns=time.monotonic_ns() - started)
                encoded = protocol.encode_response(result)
                protocol.decode_response(encoded, request, fixture)
            except protocol.ProtocolError:
                self._reply(400, b'{"error":"invalid image request"}')
                return
            except TimeoutError:
                self._reply(408, b'{"error":"request timeout"}')
                return
            except Exception:  # Preserve cancellation while bounding ordinary inference errors.
                self._reply(500, b'{"error":"inference failed"}')
                return
            self._reply(200, encoded)

    return HTTPServer(address, Handler)


def main(argv=None) -> int:
    """Start the staged adapter with explicit asset paths and a fixed protocol."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--threads", type=int, required=True)
    args = parser.parse_args(argv)
    port = int(os.environ.get("PORT", "8080"))
    protocol.require(1 <= port <= 65535, "Invalid PORT")
    fixture = protocol.load_fixture(args.manifest)
    classifier = load_classifier(args.model, args.labels, fixture, num_threads=args.threads)
    with make_server(("0.0.0.0", port), classifier, fixture) as server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
