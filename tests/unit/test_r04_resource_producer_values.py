"""Bounded decoder and cross-guest clock checks for R04 producer values."""

# Direct fixtures exercise the independently bounded replay stages.
# pylint: disable=protected-access
import base64
from copy import deepcopy
import gzip
import unittest
from unittest.mock import Mock, patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.empty_kata import resource_producer_values as replay
from modules.benchmarks import analysis
from tests.unit.empty_clock_fixtures import observation

CONTROLLER_UID = '7b7f8e0d-f702-49f1-a0dc-17051d9c2d01'
WORKER_UID = '31d18aa4-70ad-4ca0-a0c2-842c507445c1'
ROUTES = {name: {'node_uid': uid, 'endpoint': f'https://192.0.2.{octet}:10250/metrics/resource'}
          for name, uid, octet in (('control', CONTROLLER_UID, 2), ('worker', WORKER_UID, 3))}
SECOND = 10**9
START = 1700000000000000000


def scrape(ordinal, node, sequence):
    """Emit an exact Node decoder-input frame with a one-second counter increment."""
    stamp = START+sequence*SECOND
    body = (f'node_cpu_usage_seconds_total {sequence} {stamp//10**6}\n'
            f'node_memory_working_set_bytes 2048 {stamp//10**6}\n').encode()
    route = ROUTES[node]
    return {'ordinal': ordinal, 'status': 'decoder_input', 'node': node,
            **route, 'request_time_ns': stamp+SECOND, 'observed_time_ns': stamp+SECOND+50,
            'http_status': 200, 'decoder_input_bytes': len(body),
            'decoder_input_sha256': analysis.sha(body),
            'decoder_input_gzip': base64.b64encode(gzip.compress(body, mtime=0)).decode()}


def selection(ordinal, older, newer):
    """Emit the exact storage output with its two already written operands."""
    def point(row, sequence):
        return {'decoder_input': {'ordinal': row['ordinal'], 'node_uid': row['node_uid'],
                                  'sha256': row['decoder_input_sha256']},
                'start_time_ns': 0, 'timestamp_ns': START+sequence*SECOND,
                'cumulative_cpu': sequence*SECOND, 'memory_bytes': 2048,
                'synthetic_container_start': False}

    return {'kind': 'metrics_selection', 'selection_ordinal': ordinal,
            'selection': {'kind': 'NodeMetrics', 'name': newer['node'],
                          'query_uid': newer['node_uid'], 'status': 'recorded_pair',
                          'latest': point(newer, 2), 'previous': point(older, 1),
                          'storage_timestamp_ns': START+2*SECOND,
                          'storage_created_ns': START+10*SECOND, 'output_window_ns': SECOND,
                          'cpu': '1', 'memory': '2Ki'}}


def framed(rows):
    """Use the same complete JSON Lines boundary as the retained native prefix."""
    return b''.join(canonical_json(row)+b'\n' for row in rows)


def mixed_rows():
    """Keep distinct same-time values for the two real kubelet roles."""
    first, second = scrape(1, 'control', 1), scrape(2, 'worker', 1)
    third, fourth = scrape(3, 'control', 2), scrape(4, 'worker', 2)
    return [first, second, third, selection(1, first, third), fourth, selection(2, second, fourth)]


class R04ResourceProducerValuesTests(unittest.TestCase):
    """The retained prefix cannot substitute a Node, storage operand or clock domain."""

    def test_both_nodes_reproduce_their_exact_storage_and_aggregate_values(self):
        """Match each wire value by target UUID and recompute CPU/memory from raw inputs."""
        scrapes, selected, stats = replay._decode_ledger(framed(mixed_rows()), ROUTES)
        self.assertEqual(stats['decoder_inputs_by_node'], {'control': 2, 'worker': 2})
        for node, route in ROUTES.items():
            with self.subTest(node=node):
                api = {'metadata': {'name': node, 'creationTimestamp': '2023-11-14T22:13:30Z'},
                       'timestamp': '2023-11-14T22:13:22Z', 'window': '1s',
                       'usage': {'cpu': '1', 'memory': '2Ki'}}
                row = replay._match('nodes/'+node, api, route, [55, 60],
                                    values=(scrapes, selected), routes=ROUTES,
                                    observers=None, producer_node='worker')
                self.assertTrue(row['value_reproduced'])
                self.assertEqual(row['source_ordinals'], {'latest': 3, 'previous': 1}
                                 if node == 'control' else {'latest': 4, 'previous': 2})
                self.assertEqual(row['status'], 'held')
                self.assertIn('phase clocks', row['hold'])

    def test_ledger_rejects_forward_and_foreign_refs_but_keeps_interleaved_markers(self):
        """Each stream may hit its cap while the other still writes admissible rows."""
        rows = mixed_rows()
        fail = {'ordinal': 5, 'node': 'control', 'node_uid': CONTROLLER_UID,
                'request_time_ns': START, 'observed_time_ns': START,
                'status': 'record_limit', 'decoder_input_bytes': 0}
        with (patch.object(replay, 'MAX_SELECTIONS', 2),
              patch.object(replay, 'MAX_SCRAPES', 4)):
            capped = [*rows[:-1], fail, rows[-1], {'kind': 'metrics_selection_limit'}]
            _, _, stats = replay._decode_ledger(framed(capped), ROUTES)
            self.assertTrue(stats['scrape_limit_observed'])
            self.assertTrue(stats['selection_limit_observed'])
            self.assertEqual(stats['scrape_holds'],
                             [{'node': 'control', 'status': 'record_limit', 'count': 1}])
            with self.assertRaisesRegex(ValueError, 'carries route fields'):
                replay._decode_ledger(framed([*rows, {**fail, 'http_status': 200}]), ROUTES)
            for fault in ('forward', 'foreign', 'too_many', 'early_marker'):
                with self.subTest(fault=fault), self.assertRaises((KeyError, ValueError)):
                    candidate = deepcopy(rows)
                    if fault == 'forward':
                        candidate[3], candidate[2] = candidate[2], candidate[3]
                    elif fault == 'foreign':
                        candidate[4]['endpoint'] = ROUTES['control']['endpoint']
                    elif fault == 'too_many':
                        candidate.extend([fail, {**fail, 'ordinal': 6}])
                    else:
                        candidate.insert(1, {'kind': 'metrics_selection_limit'})
                    replay._decode_ledger(framed(candidate), ROUTES)

    def test_scrape_times_and_metric_times_use_distinct_guest_clock_maps(self):
        """Different wall clocks can still be ordered on the owner's RAW clock."""
        point = {'timestamps': (9*SECOND, 9*SECOND), 'request_ns': SECOND,
                 'observed_ns': SECOND+10**7}

        def project(offset, start, end):
            return start+offset, end+offset

        with patch.object(replay.producer_replay, '_clock_range', side_effect=project):
            bounds = replay._point_bounds(point, -8*SECOND, 10**7, 2*SECOND)
            self.assertEqual(bounds['metric_wall_ns'], [9*SECOND, 9*SECOND+999999])
            self.assertEqual(bounds['target_metric_owner_raw_ns'], [SECOND, SECOND+999999])
            self.assertEqual(bounds['producer_scrape_owner_raw_ns'],
                             [SECOND+10**7, SECOND+2*10**7])
            with self.assertRaisesRegex(ValueError, 'order is uncertain'):
                replay._point_bounds(point, -7*SECOND, 10**7, 2*SECOND)
            with self.assertRaisesRegex(ValueError, 'order is uncertain'):
                replay._point_bounds(point, -8*SECOND, 10**7, SECOND)
        with self.assertRaisesRegex(ValueError, 'stamps absent or differ'):
            replay._point_bounds({**point, 'timestamps': (None, None)}, None, None, 2*SECOND)

    def test_historical_subset_needs_every_full_operand_bracket(self):
        """A sample cannot qualify the interior when either operand crosses an edge."""
        point = {'target_metric_owner_raw_ns': [112, 113],
                 'producer_scrape_owner_raw_ns': [113, 115]}
        row = {'status': 'operands_time_bounded', 'bounds': {'latest': point, 'previous': point}}
        self.assertTrue(replay._historical_interior(row, (100, 200, {2}), 2))
        self.assertFalse(replay._historical_interior(row, (112, 200, {2}), 2))
        self.assertFalse(replay._historical_interior(row, (100, 200, {2}), 1))

    def test_source_summary_retains_zeroes_and_counts_repeated_points_once(self):
        """Retain all expected sources and distinct historical timestamp counts."""
        point = {'source': 'nodes/worker', 'status': 'operands_time_bounded',
                 'value_reproduced': True, 'historical_interior': True, 'api_timestamp_ns': 1}
        missing = {'source': 'pods/scheduler', 'status': 'held', 'value_reproduced': False,
                   'historical_interior': False}
        report = replay._source_summary([point, point, missing])
        self.assertEqual(report['nodes/worker'], {'requested_rows': 2, 'reproduced_rows': 2,
            'bounded_distinct_points': 1, 'historical_interior_rows': 2,
            'historical_interior_distinct_points': 1})
        self.assertEqual(report['pods/scheduler'], {'requested_rows': 1, 'reproduced_rows': 0,
            'bounded_distinct_points': 0, 'historical_interior_rows': 0,
            'historical_interior_distinct_points': 0})

    def test_refined_bounds_need_both_clocks_only_inside_the_causal_window(self):
        """Refine the covered endpoint of a millisecond without extrapolation."""
        resource = {'samples': [
            {'wall_ns': START+offset, 'before_ns': offset, 'after_ns': offset+10}
            for offset in (0, 3_000_000, 6_000_000)]}
        causal = {'samples': [
            {'wall_ns': START+offset, 'before_ns': offset, 'after_ns': offset+10}
            for offset in (1_500_000, 1_999_999, 2_500_000, 3_500_000)]}
        clocks = replay.ClockPair(resource, causal)
        self.assertEqual(replay._range(clocks, START+1_000_000, START+1_999_999),
                         (0, 2_000_009))
        self.assertEqual(replay._range(clocks, START+3_500_000, START+4_000_000),
                         (3_500_000, 6_000_010))
        self.assertEqual(replay._range(clocks, START, START+1), (0, 3_000_010))
        with self.assertRaisesRegex(ValueError, 'outside'):
            replay._range(clocks, START-1, START+1)
        point = {'timestamps': (START+1_000_000,)*2,
                 'request_ns': START+2_500_000, 'observed_ns': START+2_500_001}
        with self.assertRaisesRegex(ValueError, 'order is uncertain'):
            replay._point_bounds(point, resource, resource, 7_000_000)
        bounds = replay._point_bounds(point, clocks, clocks, 7_000_000)
        self.assertEqual(bounds['target_metric_owner_raw_ns'], [0, 2_000_009])
        causal['samples'][1].update(before_ns=7_000_000, after_ns=7_000_010)
        with self.assertRaisesRegex(ValueError, 'disjoint'):
            replay._range(clocks, START+1_000_000, START+1_999_999)

    def test_refinement_requires_the_exact_pinned_observer_and_owner(self):
        """A missing or mismatched second observer must never fall back silently."""
        raw = {**observation('node-1'), 'run_id': 'syntheticonly'}
        body = canonical_json(raw)
        pin = {'path': 'benchmark/timing-inputs/clock-node-1.json',
               'bytes': len(body), 'sha256': analysis.sha(body)}
        inputs = Mock()
        inputs.receipt = {'run_id': 'syntheticonly'}
        inputs.artifacts = {'timing.clock-node-1.json': {'path': pin['path']}}
        inputs.read.return_value = body
        resource = analysis.validate_causal_clock(raw, 'syntheticonly', 'node-1')
        report = {'status': 'verified', 'errors': [], 'reference': raw['reference'],
                  'clock_files': {'node-1': pin}}
        paired = replay._paired_observers(inputs, report, {'control': resource})
        self.assertEqual(paired['control'].causal, resource)
        for key in ('boot_id', 'node_uid', 'reference'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replay._paired_observers(inputs, report, {'control': {**resource, key: 'other'}})
        with self.assertRaises(ValueError):
            replay._paired_observers(inputs, {**report, 'status': 'held'}, {'control': resource})
        pin['sha256'] = '0'*64
        with self.assertRaises(ValueError):
            replay._paired_observers(inputs, report, {'control': resource})

    def test_refined_storage_excludes_incompatible_api_window_without_losing_value(self):
        """A reproduced value alone does not establish a time-compatible selection."""
        scrapes, selected, _ = replay._decode_ledger(framed(mixed_rows()), ROUTES)
        api = {'metadata': {'name': 'worker', 'creationTimestamp': '2023-11-14T22:13:30Z'},
               'timestamp': '2023-11-14T22:13:22Z', 'window': '1s',
               'usage': {'cpu': '1', 'memory': '2Ki'}}
        resource = {'samples': [{'wall_ns': START+step*SECOND, 'before_ns': step*100,
                                 'after_ns': step*100+10} for step in (0, 9, 11)]}
        causal = {'samples': [{'wall_ns': START+step*SECOND, 'before_ns': step*100,
                               'after_ns': step*100+5} for step in (9, 10, 11)]}
        for observer, held in [(resource, False), (replay.ClockPair(resource, causal), True)]:
            row = replay._match('nodes/worker', api, ROUTES['worker'], [1050, 1060],
                                values=(scrapes, selected), routes=ROUTES,
                                observers={'worker': observer}, producer_node='worker')
            self.assertTrue(row['value_reproduced'])
            self.assertEqual('wire_compatible_ordinals' not in row, held)
            if held:
                self.assertIn('storage creation incompatible', row['hold'])
