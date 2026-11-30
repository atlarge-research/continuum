"""Verify the private shim's selected local clock and StartContainer request witnesses."""

import re

from modules.benchmarks.empty_kata.trace import CID, require
from modules.software.kube_kata.artifact import WITNESS_EXECUTABLE, WITNESS_SHA256

PREFIX = 'r04.witness.'
JSON_SAFE_INTEGER = 2**53-1
FIELDS = {
    'version': 'string', 'identity': 'string', 'start_ns': 'int64', 'end_ns': 'int64',
    'duration_ns': 'int64', 'start_bracket': 'string', 'end_bracket': 'string',
    'start_request_cid': 'string',
}
SELECTED = {'T0': ('rootSpan', 'start'), 'T1': ('StartVM', 'start'), 'T2': ('StartVM', 'end'),
            'T3': ('connect', 'end'), 'T4': ('ttrpc.StartContainer', 'end')}


def _tags(span):
    values = {}
    for tag in span['tags']:
        key = tag['key']
        if not key.startswith(PREFIX):
            continue
        key = key.removeprefix(PREFIX)
        declared = FIELDS.get(key)
        value = tag['value']
        require(declared and declared == tag['type'] and key not in values,
                'Kata clock witness tag type or uniqueness differs')
        if declared == 'int64':
            # Jaeger 1.47 preserves precision by serializing large int64 values as strings.
            if isinstance(value, str):
                require(re.fullmatch(r'[1-9][0-9]{0,18}', value)
                        and JSON_SAFE_INTEGER < int(value) < 2**63,
                        'Kata clock witness large int64 encoding differs')
                value = int(value)
            else:
                require(isinstance(value, int) and not isinstance(value, bool)
                        and 0 <= value <= JSON_SAFE_INTEGER,
                        'Kata clock witness JSON integer encoding differs')
        else:
            require(isinstance(value, str), 'Kata clock witness string tag differs')
        values[key] = value
    return values


def _bracket(text):
    pieces = text.split(',')
    require(len(pieces) == 6 and all(re.fullmatch(r'[1-9][0-9]{0,18}', row) for row in pieces),
            'Kata clock witness bracket framing differs')
    raw0, mono0, real0, real1, mono1, raw1 = map(int, pieces)
    clocks = {'monotonic_raw_ns': [raw0, raw1], 'monotonic_ns': [mono0, mono1],
              'realtime_ns': [real0, real1]}
    require(all(0 <= right-left <= 10_000_000 and right < 2**63 for left, right in clocks.values()),
            'Kata clock witness bracket is too wide/reversed')
    return clocks


def _operand(span, selected, identity):
    require(span['operationName'] == selected['operation'],
            'Kata clock witness selected operation differs')
    values = _tags(span)
    require(values.get('version') == '1' and values.get('identity') == identity,
            'Kata clock witness does not match the current boot/shim/sandbox/invocation')
    start = _bracket(values.get('start_bracket', ''))
    stamped = values.get('start_ns', 0)
    require(start['realtime_ns'][0] <= stamped <= start['realtime_ns'][1]
            and stamped//1000 == selected['start_time_us'],
            'Kata witness start differs from Jaeger')
    clocks = start
    if selected['edge'] == 'end':
        clocks = _bracket(values.get('end_bracket', ''))
        duration = values.get('duration_ns', -1)
        end = values.get('end_ns', 0)
        delta_min = clocks['monotonic_ns'][0]-start['monotonic_ns'][1]
        delta_max = clocks['monotonic_ns'][1]-start['monotonic_ns'][0]
        require(clocks['monotonic_raw_ns'][0] >= start['monotonic_raw_ns'][1]
                and 0 <= delta_min <= duration <= delta_max
                and end == stamped+duration and duration//1000 == selected['duration_us']
                and selected['timestamp_us'] == stamped//1000+duration//1000,
                'Kata clock witness end or original monotonic duration differs')
        stamped = end
    return {**selected, 'sdk_timestamp_ns': stamped,
            **{'witness_'+key: value for key, value in clocks.items()}}


def verify(document, operands, proof, nonce):
    """Bind selected tuples to the same measured shim and exact request, with local coordinates."""
    require(re.fullmatch(r'[0-9a-f]{32}', nonce), 'Invalid Kata clock witness invocation token')
    native = proof['processes']
    shim = native['shim']
    current = proof['current']
    require(shim['executable'] == WITNESS_EXECUTABLE
            and shim['executable_sha256'] == WITNESS_SHA256
            and CID.fullmatch(current['sandbox_id']) and CID.fullmatch(current['container_id'])
            and all(isinstance(value, int) and not isinstance(value, bool) and value > 0
                    for value in (shim['pid'], shim['start_ticks'])),
            'Kata native private shim identity differs')
    identity = ','.join(str(value) for value in
                        (nonce, native['boot_id'], shim['pid'], shim['start_ticks'],
                         current['sandbox_id']))
    record, = document['data']
    spans = {span['spanID']: span for span in record['spans']}
    require(len(spans) == len(record['spans']) and set(operands) == set(SELECTED),
            'Kata selected clock witness span scope differs')
    evidence = {}
    for key, expected in SELECTED.items():
        selected = operands[key]
        require((selected['operation'], selected['edge']) == expected
                and selected['span_id'] in spans, 'Invalid selected Kata clock witness span')
        span = spans[selected['span_id']]
        evidence[key] = _operand(span, selected, identity)
        if key == 'T4':
            require(_tags(span).get('start_request_cid') == current['container_id'],
                    'Kata StartContainer request CID differs from the measured application')
    require(evidence['T1']['span_id'] == evidence['T2']['span_id'],
            'Kata StartVM endpoints do not share the native span')
    return {'kind': 'R04KataLocalShimClockWitness', 'trace_id': record['traceID'],
            'container_id': current['container_id'], 'sandbox_id': current['sandbox_id'],
            'invocation_nonce': nonce, 'boot_id': native['boot_id'], 'shim': shim,
            'operands': evidence, 'owner_clock_aligned': False}
