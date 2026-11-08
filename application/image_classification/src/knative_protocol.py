"""Bounded, source-bound image HTTP protocol for the staged Knative adapter."""
# JSON and tensor contracts deliberately require exact builtin types.
# pylint: disable=unidiomatic-typecheck


import base64
import binascii
from dataclasses import asdict, dataclass, fields
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re

MAX_JPEG_BYTES = 1048576
MAX_REQUEST_BYTES = 1400832
MAX_RESPONSE_BYTES = 65536
MANIFEST_SHA256 = "0740bbc4251c0f59f056f99cf6b90f285245a0f88eea2121f79c82ea484e0e77"
# The pinned labels contain background at index 0 and 1000 indexed noun expressions.
CLASS_COUNT = 1001
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")


class ProtocolError(ValueError):
    """A payload failed the exact image protocol contract."""


@dataclass(frozen=True)
class Sample:
    """One pinned JPEG member and prepared context path."""

    sample_id: str
    context_path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class FixtureIdentity:
    """Immutable selected source identities without acquired assets."""

    input_set: str
    manifest_sha256: str
    model_sha256: str
    labels_sha256: str
    samples: tuple[Sample, ...]
    class_count: int


@dataclass(frozen=True)
class RequestIdentity:
    """Exact identity required on both sides of one invocation."""

    run_id: str
    publisher_id: str
    sequence: int
    sample_id: str
    input_set: str
    manifest_sha256: str
    input_sha256: str


@dataclass(frozen=True)
class ClassificationRequest:
    """Validated request and its verified JPEG bytes."""

    identity: RequestIdentity
    jpeg: bytes


@dataclass(frozen=True)
class Prediction:
    """One indexed model output with its exact label."""

    class_index: int
    label: str
    score: float


@dataclass(frozen=True)
class ClassificationResult:
    """Matched predictions and a same-process service interval."""

    identity: RequestIdentity
    model_sha256: str
    labels_sha256: str
    predictions: tuple[Prediction, ...]
    service_duration_ns: int


def require(condition, message):
    """Raise the protocol error for a failed adapter contract check."""
    if not condition:
        raise ProtocolError(message)


def _integer(value, lower, upper):
    return type(value) is int and lower <= value <= upper


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate JSON key")
        value[key] = item
    return value


def _constant(_value):
    raise ProtocolError("Nonfinite JSON constant")


def _decode(payload, limit):
    require(type(payload) is bytes and len(payload) <= limit, "Payload exceeds byte limit")
    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ProtocolError("Invalid bounded JSON payload") from exc
    require(type(value) is dict, "Expected a JSON object")
    return value


def _encode(value, limit):
    try:
        payload = json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise ProtocolError("Invalid JSON value") from exc
    require(len(payload) <= limit, "Payload exceeds byte limit")
    return payload


def _identity(document, fixture):
    try:
        identity = RequestIdentity(**{key: document[key]
                                     for key in (field.name for field in fields(RequestIdentity))})
    except (KeyError, TypeError) as exc:
        raise ProtocolError("Missing request identity") from exc
    for token in (identity.run_id, identity.publisher_id):
        require(type(token) is str and _TOKEN.fullmatch(token), "Invalid run/publisher token")
    require(_integer(identity.sequence, 0, 999999), "Invalid sequence")
    require(identity.input_set == fixture.input_set
             and identity.manifest_sha256 == fixture.manifest_sha256, "Wrong fixture identity")
    matches = [sample for sample in fixture.samples if sample.sample_id == identity.sample_id]
    require(len(matches) == 1 and identity.input_sha256 == matches[0].sha256,
             "Unknown sample or JPEG identity")
    return identity


def _keys(document, extras):
    expected = {field.name for field in fields(RequestIdentity)} | {"schema_version"} | set(extras)
    require(set(document) == expected, "Unexpected or missing protocol keys")
    require(type(document["schema_version"]) is int and document["schema_version"] == 1,
             "Unsupported protocol version")


def load_fixture(manifest_path: Path) -> FixtureIdentity:
    """Load the exact reviewed flower/model manifest without acquiring assets."""
    with Path(manifest_path).open("rb") as stream:
        payload = stream.read(262145)
    digest = hashlib.sha256(payload).hexdigest()
    require(digest == MANIFEST_SHA256, "Unreviewed source manifest")
    document = _decode(payload, 262144)
    require(document["kind"] == "ContinuumClassificationAssetInputs"
             and document["schema_version"] == 1, "Unsupported source manifest")
    samples = []
    for item in document["photos"]["images"]:
        for path in (item["member"], item["context_path"]):
            parts = PurePosixPath(path)
            require(not parts.is_absolute() and ".." not in parts.parts
                     and str(parts) == path, "Invalid fixture path")
        require(_HASH.fullmatch(item["sha256"])
                 and _integer(item["bytes"], 1, MAX_JPEG_BYTES), "Invalid fixture entry")
        samples.append(Sample(item["member"], item["context_path"], item["sha256"], item["bytes"]))
    require(len(samples) == 60 and len({s.sample_id for s in samples}) == 60
             and len({s.context_path for s in samples}) == 60, "Invalid flower selection")
    sources = {item["kind"]: item["member_sha256"]
               for item in document["model_labels"]["sources"]}
    return FixtureIdentity(document["input_set"], digest, sources["model"], sources["labels"],
                           tuple(samples), CLASS_COUNT)


def encode_request(identity: RequestIdentity, jpeg: bytes, fixture: FixtureIdentity) -> bytes:
    """Encode only an allowlisted, byte-verified JPEG request."""
    require(type(jpeg) is bytes and len(jpeg) <= MAX_JPEG_BYTES, "JPEG exceeds byte limit")
    document = dict(asdict(identity), schema_version=1,
                    image_base64=base64.b64encode(jpeg).decode("ascii"))
    payload = _encode(document, MAX_REQUEST_BYTES)
    decode_request(payload, fixture)
    return payload


def decode_request(payload: bytes, fixture: FixtureIdentity) -> ClassificationRequest:
    """Validate identity and actual image bytes before native image decoding."""
    document = _decode(payload, MAX_REQUEST_BYTES)
    _keys(document, {"image_base64"})
    identity = _identity(document, fixture)
    try:
        require(type(document["image_base64"]) is str, "Expected base64 text")
        jpeg = base64.b64decode(document["image_base64"].encode("ascii"), validate=True)
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ProtocolError("Invalid base64 image") from exc
    sample = next(item for item in fixture.samples if item.sample_id == identity.sample_id)
    require(0 < len(jpeg) <= MAX_JPEG_BYTES and len(jpeg) == sample.size
             and hashlib.sha256(jpeg).hexdigest() == identity.input_sha256, "JPEG bytes mismatch")
    return ClassificationRequest(identity, jpeg)


def _predictions(values, class_count=CLASS_COUNT):
    require(_integer(class_count, 5, CLASS_COUNT), "Invalid selected class cardinality")
    require(type(values) is list and len(values) == 5, "Expected five predictions")
    predictions = []
    for value in values:
        require(type(value) is dict and set(value) == {"class_index", "label", "score"},
                 "Invalid prediction keys")
        require(_integer(value["class_index"], 0, class_count - 1), "Invalid class index")
        require(type(value["label"]) is str and 0 < len(value["label"]) <= 1024
                 and not any(ord(char) < 32 for char in value["label"]), "Invalid class label")
        score = value["score"]
        require(type(score) in (int, float) and math.isfinite(score) and 0 <= score <= 1,
                 "Invalid class score")
        predictions.append(Prediction(value["class_index"], value["label"], float(score)))
    require(len({p.class_index for p in predictions}) == 5, "Duplicate class index")
    require(predictions == sorted(predictions, key=lambda item: (-item.score, item.class_index)),
             "Unordered predictions")
    return tuple(predictions)


def encode_response(result: ClassificationResult) -> bytes:
    """Encode a bounded structured result."""
    document = dict(asdict(result.identity), schema_version=1, model_sha256=result.model_sha256,
                    labels_sha256=result.labels_sha256,
                    predictions=[asdict(value) for value in result.predictions],
                    service_duration_ns=result.service_duration_ns)
    _predictions(document["predictions"])
    return _encode(document, MAX_RESPONSE_BYTES)


def decode_response(payload: bytes, request: ClassificationRequest,
                    fixture: FixtureIdentity) -> ClassificationResult:
    """Accept a completion only for this exact invocation and source identity."""
    document = _decode(payload, MAX_RESPONSE_BYTES)
    _keys(document, {"model_sha256", "labels_sha256", "predictions", "service_duration_ns"})
    identity = _identity(document, fixture)
    require(identity == request.identity, "Response does not match request")
    require(document["model_sha256"] == fixture.model_sha256
             and document["labels_sha256"] == fixture.labels_sha256, "Wrong model/labels identity")
    require(_integer(document["service_duration_ns"], 0, 2 ** 63 - 1), "Invalid service duration")
    return ClassificationResult(identity, fixture.model_sha256, fixture.labels_sha256,
                                _predictions(document["predictions"], fixture.class_count),
                                document["service_duration_ns"])
