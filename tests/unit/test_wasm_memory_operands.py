"""Private R12 matched-window exports retain exact worker and Pod operands."""

# pylint: disable=protected-access
import unittest
from unittest.mock import patch

from modules.benchmarks.wasm_memory import (
    dense_producer_replay, memory_operands, producer_replay,
)


def _metric(name):
    usage = {'memory': '31Ki'}
    row = {'metadata': {'name': name}, 'timestamp': '2026-01-01T12:00:00Z', 'window': '14s'}
    if name == 'worker':
        row['usage'] = usage
    else:
        row['metadata']['namespace'] = 'default'
        row['containers'] = [{'name': 'empty', 'usage': usage}]
    return row


def _point(name, stamp):
    point = {'status': 'phase_enclosed', 'value_attributed': True,
             'request_compatible_ordinals': [3], 'storage_ordinals': [2, 3],
             'latest_timestamp_ns': stamp, 'source_ordinals': {'latest': 2, 'previous': 1},
             'bounds': {'latest': {'metric_owner_raw_ns': [4, 5]}}}
    if name != 'worker':
        point['current_container'] = {'container_id': name+'-container'}
    return point


def _phase(result, name, start):
    pods = {f'p{i}': f'uid-{i}' for i in range(10)} if name == 'loaded' else {}
    data = {'phase': name, 'node': {'boot_id': 'boot', 'node_uid': 'worker-uid'},
            'pod_uids': pods, 'capture_bounds': {'owner_boot_id': 'owner'},
            'clock_capture': {'before_ns': start, 'after_ns': start+50}, 'observations': []}
    verified = {'joint_attempts': [2, 3, 4], 'attempts': []}
    for number in range(1, 5):
        commands = {}
        for offset, role in enumerate(('node', 'pods', 'free', 'meminfo')):
            index = start+number*8+2*offset
            label = f'command-{index:04d}'
            commands[role] = {'receipt': label, 'before_ns': index, 'after_ns': index+1}
            result['artifacts'][label+'.stdout'] = {
                'path': 'benchmark/'+label+'.stdout', 'size': 64, 'sha256': 'sha256:'+'1'*64}
        data['observations'].append({
            'attempt': number, 'raw_commands': commands, 'node_metrics': _metric('worker'),
            'pod_metrics': {pod: _metric(pod) for pod in pods},
            'free_raw': 'total used free shared buff/cache available\nMem: 100 40 30 1 30 55\n',
            'free_memory_bytes': 30,
            'meminfo_raw': 'MemTotal: 98 kB\nMemFree: 29 kB\nMemAvailable: 54 kB\n'})
        stamp = 100 if number < 4 else 200
        values = {'node/worker': _point('worker', stamp)}
        values.update({'pod/'+pod: _point(pod, stamp) for pod in pods})
        verified['attempts'].append({'attempt': number, 'linux_enclosed': True, 'values': values})
    return data, verified


class MemoryOperandTests(unittest.TestCase):
    """Test only the projection after native replay and the public failure boundary."""

    def setUp(self):
        self.result = {'run_id': 'run', 'resolved_inputs': {'arm': 'runc-python', 'pods': 10},
                       'placements': [{'role': 'worker', 'runtime_node': 'worker'}],
                       'artifacts': {}, 'acceptance': {'passed': True}}
        self.data, self.phases = {}, {}
        for phase, start in [('baseline', 1), ('loaded', 100)]:
            self.data[phase], self.phases[phase] = _phase(self.result, phase, start)

    def rows(self):
        """Project the same phases used in the two private replay paths."""
        return memory_operands._rows(self.result, self.data, self.phases, 'job')

    def test_exact_joint_rows_keep_repeated_observations(self):
        """Never count a repeated timestamp as a second distinct measurement."""
        rows = self.rows()
        self.assertEqual(len(rows), 42)
        self.assertEqual([row['attempt'] for row in rows if row['kind'] == 'linux-worker'],
                         [2, 3, 4, 2, 3, 4])
        self.assertEqual(rows[0]['free_bytes'],
                         {'total': 100, 'free': 30, 'used': 40, 'available': 55})
        self.assertEqual(rows[0]['meminfo_original']['MemAvailable'], {'text': '54', 'unit': 'kB'})
        self.assertEqual(rows[1]['memory_quantity'], '31Ki')
        self.assertEqual(rows[1]['producer_latest_timestamp_ns'], 100)
        self.assertEqual(rows[3]['producer_latest_timestamp_ns'], 100)
        pods = [row for row in rows if row['kind'] == 'kubernetes-pod-container']
        self.assertEqual(len(pods), 30)
        self.assertTrue(all(row['phase'] == 'loaded' for row in pods))
        self.assertEqual(pods[0]['job_uid'], 'job')
        self.assertEqual(pods[0]['pod_uid'], 'uid-0')
        self.assertEqual(pods[0]['native_container_id'], 'p0-container')
        self.assertEqual(pods[0]['request_compatible_ordinals'], [3])
        self.assertEqual(pods[0]['phase_owner_raw_ns'], [100, 150])
        self.assertEqual(pods[0]['worker_node_uid'], 'worker-uid')
        self.assertEqual(pods[0]['producer_bounds']['latest']['metric_owner_raw_ns'], [4, 5])

    def test_command_metadata_cannot_override_response_identity(self):
        """Use pin fields from the authenticated manifest only."""
        row = self.data['baseline']['observations'][1]['raw_commands']['free']
        row.update(path='elsewhere', size=0, sha256='wrong')
        pin = self.rows()[0]['free_response']
        self.assertEqual(pin['path'], 'benchmark/'+row['receipt']+'.stdout')
        self.assertEqual(pin['sha256'], 'sha256:'+'1'*64)
        self.assertEqual(pin['size'], 64)
        self.assertEqual(pin['before_ns'], row['before_ns'])

    def test_free_field_order_and_meminfo_ambiguity_hold(self):
        """Only report fields from a known Linux layout."""
        sample = self.data['loaded']['observations'][-1]
        with patch.dict(sample, free_raw=sample['free_raw'].replace('total used', 'used total')):
            with self.assertRaisesRegex(ValueError, 'free'):
                self.rows()
        with patch.dict(sample, meminfo_raw=sample['meminfo_raw']+'MemTotal: 1 kB\n'):
            with self.assertRaisesRegex(ValueError, 'meminfo'):
                self.rows()

    def test_incomplete_or_duplicate_joint_attempt_is_rejected(self):
        """No partial table escapes a missing or held final Pod."""
        attempt = self.phases['loaded']['attempts'][-1]
        with patch.dict(attempt['values']['pod/p9'], status='held'):
            with self.assertRaises(ValueError):
                self.rows()
        for attempts in ([2, 2, 4], [2, 3, 5]):
            with self.subTest(attempts=attempts), patch.dict(
                    self.phases['loaded'], joint_attempts=attempts):
                with self.assertRaises(ValueError):
                    self.rows()

    def test_terminal_hold_or_output_exhaustion_never_yields_rows(self):
        """Validate acceptance and charge the complete serialized output."""
        with patch.dict(self.result['acceptance'], passed=False):
            with self.assertRaisesRegex(ValueError, 'acceptance'):
                self.rows()
        with patch.object(memory_operands, '_LIMIT', 4096):
            with self.assertRaisesRegex(ValueError, 'budget'):
                self.rows()

    def test_failed_authentication_never_exposes_partial_ledger(self):
        """Both entry points keep the default failure report with the option enabled."""
        for module in (producer_replay, dense_producer_replay):
            with self.subTest(module=module.__name__):
                held = module.replay('missing-bundle', include_operands=True)
                self.assertEqual(held, module.replay('missing-bundle'))
                self.assertEqual(held['status'], 'held')
                self.assertNotIn('operands', held)
                self.assertFalse(held['scientific_qualified'])
