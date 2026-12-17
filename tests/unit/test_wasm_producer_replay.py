"""Pure R12 decoder operands and lossless aggregate-value matching."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.benchmarks.wasm_memory import metrics_producer, producer_replay as replay
from modules.software.kube_kata import metrics
from modules.benchmarks import analysis


class WasmProducerReplayTests(unittest.TestCase):
    """Keep exact native time provenance distinct from encoded API fields."""

    def test_explicit_and_fallback_timestamps_preserve_decoder_assignment_order(self):
        """Verify the actual point chosen when the second handler applies fallback."""
        lines = (b'node_cpu_usage_seconds_total 1.25 1700000000000\n'
                 b'node_memory_working_set_bytes 4.603904e+06\n')
        start = 1700000000100987654
        series = replay._series(lines, start)  # pylint: disable=protected-access
        values = replay._decoder_point(series, '', '', '')  # pylint: disable=protected-access
        self.assertEqual(values, ({'start_time_ns': 0, 'timestamp_ns': 1700000000100000000,
                                  'cumulative_cpu': 1250000000, 'memory_bytes': 4603904},
                                 (1700000000000000000, None)))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            replay._series(lines+lines, start)  # pylint: disable=protected-access

    def test_value_matches_use_exact_encoded_time_and_hold_distinct_internals(self):
        """A whole-second tie can hold distinct storage selections."""
        stamp = analysis.timestamp('2026-11-27T09:12:05Z')
        created = analysis.timestamp('2026-11-27T09:12:15Z')
        record = {'metadata': {'name': 'worker', 'creationTimestamp': '2026-11-27T09:12:15Z'},
                  'timestamp': '2026-11-27T09:12:05Z', 'window': '10.037s',
                  'usage': {'cpu': '0', 'memory': '10Ki'}}
        selection = {'kind': 'NodeMetrics', 'name': 'worker', 'query_uid': 'bound',
                     'storage_timestamp_ns': stamp+37, 'storage_created_ns': created+80,
                     'output_window_ns': 10_037_000_000, 'cpu': '0', 'memory': '10Ki',
                     'latest': {'timestamp_ns': stamp+37}, 'previous': {'timestamp_ns': 7},
                     'status': 'recorded_pair'}
        key = replay._api_key(record, 'bound')  # pylint: disable=protected-access
        self.assertEqual(key, replay._selection_key(selection))  # pylint: disable=protected-access
        same = {**selection, 'storage_created_ns': created+90}
        distinct = {**selection, 'previous': {'timestamp_ns': 8}}
        matches = replay._equivalent_matches(  # pylint: disable=protected-access
            [(1, selection), (2, same)])
        self.assertEqual([index for index, _row in matches], [1, 2])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            replay._equivalent_matches(  # pylint: disable=protected-access
                [(1, selection), (2, distinct)])

    def test_synthetic_previous_reproduces_the_value_but_holds_the_window(self):
        """A copied synthetic operand can explain an API number and still hold its phase."""
        labels = '{container="empty",namespace="default",pod="pod-a"}'
        body = (f'container_cpu_usage_seconds_total{labels} 1.2 1700000012000\n'
                f'container_memory_working_set_bytes{labels} 1024 1700000012000\n'
                f'container_start_time_seconds{labels} 1700000000 1700000000000\n').encode()
        start = 1700000000000000000
        timestamp = start+12*10**9
        entry = {'node_uid': 'worker', 'decoder_input_sha256': 'a'*64,
                 'request_time_ns': timestamp, 'observed_time_ns': timestamp+10**6,
                 'series': replay._series(body, timestamp)}  # pylint: disable=protected-access
        latest = {'decoder_input': {'ordinal': 1, 'sha256': 'a'*64, 'node_uid': 'worker'},
                  'timestamp_ns': timestamp, 'start_time_ns': start, 'cumulative_cpu': 1200000000,
                  'memory_bytes': 1024, 'synthetic_container_start': False}
        previous = {**latest, 'timestamp_ns': start, 'cumulative_cpu': 0,
                    'synthetic_container_start': True}
        record = {'metadata': {'namespace': 'default', 'name': 'pod-a',
                               'creationTimestamp': '2023-11-14T22:13:33Z'},
                  'timestamp': '2023-11-14T22:13:32Z', 'window': '12s', 'containers': [
                      {'name': 'empty', 'usage': {'cpu': '100m', 'memory': '1Ki'}}]}
        selection = {'kind': 'PodMetrics', 'name': 'pod-a', 'namespace': 'default',
                     'container': 'empty', 'query_uid': 'current', 'status': 'synthetic_previous',
                     'cpu': '100m', 'memory': '1Ki', 'storage_timestamp_ns': timestamp,
                     'storage_created_ns': timestamp+10**9, 'output_window_ns': 12*10**9,
                     'latest': latest, 'previous': previous}
        key = replay._selection_key(selection)  # pylint: disable=protected-access
        result = replay._row_projection(  # pylint: disable=protected-access
            record, 'current', None, {}, phase_start=0, selected={key: [(1, selection)]},
            scrapes={1: entry}, created={'created_ns': start})
        self.assertTrue(result['value_attributed'])
        self.assertEqual((result['status'], result['hold']),
                         ('held', 'R12 synthetic previous point'))

    def test_copied_producer_identity_must_match_the_native_inspection(self):
        """Changing the summary CID cannot relabel an independently inspected process."""
        worker = SimpleNamespace(vm_id=2, name='worker')
        pod = '00000000-0000-4000-8000-000000000001'
        proof = {'kind': 'R12MetricsProducerSelectionV1', 'producer': {
            'vm_id': 2, 'node': 'worker', 'pod_uid': pod, 'container_id': 'e'*64,
            'reference': '127.0.0.1:15300/metrics-server@'+metrics.CAPTURE_LEAF,
            'config_digest': metrics.CAPTURE_CONFIG, 'path': metrics.CAPTURE_PATH,
            'mount': f'/var/lib/kubelet/pods/{pod}/volumes/kubernetes.io~empty-dir/tmp-dir'}}
        raw = b'{"receipt":"producer-command-0001"}\n'
        with patch.object(metrics_producer, 'inspect_producer',
                          return_value=(worker, {'container_id': 'c'*64})), \
                self.assertRaisesRegex(ValueError, 'retained native producer identity differs'):
            replay._producer_prefixes(  # pylint: disable=protected-access
                {'producer-commands.jsonl': raw}.__getitem__, proof, None, worker, {})
