"""Bounded R06 tensor HTTP protocol, independent of native ML and study code."""
# Exact numeric types deliberately reject bool protocol values.
# pylint: disable=unidiomatic-typecheck
import base64
import binascii
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import struct
from typing import Tuple

MAX_REQUEST_BYTES = 8192
MAX_RESPONSE_BYTES = 4096
TENSOR_BYTES = 4004
RECIPE_SHA256 = 'bd68b1d0ccb8b7541c1d7336bce54a1e4c98686acf1ea7eb938722e7ae68070f'
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_SAMPLE = re.compile(r'tomato:(0|[1-9][0-9]*):(0|[1-9][0-9]*)\Z')
_TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
IDENTITY_KEYS = {'request_id', 'sample_id', 'model_sha256', 'tensor_sha256'}


class ProtocolError(ValueError):
    """An input or response violates the fixed signal contract."""


def require(condition, message):
    """Reject a failed protocol requirement."""
    if not condition:
        raise ProtocolError(message)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'Duplicate JSON key')
        result[key] = value
    return result


def _constant(_value):
    raise ProtocolError('Nonfinite JSON constant')


def decode_json(payload, limit):
    """Decode one bounded JSON object without duplicate or nonfinite values."""
    require(type(payload) is bytes and len(payload) <= limit, 'Payload exceeds byte limit')
    try:
        result = json.loads(payload.decode('utf-8'), object_pairs_hook=_pairs,
                            parse_constant=_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ProtocolError('Invalid JSON object') from exc
    require(type(result) is dict, 'JSON object required')
    return result


def _encode(value, limit):
    try:
        payload = json.dumps(value, sort_keys=True, allow_nan=False,
                             separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, RecursionError) as exc:
        raise ProtocolError('Invalid JSON value') from exc
    require(len(payload) <= limit, 'Payload exceeds byte limit')
    return payload


def verified_file(path, expected_sha256, limit):
    """Read bounded bytes and verify the explicit expected artifact identity."""
    require(type(expected_sha256) is str and _HASH.fullmatch(expected_sha256),
            'Invalid expected SHA-256')
    with Path(path).open('rb') as stream:
        payload = stream.read(limit + 1)
    require(len(payload) <= limit and hashlib.sha256(payload).hexdigest() == expected_sha256,
            'Artifact bytes differ')
    return payload


@dataclass(frozen=True)
class Sample:
    """Only input identity enters the scorer, never reference probabilities."""
    sample_id: str
    tensor_sha256: str


@dataclass(frozen=True)
class Fixture:
    """Pinned model and the fixed balanced 32-sound selection."""
    model_sha256: str
    reference_sha256: str
    samples: Tuple[Sample, ...]


@dataclass(frozen=True)
class Identity:
    """An invocation ID is distinct from its frozen dataset sample ID."""
    request_id: str
    sample_id: str
    model_sha256: str
    tensor_sha256: str


@dataclass(frozen=True)
class Request:
    """Verified wire identity and ordered little-endian float32 tensor."""
    identity: Identity
    tensor: bytes


@dataclass(frozen=True)
class Result:
    """Actual model output and a same-process service interval."""
    identity: Identity
    probability: float
    probability_f32le: str
    predicted_label: int
    service_duration_ns: int


def load_fixture(reference_path, expected_sha256):
    """Admit explicit reviewed reference bytes without exposing scores to inference."""
    document = decode_json(verified_file(reference_path, expected_sha256, 1024**2), 1024**2)
    require(document.get('kind') == 'R06OfflineReferences'
            and document.get('recipe_sha256') == RECIPE_SHA256
            and type(document.get('model_sha256')) is str
            and _HASH.fullmatch(document['model_sha256']), 'Invalid reference/model identity')
    rows = document.get('fixture')
    require(type(rows) is list and len(rows) == 32, 'Exactly32 fixture samples required')
    samples, labels = [], []
    for row in rows:
        require(type(row) is dict and type(row.get('sample_id')) is str
                and _SAMPLE.fullmatch(row['sample_id'])
                and type(row.get('tensor_sha256')) is str
                and _HASH.fullmatch(row['tensor_sha256'])
                and type(row.get('dataset_label')) is int and row['dataset_label'] in (0, 1),
                'Invalid fixture sample')
        samples.append(Sample(row['sample_id'], row['tensor_sha256']))
        labels.append(row['dataset_label'])
    require(len({row.sample_id for row in samples}) == 32
            and len({row.tensor_sha256 for row in samples}) == 32
            and labels.count(0) == labels.count(1) == 16, 'Repeated or unbalanced fixture')
    return Fixture(document['model_sha256'], expected_sha256, tuple(samples))


def _identity(document, fixture):
    require(type(document.get('request_id')) is str and _TOKEN.fullmatch(document['request_id']),
            'Invalid invocation ID')
    matches = [row for row in fixture.samples if row.sample_id == document.get('sample_id')]
    require(len(matches) == 1 and document.get('tensor_sha256') == matches[0].tensor_sha256
            and document.get('model_sha256') == fixture.model_sha256,
            'Unknown sample, model or tensor identity')
    return Identity(**{key: document[key] for key in IDENTITY_KEYS})


def _keys(document, extra):
    require(set(document) == IDENTITY_KEYS | {'schema_version'} | set(extra)
            and type(document['schema_version']) is int and document['schema_version'] == 1,
            'Unexpected protocol keys or version')


def encode_request(request_id, sample_id, tensor, fixture):
    """Encode only the exact selected tensor for a distinct invocation."""
    require(type(tensor) is bytes and len(tensor) == TENSOR_BYTES, 'Tensor shape differs')
    document = {'schema_version': 1, 'request_id': request_id, 'sample_id': sample_id,
                'model_sha256': fixture.model_sha256,
                'tensor_sha256': hashlib.sha256(tensor).hexdigest(),
                'tensor_base64': base64.b64encode(tensor).decode('ascii')}
    payload = _encode(document, MAX_REQUEST_BYTES)
    decode_request(payload, fixture)
    return payload


def decode_request(payload, fixture):
    """Check bytes, shape and identities before any native decoding or inference."""
    document = decode_json(payload, MAX_REQUEST_BYTES)
    _keys(document, {'tensor_base64'})
    identity = _identity(document, fixture)
    try:
        require(type(document['tensor_base64']) is str, 'Base64 tensor required')
        tensor = base64.b64decode(document['tensor_base64'].encode('ascii'), validate=True)
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ProtocolError('Invalid base64 tensor') from exc
    require(len(tensor) == TENSOR_BYTES
            and hashlib.sha256(tensor).hexdigest() == identity.tensor_sha256,
            'Tensor bytes differ')
    return Request(identity, tensor)


def prediction(identity, probability, service_duration_ns):
    """Freeze one finite actual score as float32, including the class-1 half tie."""
    require(type(probability) in (int, float) and math.isfinite(probability)
            and 0 <= probability <= 1, 'Invalid probability')
    require(type(service_duration_ns) is int and 0 <= service_duration_ns < 2**63,
            'Invalid service duration')
    raw = struct.pack('<f', probability)
    value = struct.unpack('<f', raw)[0]
    return Result(identity, value, raw.hex(), int(value >= 0.5), service_duration_ns)


def encode_response(result):
    """Encode a bounded prediction, retaining its exact float32 score bytes."""
    require(type(result.predicted_label) is int
            and result == prediction(result.identity, result.probability,
                                     result.service_duration_ns),
            'Malformed prediction')
    fields = {key: value for key, value in asdict(result).items() if key != 'identity'}
    return _encode(dict(asdict(result.identity), schema_version=1, **fields), MAX_RESPONSE_BYTES)


def decode_response(payload, request, fixture):
    """Accept only the exact invocation and internally consistent actual prediction."""
    document = decode_json(payload, MAX_RESPONSE_BYTES)
    _keys(document, {'probability', 'probability_f32le', 'predicted_label', 'service_duration_ns'})
    identity = _identity(document, fixture)
    require(identity == request.identity, 'Unmatched response identity')
    result = prediction(identity, document['probability'], document['service_duration_ns'])
    require(type(document['predicted_label']) is int
            and document['predicted_label'] == result.predicted_label
            and document['probability_f32le'] == result.probability_f32le
            and document['probability'] == result.probability, 'Malformed prediction')
    return result


def compare_reference(result, reference):
    """Keep dataset-label accuracy separate from the frozen model agreement gate."""
    wanted = reference.get('probability')
    require(type(wanted) in (int, float) and math.isfinite(wanted) and 0 <= wanted <= 1
            and result.identity.sample_id == reference.get('sample_id')
            and result.identity.tensor_sha256 == reference.get('tensor_sha256')
            and type(reference.get('predicted_label')) is int
            and result.predicted_label == reference['predicted_label']
            and abs(result.probability - wanted) <= 1e-6 + 1e-5 * abs(wanted),
            'Offline reference disagreement')
