"""Validate bounded client-side transport milestones from the private R04 image."""

from collections import Counter

from modules.benchmarks.empty_kata import trace
from modules.benchmarks import analysis

_MAX_EVENTS = 24
_NO_ROUTE = ('unbound_target', 'record_limit')
_ERRORS = frozenset(('none', 'deadline', 'canceled', 'timeout', 'other'))
_EVENTS = {
    'get_conn': (), 'got_conn': ('new', 'reused'), 'dns_start': (), 'dns_done': _ERRORS,
    'connect_start': (), 'connect_done': _ERRORS, 'tls_start': (), 'tls_done': _ERRORS,
    'wrote_request': _ERRORS, 'first_response_byte': (),
}
_CORE_EVENTS = ('get_conn', 'got_conn', 'wrote_request', 'first_response_byte')


def _do_failure(grouped):
    if not grouped['get_conn']:
        return 'held_no_connection_trace'
    if grouped['first_response_byte']:
        return 'first_response_byte_observed_before_do_failure'
    written = grouped['wrote_request']
    connected = grouped['got_conn']
    if written and connected and (grouped['get_conn'][0]['elapsed_ns']
                                 <= connected[0]['elapsed_ns'] <= written[0]['elapsed_ns']):
        return ('request_written_no_first_response_byte' if written[0]['result'] == 'none'
                else 'request_write_failed')
    if connected and not written:
        return 'connection_acquired_without_write_observation'
    if not connected and not written:
        return 'connection_acquisition_without_completion'
    return 'held_inconsistent_connection_trace'


def _capture_hold(row, wire):
    status = row['status']
    if status == 'redirect_or_route_mismatch':
        return 'held_route_mismatch'
    core = [event['kind'] for event in wire['events'] if event['kind'] in _CORE_EVENTS]
    counts = Counter(core)
    if wire['overflow'] or any(count > 1 for count in counts.values()):
        return 'held_incomplete_or_multiple_requests'
    if core != [kind for kind in _CORE_EVENTS if kind in counts]:
        return 'held_inconsistent_connection_trace'
    if status == 'transport_error' and 'http_status' in row:
        return 'held_do_error_with_response'
    return None


def _stage(row, wire):
    held = _capture_hold(row, wire)
    if held is not None:
        return held
    status = row['status']
    if status == 'body_read_error':
        return 'response_body_read_failed'
    if status == 'transport_error':
        grouped = {kind: [event for event in wire['events'] if event['kind'] == kind]
                   for kind in _CORE_EVENTS}
        return _do_failure(grouped)
    return 'http_do_returned'


def observation(row, *, enabled):
    """Check the capture selected by the image and return its diagnostic point result."""
    status = row['status']
    require = trace.require
    if not enabled or status in _NO_ROUTE:
        require('transport' not in row, 'R04 unexpected transport receipt on uninstrumented route')
        return None
    wire = row['transport']
    require(set(wire) == {'events', 'overflow', 'do_elapsed_ns', 'do_error', 'context_error',
                          'body_error'}
            and isinstance(wire['overflow'], bool) and isinstance(wire['events'], list)
            and 0 <= len(wire['events']) <= _MAX_EVENTS
            and (not wire['overflow'] or len(wire['events']) == _MAX_EVENTS)
            and all(wire[key] in _ERRORS for key in ('do_error', 'context_error', 'body_error')),
            'R04 client transport receipt shape differs')
    elapsed = analysis.integer(wire['do_elapsed_ns'])
    require(elapsed > 0, 'R04 client transport duration differs')
    previous = 0
    for event in wire['events']:
        kind = event['kind']
        outcomes = _EVENTS[kind]
        parts = {'kind', 'elapsed_ns', 'result'} if outcomes else {'kind', 'elapsed_ns'}
        current = analysis.integer(event['elapsed_ns'])
        require(set(event) == parts and (not outcomes or event['result'] in outcomes)
                and previous <= current <= elapsed, 'R04 client transport milestone differs')
        previous = current
    if status != 'redirect_or_route_mismatch':
        require((wire['do_error'] != 'none') == (status == 'transport_error')
                and (wire['body_error'] != 'none') == (status == 'body_read_error'),
                'R04 client transport error stage differs')
    return {**{key: row[key] for key in ('node', 'ordinal', 'status', 'request_time_ns',
                                        'observed_time_ns')},
            'stage': _stage(row, wire), **wire}


def summarize(observations):
    """Preserve client evidence and explicit holds on causal claims."""
    controls = Counter(row['node'] for row in observations if row['status'] == 'decoder_input')
    return {'decoder_controls_by_node': dict(controls),
            'failures': [row for row in observations if row['status'] != 'decoder_input'],
            'unknown_stage_decoder_controls': sum(row['stage'].startswith('held_')
                for row in observations if row['status'] == 'decoder_input'),
            'kubelet_or_network_origin_qualified': False,
            'missing_api_row_cause_qualified': False}
