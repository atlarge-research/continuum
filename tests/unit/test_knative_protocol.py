"""Offline image HTTP identity and codec contracts."""

import base64
import dataclasses
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from application.image_classification.src import knative_protocol as protocol


def fixture(jpeg=b"jpeg"):
    """Construct an immutable synthetic fixture without native assets."""
    sample = protocol.Sample("flower_photos/daisy/test.jpg", "src/images/test.JPEG",
                             hashlib.sha256(jpeg).hexdigest(), len(jpeg))
    return protocol.FixtureIdentity("test-input", "a" * 64, "b" * 64, "c" * 64, (sample,), 5)


def request(jpeg=b"jpeg"):
    """Create a validated synthetic request."""
    source = fixture(jpeg)
    identity = protocol.RequestIdentity("run", "endpoint1", 0, source.samples[0].sample_id,
                                        source.input_set, source.manifest_sha256,
                                        source.samples[0].sha256)
    return protocol.decode_request(protocol.encode_request(identity, jpeg, source), source)


def result(req=None):
    """Create a structured synthetic classifier response."""
    req = req or request()
    predictions = tuple(protocol.Prediction(i, "class" + str(i), 1.0 - i / 10)
                        for i in range(5))
    return protocol.ClassificationResult(req.identity, "b" * 64, "c" * 64, predictions, 5)


class KnativeProtocolTests(unittest.TestCase):
    """Every successful response must bind the complete request identity."""

    def test_exact_roundtrip_and_frozen_records(self):
        """Verify exact roundtrip and frozen records."""
        req = request()
        value = result(req)
        self.assertEqual(protocol.decode_response(protocol.encode_response(value), req, fixture()),
                         value)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            req.identity.sequence = 2

    def test_load_exact_tracked_manifest_without_assets(self):
        """Verify load exact tracked manifest without assets."""
        source = protocol.load_fixture(
            Path("application/image_classification/src/assets/inputs.json"))
        self.assertEqual(len(source.samples), 60)
        self.assertEqual(source.class_count, 1001)
        self.assertEqual(source.model_sha256,
                         "a6e60eb9b50ca82aedbe12f1340b3bfbc57d1e771b71d2f98bfed3cd01e339f9")
        self.assertEqual(len(set(s.sample_id for s in source.samples)), 60)

    def test_bad_json_and_request_limits(self):
        """Verify bad json and request limits."""
        payload = protocol.encode_request(request().identity, b"jpeg", fixture())
        for bad in (b'{}', b'{"a":1,"a":2}', b'{"a":NaN}', b'\xff',
                    b"x" * (protocol.MAX_REQUEST_BYTES + 1)):
            with self.subTest(bad=bad[:30]), self.assertRaises(protocol.ProtocolError):
                protocol.decode_request(bad, fixture())
        document = json.loads(payload)
        changes = {"sequence": [True, -1, 1000000], "run_id": ["bad\n", ""],
                   "sample_id": ["unknown"], "input_set": ["other"],
                   "manifest_sha256": ["d" * 64], "input_sha256": ["d" * 64],
                   "image_base64": ["!", base64.b64encode(b"wrong").decode()]}
        for key, values in changes.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(protocol.ProtocolError):
                    protocol.decode_request(json.dumps(dict(document, **{key: value})).encode(),
                                            fixture())
        with self.assertRaises(protocol.ProtocolError):
            protocol.encode_request(request().identity, b"x" * (1048576 + 1), fixture())

    def test_each_response_identity_and_model_binding(self):
        """Verify each response identity and model binding."""
        document = json.loads(protocol.encode_response(result()))
        changes = {"run_id": "other", "publisher_id": "other", "sequence": 1,
                   "sample_id": "other", "input_set": "other", "manifest_sha256": "d" * 64,
                   "input_sha256": "d" * 64, "model_sha256": "d" * 64,
                   "labels_sha256": "d" * 64, "service_duration_ns": True}
        for key, value in changes.items():
            with self.subTest(key=key), self.assertRaises(protocol.ProtocolError):
                protocol.decode_response(json.dumps(dict(document, **{key: value})).encode(),
                                         request(), fixture())

    def test_selected_model_rejects_impossible_prediction_index(self):
        """Correct source hashes cannot admit a class outside the pinned 1001 rows."""
        source = protocol.load_fixture(
            Path("application/image_classification/src/assets/inputs.json"))
        # Replace only sample bytes with an explicit lightweight synthetic input.
        source = dataclasses.replace(source, samples=fixture().samples)
        identity = dataclasses.replace(request().identity, input_set=source.input_set,
                                       manifest_sha256=source.manifest_sha256)
        req = protocol.decode_request(protocol.encode_request(identity, b"jpeg", source), source)
        value = dataclasses.replace(result(req), model_sha256=source.model_sha256,
                                    labels_sha256=source.labels_sha256)
        document = json.loads(protocol.encode_response(value))
        document["predictions"][-1]["class_index"] = 1000
        valid = protocol.decode_response(json.dumps(document).encode(), req, source)
        self.assertEqual(valid.predictions[-1].class_index, 1000)
        for impossible in (1001, 99999):
            document["predictions"][-1]["class_index"] = impossible
            with self.subTest(index=impossible), self.assertRaises(protocol.ProtocolError):
                protocol.decode_response(json.dumps(document).encode(), req, source)

    def test_synthetic_fixture_declares_its_small_class_count(self):
        """The lightweight fixture must enforce its own explicit five-class boundary."""
        document = json.loads(protocol.encode_response(result()))
        document["predictions"][-1]["class_index"] = 5
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_response(json.dumps(document).encode(), request(), fixture())

    def test_invalid_prediction_sets(self):
        """Verify invalid prediction sets."""
        document = json.loads(protocol.encode_response(result()))
        for predictions in ([], document["predictions"] * 2,
                            [document["predictions"][0]] * 5,
                            list(reversed(document["predictions"])),
                            [dict(item, score=float("inf")) for item in document["predictions"]]):
            with self.subTest(predictions=predictions), self.assertRaises(protocol.ProtocolError):
                protocol.decode_response(
                    json.dumps(dict(document, predictions=predictions)).encode(),
                    request(), fixture())

    def test_modified_manifest_and_oversized_response_fail(self):
        """Source changes and oversized response bytes require rejection."""
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "manifest"
            source = Path("application/image_classification/src/assets/inputs.json").read_bytes()
            target.write_bytes(source + b"\n")
            with self.assertRaises(protocol.ProtocolError):
                protocol.load_fixture(target)
        with self.assertRaises(protocol.ProtocolError):
            protocol.decode_response(b"x" * (protocol.MAX_RESPONSE_BYTES + 1), request(), fixture())

    def test_adapter_imports_without_inference_libraries(self):
        """Protocol and entrypoints must import without native inference dependencies."""
        code = ("import sys; from application.image_classification.src import "
                "knative_protocol, knative_function, knative_publisher; "
                "assert not any(k == 'numpy' or k.startswith(('PIL', 'ai_edge_litert')) "
                "for k in sys.modules)")
        child = subprocess.run([sys.executable, "-c", code], capture_output=True,
                               text=True, timeout=5, check=False)
        self.assertEqual(child.returncode, 0, child.stderr)


if __name__ == "__main__":
    unittest.main()
