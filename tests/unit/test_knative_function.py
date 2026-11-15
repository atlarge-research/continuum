"""Inference adapter tests use explicit dependency stubs and synthetic bytes."""

import dataclasses
from copy import deepcopy
import hashlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from application.image_classification.src import knative_function as function
from application.image_classification.src import knative_protocol as protocol
from tests.unit.test_knative_protocol import fixture, request, result


class Array:
    """Small tensor stub recording the production normalization operations."""

    def __init__(self, values):
        self.values = values

    def __sub__(self, value):
        return Array([item - value for item in self.values])

    def __truediv__(self, value):
        return Array([item / value for item in self.values])


class FakeSocket:
    """Drive the real HTTP handler without binding a network port."""

    def __init__(self, payload):
        self.payload = payload
        self.output = bytearray()
        self.timeout = None

    def makefile(self, *_args):
        """Return bounded synthetic request bytes."""
        return io.BytesIO(self.payload)

    def settimeout(self, timeout):
        """Record the accepted socket timeout."""
        self.timeout = timeout

    def sendall(self, payload):
        """Collect response bytes."""
        self.output.extend(payload)


class KnativeFunctionTests(unittest.TestCase):
    """Startup and inference remain separate from real model qualification."""

    def setUp(self):
        # enterContext registers cleanup even when startup assertions fail.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        self.model = self.root / "model"
        self.labels = self.root / "labels"
        self.model.write_bytes(b"model")
        self.labels.write_text("\n".join("class" + str(i) for i in range(5)) + "\n")
        self.source = dataclasses.replace(fixture(),
                                         model_sha256=hashlib.sha256(b"model").hexdigest(),
                                         labels_sha256=hashlib.sha256(
                                             self.labels.read_bytes()).hexdigest())
        self.engine = mock.Mock()
        self.engine.get_input_details.return_value = [
            {"dtype": "float32", "shape": [1, 224, 224, 3], "index": 0}]
        self.engine.get_output_details.return_value = [
            {"dtype": "float32", "shape": [1, 5], "index": 1}]
        self.engine.get_tensor.return_value = [[0.5, 0.9, 0.9, 0.1, 0.3]]
        self.runtime = SimpleNamespace(Interpreter=mock.Mock(return_value=self.engine))
        self.image = mock.Mock(format="JPEG", size=(2, 2))
        self.image.resize.return_value.convert.return_value = self.image
        self.images = SimpleNamespace(open=mock.Mock(return_value=self.image),
                                      DecompressionBombWarning=RuntimeWarning,
                                      DecompressionBombError=OverflowError)
        self.numpy = SimpleNamespace(float32="float32", asarray=mock.Mock(
            return_value=Array([0, 127.5, 255])), expand_dims=lambda value, axis: value,
            squeeze=lambda values: SimpleNamespace(tolist=lambda: values[0]))
        dependencies = {"ai_edge_litert.interpreter": self.runtime,
                        "PIL.Image": self.images, "numpy": self.numpy}
        patch = mock.patch.object(function.importlib, "import_module",
                                  side_effect=dependencies.__getitem__)
        self.import_module = patch.start()
        self.addCleanup(patch.stop)

    def load(self):
        """Load one classifier through the actual startup path."""
        return function.load_classifier(self.model, self.labels, self.source, num_threads=1)

    def test_per_invocation_engine_exact_preprocessing_and_tie_order(self):
        """Each invocation allocates a distinct interpreter using the verified asset snapshot."""
        engines = [deepcopy(self.engine) for _ in range(3)]
        self.runtime.Interpreter.side_effect = engines
        classifier = self.load()
        self.model.write_bytes(b"changed after verified startup")
        self.labels.write_text("changed after verified startup")
        first = classifier.classify(request())
        classifier.classify(request())
        self.assertEqual(self.runtime.Interpreter.call_count, 3)
        for engine in engines:
            engine.allocate_tensors.assert_called_once()
        engines[0].invoke.assert_not_called()
        for engine in engines[1:]:
            engine.invoke.assert_called_once()
            self.assertEqual(engine.set_tensor.call_args.args[1].values, [-1, 0, 1])
        self.assertTrue(all(call.kwargs == {"model_content": b"model", "num_threads": 1}
                            for call in self.runtime.Interpreter.call_args_list))
        self.image.resize.assert_called_with((224, 224))
        self.image.resize.return_value.convert.assert_called_with(mode="RGB")
        self.assertEqual([p.class_index for p in first.predictions], [1, 2, 0, 4, 3])
        self.assertEqual(first.predictions[0].label, "class1")
        self.assertGreaterEqual(first.service_duration_ns, 0)

    def test_http_duration_includes_each_new_interpreter_setup_but_health_does_not_invoke(self):
        """Two real handler calls time constructor/allocation/inference independently."""
        clock = [0]
        engines = [deepcopy(self.engine) for _ in range(3)]

        def elapsed(amount):
            clock[0] += amount

        for engine in engines:
            engine.allocate_tensors.side_effect = lambda: elapsed(30)
            engine.invoke.side_effect = lambda: elapsed(40)

        def construct(**_kwargs):
            elapsed(20)
            return engines.pop(0)

        self.runtime.Interpreter.side_effect = construct
        classifier = self.load()
        with mock.patch.object(function, "HTTPServer") as server_class:
            function.make_server(("127.0.0.1", 0), classifier, self.source)
        handler = server_class.call_args.args[1]
        health = FakeSocket(b"GET /healthz HTTP/1.1\r\n\r\n")
        handler(health, ("127.0.0.1", 1), mock.Mock())
        self.assertEqual(self.runtime.Interpreter.call_count, 1)
        payload = protocol.encode_request(request().identity, b"jpeg", self.source)
        raw = (b"POST /classify HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: "
               + str(len(payload)).encode() + b"\r\n\r\n" + payload)
        for _ in range(2):
            sock = FakeSocket(raw)
            with mock.patch.object(function.time, "monotonic_ns", side_effect=lambda: clock[0]):
                handler(sock, ("127.0.0.1", 1), mock.Mock())
            self.assertIn(b"200 OK", sock.output)
            result_row = protocol.decode_response(bytes(sock.output).split(b"\r\n\r\n")[1],
                                                   request(), self.source)
            self.assertEqual(result_row.service_duration_ns, 90)
        self.assertEqual(self.runtime.Interpreter.call_count, 3)
        self.assertFalse(engines)

    def test_asset_failure_precedes_native_import(self):
        """Verify asset failure precedes native import."""
        self.model.write_bytes(b"wrong")
        with self.assertRaises(protocol.ProtocolError):
            self.load()
        self.import_module.assert_not_called()

    def test_label_count_must_match_declared_fixture_before_native_import(self):
        """Equal tensor and file lengths cannot override the selected class contract."""
        source = dataclasses.replace(self.source, class_count=6)
        with self.assertRaises(protocol.ProtocolError):
            function.load_classifier(self.model, self.labels, source, num_threads=1)
        self.import_module.assert_not_called()

    def test_unsupported_tensors_threads_and_cardinality(self):
        """Verify unsupported tensors threads and cardinality."""
        for change in ({"shape": [1, 32, 32, 3]}, {"dtype": "uint8"}):
            with self.subTest(change=change), self.assertRaises(protocol.ProtocolError):
                self.engine.get_input_details.return_value = [dict(
                    {"dtype": "float32", "shape": [1, 224, 224, 3], "index": 0}, **change)]
                self.load()
        self.engine.get_input_details.return_value[0]["dtype"] = "float32"
        self.engine.get_output_details.return_value[0]["shape"] = [1, 6]
        with self.assertRaises(protocol.ProtocolError):
            self.load()
        for count in (0, True, 65):
            with self.assertRaises(protocol.ProtocolError):
                function.load_classifier(self.model, self.labels, self.source, num_threads=count)

    def test_bad_images_and_nonfinite_output(self):
        """Verify bad images and nonfinite output."""
        classifier = self.load()
        for size, kind in (((100000, 100000), "JPEG"), ((2, 2), "PNG")):
            self.image.size, self.image.format = size, kind
            with self.assertRaises(protocol.ProtocolError):
                classifier.classify(request())
        self.image.size, self.image.format = (2, 2), "JPEG"
        self.engine.get_tensor.return_value = [[float("nan"), 0, 0, 0, 0]]
        with self.assertRaises(protocol.ProtocolError):
            classifier.classify(request())

    def test_image_bomb_error_is_a_bounded_request_failure(self):
        """Image decoder bomb errors must fail as invalid input before inference."""
        classifier = self.load()
        self.images.open.side_effect = self.images.DecompressionBombError("large image")
        with self.assertRaises(protocol.ProtocolError):
            classifier.classify(request())
        self.engine.invoke.assert_not_called()
        self.images.open.side_effect = OSError("decode failed")
        with self.assertRaises(protocol.ProtocolError):
            classifier.classify(request())

    def invoke_http(self, raw):
        """Exercise the actual stdlib handler with a bounded fake socket."""
        classifier = mock.Mock()
        classifier.classify.side_effect = result
        with mock.patch.object(function, "HTTPServer") as server_class:
            function.make_server(("127.0.0.1", 0), classifier, fixture())
        handler = server_class.call_args.args[1]
        sock = FakeSocket(raw)
        handler(sock, ("127.0.0.1", 1), mock.Mock())
        self.assertEqual(sock.timeout, 5)
        return bytes(sock.output), classifier

    def test_http_success_health_and_framing(self):
        """Verify http success health and framing."""
        payload = protocol.encode_request(request().identity, b"jpeg", fixture())
        raw = (b"POST /classify HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
               + b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload)
        response, classifier = self.invoke_http(raw)
        self.assertIn(b"200 OK", response)
        parsed = protocol.decode_response(response.split(b"\r\n\r\n")[1], request(), fixture())
        self.assertEqual(parsed.identity, request().identity)
        classifier.classify.assert_called_once()
        response, classifier = self.invoke_http(b"GET /healthz HTTP/1.1\r\n\r\n")
        self.assertIn(b"200 OK", response)
        classifier.classify.assert_not_called()
        for headers in (b"", b"Content-Length: 1\r\nContent-Length: 1\r\n",
                        b"Transfer-Encoding: chunked\r\n", b"Content-Length: 9999999\r\n",
                        b"Content-Length: 2\r\nContent-Type: text/plain\r\n"):
            response, classifier = self.invoke_http(
                b"POST /classify HTTP/1.1\r\n" + headers + b"\r\n{}")
            self.assertNotIn(b"200 OK", response)
            self.assertLess(len(response), 1024)
            classifier.classify.assert_not_called()

    def test_http_wrong_paths_methods_and_internal_failure(self):
        """Reject unsupported requests and suppress internal inference diagnostics."""
        for raw, status in ((b"GET /other HTTP/1.1\r\n\r\n", b"404"),
                            (b"POST /other HTTP/1.1\r\n\r\n", b"404"),
                            (b"PUT /classify HTTP/1.1\r\n\r\n", b"501")):
            response, classifier = self.invoke_http(raw)
            self.assertIn(status, response.split(b"\r\n")[0])
            classifier.classify.assert_not_called()
        payload = protocol.encode_request(request().identity, b"jpeg", fixture())
        classifier = mock.Mock()
        classifier.classify.side_effect = RuntimeError("SECRET diagnostic")
        with mock.patch.object(function, "HTTPServer") as server_class:
            function.make_server(("127.0.0.1", 0), classifier, fixture())
        sock = FakeSocket(b"POST /classify HTTP/1.1\r\nContent-Type: application/json\r\n"
                          + b"Content-Length: " + str(len(payload)).encode()
                          + b"\r\n\r\n" + payload)
        server_class.call_args.args[1](sock, ("127.0.0.1", 1), mock.Mock())
        self.assertIn(b"500", sock.output)
        self.assertNotIn(b"SECRET", sock.output)


if __name__ == "__main__":
    unittest.main()
