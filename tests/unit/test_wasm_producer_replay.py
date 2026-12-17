"""Pure R12 decoder operands and lossless aggregate-value matching."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.benchmarks.wasm_memory import metrics_producer, producer_replay as replay
from modules.software.kube_kata import metrics
from modules.benchmarks import analysis


def _point(scrapes, stamp, *, cpu, memory, pod_start):
    """Decode a fresh scrape, preserving the timestamp even on repeated readings."""
    labels = '{namespace="default",pod="pod",container="app"}' if pod_start else ''
    prefix = 'container_' if pod_start else 'node_'
    lines = (f'{prefix}cpu_usage_seconds_total{labels} {cpu} {stamp//10**6}\n'
             f'{prefix}memory_working_set_bytes{labels} {memory} {stamp//10**6}\n')
    if pod_start:
        lines += f'container_start_time_seconds{labels} {pod_start//10**9}\n'
    ordinal = len(scrapes)+1
    pin = analysis.sha(lines.encode())
    # pylint: disable=protected-access
    scrapes[ordinal] = {'request_time_ns': stamp, 'observed_time_ns': stamp+10**6,
                        'node_uid': 'worker', 'decoder_input_sha256': pin,
                        'series': replay._series(lines.encode(), stamp)}
    return {'timestamp_ns': stamp, 'start_time_ns': pod_start, 'cumulative_cpu': cpu*10**9,
            'memory_bytes': memory, 'synthetic_container_start': False,
            'decoder_input': {'ordinal': ordinal, 'node_uid': 'worker', 'sha256': pin}}


def _phase(timeline, *, conflict=None):
    """Project exact worker and Pod points in milliseconds on an identity test clock."""
    # pylint: disable=protected-access
    start = analysis.timestamp('2026-11-27T09:12:00Z')
    scrapes, selections, observations = {}, {}, []
    worker = {'vm_id': 2, 'runtime_node': 'worker'}
    for attempt, offsets in enumerate(timeline, 1):
        created = f'2026-11-27T09:12:{30+attempt:02d}Z'
        acquired = analysis.timestamp(created)
        bracket = {'before_ns': acquired-1, 'after_ns': acquired+1}
        records = {}
        for name, offset in zip(('worker', 'pod'), offsets, strict=True):
            pod = name == 'pod'
            metadata = {'name': name, 'creationTimestamp': created}
            kib = 2 if conflict == (attempt, name, 'value') else 1
            usage = {'memory': f'{kib}Ki', 'cpu': '0'}
            seconds = 10 + (offset or 0)//1000
            api = records[name] = {'metadata': metadata, 'window': '10s',
                                   'timestamp': f'2026-11-27T09:12:{seconds:02d}Z'}
            if pod:
                metadata['namespace'] = 'default'
                api['containers'] = [{'name': 'app', 'usage': usage}]
            else:
                api['usage'] = usage
            if offset is None:
                continue
            latest = start + 10**10 + offset*10**6
            cpu = 2 if conflict == (attempt, name, 'operand') else 1
            row = {'kind': 'PodMetrics' if pod else 'NodeMetrics', 'name': name,
                   'query_uid': name, 'status': 'recorded_pair', 'storage_created_ns': acquired,
                   'storage_timestamp_ns': latest, 'output_window_ns': 10**10, **usage}
            if pod:
                row.update(namespace='default', container='app')
            for key, stamp in (('latest', latest), ('previous', latest-10**10)):
                row[key] = _point(scrapes, stamp, cpu=cpu, memory=kib*1024,
                                  pod_start=start if pod else 0)
            selections[replay._selection_key(row)] = [(attempt, row)]
        observations.append({'attempt': attempt, 'node_metrics': records['worker'],
            'pod_metrics': {'pod': records['pod']},
            'raw_commands': dict.fromkeys(('node', 'pods', 'free', 'meminfo'), bracket)})
    data = {'clock_capture': {'before_ns': start}, 'node': {'node_uid': 'worker'},
            'pod_uids': {'pod': 'pod'}, 'observations': observations}
    clock = {'samples': [{'attempt': row['attempt'], 'linux_enclosed': True}
                         for row in observations]}
    with (patch.object(analysis, 'validate_causal_clock', return_value=None),
          patch.object(replay, '_clock_range', side_effect=lambda _, a, b: (a, b))):
        return replay._phase(lambda _: b'{}', {'run_id': 'run'}, worker, 'loaded',
            data=data, clock_report=clock, inputs=scrapes, selected=selections,
            created={'pod': {'created_ns': start}})


class WasmProducerReplayTests(unittest.TestCase):
    """Keep exact native time provenance distinct from encoded API fields."""

    def test_exact_points_keep_repeats_and_subsecond_advances(self):
        """A new reply and a new decoder ordinal can still denote the same measurement."""
        phase = _phase([(1100, 3100), (1100, 3100), (1200, 3100), (2100, 4200)])
        self.assertEqual(phase['joint_attempts'], [1, 2, 3, 4])
        self.assertEqual(phase['distinct_joint_points'], {'node/worker': 3, 'pod/pod': 2})

    def test_exact_regression_holds_even_across_excluded_pairs(self):
        """Check each source before the joint filter, including ties on the wire."""
        for points in ([(1100, 3100), (1000, 3100), (2100, 4200)],
                       [(1100, 3100), (None, 3900), (1200, 3200), (2100, 4200)],
                       [(1100, 3100), (None, 3200), (1000, 3300), (2100, 4200)]):
            with self.subTest(points=points), self.assertRaisesRegex(ValueError, 'regressed'):
                _phase(points)

    def test_same_exact_time_requires_matching_operands(self):
        """Equal memory alone cannot excuse different cumulative CPU readings."""
        for conflict in ((2, 'worker', 'value'), (2, 'pod', 'operand')):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, 'conflicting'):
                _phase([(1100, 3100), (1100, 3100), (2100, 4200)], conflict=conflict)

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
            scrapes={1: entry}, created={'created_ns': start}, history={})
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
