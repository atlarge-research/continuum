"""Exercise the bounded private transport evidence without an HTTP service."""

import unittest

from modules.benchmarks.empty_kata import resource_transport


def _row(*events, status='transport_error'):
    return {'node': 'worker', 'ordinal': 2, 'status': status,
            'request_time_ns': 100, 'observed_time_ns': 200,
            'transport': {'overflow': False, 'do_elapsed_ns': 99, 'do_error': 'deadline',
                          'context_error': 'none', 'body_error': 'none', 'events': list(events)}}


class R04ResourceTransportTests(unittest.TestCase):
    """Keep client observations and inferred failure stages separate."""

    def test_single_written_request_preserves_the_missing_response_observation(self):
        """Bounded wire can show that the client wrote the request before Do failed."""
        result = resource_transport.observation(_row(
            {'kind': 'get_conn', 'elapsed_ns': 2},
            {'kind': 'got_conn', 'elapsed_ns': 7, 'result': 'reused'},
            {'kind': 'wrote_request', 'elapsed_ns': 9, 'result': 'none'}), enabled=True)
        self.assertEqual(result['stage'], 'request_written_no_first_response_byte')
        self.assertEqual(result['do_elapsed_ns'], 99)
        report = resource_transport.summarize([result])
        self.assertEqual(report['failures'], [result])
        self.assertFalse(report['missing_api_row_cause_qualified'])
        self.assertFalse(report['kubelet_or_network_origin_qualified'])

    def test_retry_or_route_mismatch_does_not_inherit_a_single_request_stage(self):
        """Multiple request routes or attempts keep single-request interpretation held."""
        retry = _row({'kind': 'get_conn', 'elapsed_ns': 2},
                     {'kind': 'get_conn', 'elapsed_ns': 40})
        self.assertEqual(resource_transport.observation(retry, enabled=True)['stage'],
                         'held_incomplete_or_multiple_requests')
        mismatch = _row(status='redirect_or_route_mismatch')
        self.assertEqual(resource_transport.observation(mismatch, enabled=True)['stage'],
                         'held_route_mismatch')

    def test_rejects_unexpected_wire_and_out_of_order_milestones(self):
        """Image selection, field schema and monotonic bounds constrain the replay."""
        row = _row({'kind': 'get_conn', 'elapsed_ns': 7},
                   {'kind': 'got_conn', 'elapsed_ns': 2, 'result': 'new'})
        with self.assertRaisesRegex(ValueError, 'uninstrumented'):
            resource_transport.observation(row, enabled=False)
        with self.assertRaisesRegex(ValueError, 'milestone differs'):
            resource_transport.observation(row, enabled=True)
        del row['transport']
        self.assertIsNone(resource_transport.observation(row, enabled=False))

    def test_inconsistent_connection_and_do_error_with_status_hold_the_stage(self):
        """A contradictory or partial HTTP sequence cannot identify a failure stage."""
        reversed_order = _row({'kind': 'got_conn', 'elapsed_ns': 7, 'result': 'new'},
                              {'kind': 'get_conn', 'elapsed_ns': 9})
        self.assertEqual(resource_transport.observation(reversed_order, enabled=True)['stage'],
                         'held_inconsistent_connection_trace')
        response = _row({'kind': 'get_conn', 'elapsed_ns': 9})
        response['http_status'] = 302
        self.assertEqual(resource_transport.observation(response, enabled=True)['stage'],
                         'held_do_error_with_response')
