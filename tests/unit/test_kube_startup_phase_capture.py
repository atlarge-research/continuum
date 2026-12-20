"""Trace capture on the two assigned workers and replay without guest access."""

# pylint: disable=missing-function-docstring
from base64 import b64decode, b64encode
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import execution, result_bundle
from modules.benchmarks.empty import clock, trace
from modules.benchmarks.empty_kata import trace as kata
from modules.benchmarks.kube_startup import phase_capture
from modules.benchmarks.kube_startup.descriptor import IMAGE_PINS, resolve_options
from modules.benchmarks.kube_startup.replay import replay
from tests.unit import kube_startup_phase_fixtures as phases
from tests.unit.test_kube_startup_scaling import ScaledWire
from tests.unit.test_mem_usage_replay import MovedResult
from tests.unit.test_stress_inputs import replace_artifact


def _run():
    guests = [SimpleNamespace(vm_id=i, name=f'cloud{i}_owner', ip=f'10.10.0.{i}') for i in (2, 3)]
    deployment = SimpleNamespace(known_hosts=Path('/instance/.continuum/ssh/known_hosts'),
                                 ssh_key=Path('/instance/.continuum/ssh/id_rsa_continuum'))
    workers = {g.name.replace('_', ''): SimpleNamespace(guest=g, boot=f'boot-{g.vm_id}')
               for g in guests}
    return SimpleNamespace(directory=Path('fixture'), deployment=deployment, workers=workers,
                           save={}.setdefault,
                           node_identities={g.vm_id: {'uid': f'node-{g.vm_id}'} for g in guests})


def _observer(run, worker):
    guest = worker.guest
    node = run.node_identities[guest.vm_id]['uid']
    return phases.observer(run.deployment, guest, node, worker.boot, run.directory.name)


def _records(run):
    return {'origin': {'before_ns': 500000000, 'after_ns': 500000400, 'monotonic_ns': 123},
            'end_ns': 8000000000, 'workers': {
                name: _observer(run, worker) for name, worker in run.workers.items()}}


class StartupPhaseClockTests(unittest.TestCase):
    """Check both foreground peers through success and partial startup."""

    def test_arm_both_and_keep_foreground_stops(self):
        run = _run()
        with patch.object(clock, 'Window') as make:
            def finish():
                save = make.call_args.args[3]
                for worker in run.workers.values():
                    data = _observer(run, worker)
                    save('clock-'+data['clock_id']+'.json', canonical_json(data))

            make.return_value.finish.side_effect = finish
            with patch.object(phase_capture, 'raw_time', return_value=8000000000):
                with phase_capture.observe(run) as data:
                    make.return_value.start.assert_called_once_with()
                    data['origin'] = _records(run)['origin']
            make.return_value.finish.assert_called_once_with()
            self.assertTrue(make.call_args.kwargs['resource'])
            self.assertEqual(len(make.call_args.args[1]), 2)
        self.assertEqual(_records(run), data)
        self.assertEqual(phase_capture.clocks(run, data, 123).keys(), run.workers.keys())

    def test_partial_launch_and_interruption_still_close_the_window(self):
        for start in (True, False):
            with self.subTest(start=start), patch.object(clock, 'Window') as make:
                if start:
                    make.return_value.start.side_effect = ValueError('second worker failed')
                with self.assertRaisesRegex(ValueError, 'worker failed'):
                    with phase_capture.observe(_run()):
                        self.assertFalse(start)
                        raise ValueError('worker failed during submit')
                make.return_value.finish.assert_called_once_with()

    def test_oversized_clock_is_retained_and_primary_error_survives_failed_finish(self):
        run = _run()
        receipts = {}
        run.save = receipts.setdefault
        with patch.object(clock, 'Window') as make:
            def finish():
                save = make.call_args.args[3]
                save('clock-node-3.json', b' '*(2*1024**2+1))

            make.return_value.finish.side_effect = finish
            with self.assertRaisesRegex(ValueError, 'too large'):
                with phase_capture.observe(run):
                    pass
            self.assertIn('clock-node-3.json', receipts)
            make.return_value.start.side_effect = TimeoutError('clock startup')
            with self.assertRaisesRegex(TimeoutError, 'clock startup') as failure:
                with phase_capture.observe(run):
                    self.fail('second clock failed')
            self.assertIn('Startup clock cleanup failed: ValueError', failure.exception.__notes__)

    def test_mixed_workers_boot_or_owner_and_open_intervals(self):
        run = _run()
        source = _records(run)
        for key, wrong in (('boot_id', 'other'), ('run_id', 'different'),
                           ('node_uid', 'node-2'), ('argv', ['different']),
                           ('returncode', False), ('clock_id', 'node-2')):
            data = deepcopy(source)
            data['workers']['cloud3owner'][key] = wrong
            with self.subTest(key=key), self.assertRaises(ValueError):
                phase_capture.clocks(run, data, 123)
        for field in ('before_ns', 'after_ns', 'monotonic_ns', 'end_ns', 'owner', 'missing'):
            data = deepcopy(source)
            if field == 'owner':
                worker = data['workers']['cloud2owner']
                worker['reference']['boot_id'] = worker['owner_boot_id_after'] = 'another'
            elif field == 'missing':
                del data['workers']['cloud3owner']
            elif field == 'end_ns':
                data[field] = 9000000101
            else:
                data['origin'][field] = 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                phase_capture.clocks(run, data, 123)


class StartupCaptureTests(unittest.TestCase):
    """Separate retained phase evidence from the two Jobs and their cleanup."""

    def test_only_opt_in_two_worker_strong_inputs(self):
        config = {'runtime': 'runc', 'pods': 100, 'sleep_time': 120,
                  'image_pins': {'worker': IMAGE_PINS['runc']}}
        self.assertEqual(resolve_options(config, 'test', 'config'), config)
        for option in ({'phase_capture': 1}, {'phase_capture': False},
                       {'phase_capture': True, 'sleep_time': 60},
                       {'phase_capture': True, 'pods': 50, 'sleep_time': 60}):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, 'phase capture'):
                resolve_options({**config, **option}, 'test', 'config')

    def test_capture_and_export_failures_are_distinct_from_cleanup(self):
        for name in ('collect', '_worker_traces'):
            with (self.subTest(phase=name), TemporaryDirectory() as tmp,
                  patch.object(phase_capture, name, side_effect=ValueError('no trace'))):
                wire = ScaledWire(Path(tmp), 2, arm='kata-qemu')
                result = wire.publish(failure=True)
                self.assertEqual(result['outcome'], {'status': 'execution_failed',
                                                      'detail': 'no trace'})
                self.assertEqual(result['workload_cleanup']['status'], 'succeeded')
                for vm in (2, 3):
                    self.assertIn(f'clock-node-{vm}.json', result['artifacts'])
                self.assertEqual(len(wire.deleted), 2)
                self.assertEqual([len(h.native.absences) for h in wire.hosts.values()], [100, 100])
                self.assertEqual('startup.json' in result['artifacts'], name == '_worker_traces')
                self.assertEqual(replay(wire.root)['status'], 'held')

    def test_only_missing_anchors_are_retried_and_not_past_four_passes(self):
        real = phases.trace_reply
        searches = []
        for failures in (3, 4):
            searches.clear()

            def read(host, path, limit=failures):
                if not path.endswith('?raw=true'):
                    searches.append(path)
                    if path == searches[0] and searches.count(path) <= limit:
                        return b'{"data":[]}'
                return real(host, path)

            with (self.subTest(failures=failures), TemporaryDirectory() as tmp,
                  patch.object(phases, 'trace_reply', read)):
                wire = ScaledWire(Path(tmp), 2, arm='kata-qemu')
                result = wire.publish(failure=failures == 4)
                self.assertEqual(searches.count(searches[0]), 4)
                self.assertEqual(len(searches)-len(set(searches)), 3)
                self.assertEqual(result['workload_cleanup']['status'], 'succeeded')
                if failures == 4:
                    self.assertIn('Missing startup trace anchors', result['outcome']['detail'])
                    self.assertEqual(replay(wire.root)['status'], 'held')
                else:
                    self.assertEqual(replay(wire.root)['status'], 'startup_observation_verified')

    def test_reused_trace_on_second_worker_fails_even_with_its_own_anchor(self):
        original = phases.trace_reply
        first = []

        def read(host, path):
            if path.endswith('?raw=true'):
                return original(host, path)
            doc = decode_json(original(host, path))
            item, = doc['data']
            if not first:
                first.append(item['traceID'])
            if host.run.worker.vm_id == 3 and len(host.traces) == 1:
                item['traceID'] = item['spans'][0]['traceID'] = first[0]
                host.traces[first[0]] = canonical_json(doc)
            return canonical_json(doc)

        with TemporaryDirectory() as tmp, patch.object(phases, 'trace_reply', read):
            wire = ScaledWire(Path(tmp), 2, arm='kata-fc')
            result = wire.publish(failure=True)
            self.assertEqual(result['workload_cleanup']['status'], 'succeeded')
            self.assertIn('reused startup trace', result['outcome']['detail'])
            self.assertEqual(replay(wire.root)['status'], 'held')

    def test_failed_cleanup_cannot_trigger_trace_export(self):
        with TemporaryDirectory() as tmp, patch.object(phase_capture, '_worker_traces') as export:
            wire = ScaledWire(Path(tmp), 2, arm='kata-fc')
            last = wire.hosts['cloud3operator'].native
            last.live.add(next(iter(last.rows.values()))[5]['shim']['pid'])
            result = wire.publish(failure=True)
            self.assertEqual(result['workload_cleanup']['status'], 'failed')
            export.assert_not_called()


class StartupPhaseReplayTests(MovedResult):
    """Substitute one rehashed native stream without changing the enclosing receipt policy."""

    reader = staticmethod(replay)

    def setUp(self):
        # pylint: disable-next=consider-using-with
        root = Path(self.enterContext(TemporaryDirectory()))
        self.move(ScaledWire(root, 2, arm='kata-qemu'))
        for target, name in ((clock, 'Window'), (execution, 'capture')):
            self.enterContext(patch.object(target, name, side_effect=AssertionError('live replay')))
        self.enterContext(patch('time.sleep', side_effect=AssertionError('real wait')))
        verified = self.reader(self.root)
        self.assertEqual(verified['status'], 'startup_observation_verified', verified)
        self.assertEqual(verified['native_commands'], len(self.commands))
        self.assertEqual(len(verified['measurement']['pod_names']), 100)
        self.assertEqual([len(h.traces) for h in self.wire.hosts.values()], [50, 50])

    def _outputs(self, program, vm=3):
        return [r['receipt']+'.stdout' for r in self.commands if r['vm_id'] == vm
                and r['argv'][-1] == program]

    def _journal(self, vm=3):
        role, = [r['receipt']+'.stdout' for r in self.commands
                 if r['vm_id'] == vm and len(r['argv']) > 5
                 and r['argv'][5].startswith('--cursor=')]
        return role

    def test_rotated_cursor_kubelet_generation_logs_and_owner_origin(self):
        journal = self._journal()
        self.reject(journal, self.raw(journal).split(b'\n', 1)[1])
        process = self._outputs(trace.NATIVE)[-1]
        record = decode_json(self.raw(process))
        self.reject(process, canonical_json(dict(record, start_ticks=90)))
        logs = self._outputs(phase_capture.START_LOG_BATCH)[0]
        self.reject(logs, self.raw(self._outputs(phase_capture.START_LOG_BATCH, 2)[0]))
        changed = decode_json(self.raw(logs))
        changed['logs'][0]['data'] = ''
        self.reject(logs, canonical_json(changed))
        self.reject('clock-node-2.json', self.raw('clock-node-3.json'))
        startup = decode_json(self.raw('startup.json'))
        startup['phase_clocks']['origin']['monotonic_ns'] += 1
        self.reject('startup.json', canonical_json(startup))

    def test_retained_cursor_cannot_cover_empty_bad_or_foreign_journal(self):
        role = self._journal()
        first, rest = self.raw(role).split(b'\n', 1)
        wrong_pid = dict(decode_json(rest), _PID='2100')
        for tail in (b'\n', b'bad\n', self.raw(self._journal(2)).split(b'\n', 1)[1],
                     canonical_json(wrong_pid)+b'\n'):
            with self.subTest(tail=tail):
                self.reject(role, first+b'\n'+tail)

    def test_foreign_container_in_same_search_or_raw_trace(self):
        reads = self._outputs(kata.R04_RAW_TRACES)
        for role in (reads[0], reads[-1]):
            with self.subTest(role=role):
                batch = decode_json(self.raw(role))
                reply = batch['responses'][0]
                doc = decode_json(b64decode(reply['body']))
                spans = doc['data'][0]['spans']
                other = deepcopy(spans[0])
                other['spanID'] = 'f'*16
                for tag in other['tags']:
                    if tag['key'] in ('container_id', 'sandbox_id'):
                        tag['value'] = 'f'*64
                spans.append(other)
                reply['body'] = b64encode(canonical_json(doc)).decode()
                self.reject(role, canonical_json(batch))

    def test_reject_extra_unrelated_reassigned_or_changed_trace(self):
        reads = self._outputs(kata.R04_RAW_TRACES)
        self.assertEqual(len(reads), 8)
        role = reads[-1]
        batch = decode_json(self.raw(role))
        source = decode_json(b64decode(batch['responses'][0]['body']))
        for fault in ('extra', 'wrong container', 'different trace', 'missing',
                      'duplicate key', 'oversized body'):
            with self.subTest(fault=fault):
                trace_doc = deepcopy(source)
                row = trace_doc['data'][0]
                span = row['spans'][0]
                if fault == 'extra':
                    trace_doc['data'].append({'traceID': 'f'*32, 'spans': []})
                elif fault == 'wrong container':
                    span['tags'][0]['value'] = '0'*64
                elif fault == 'different trace':
                    row['traceID'] = span['traceID'] = 'e'*32
                elif fault == 'missing':
                    trace_doc['data'] = []
                raw = canonical_json(trace_doc)
                if fault == 'oversized body':
                    raw += b' '*1024**2
                if fault == 'duplicate key':
                    raw = b'{"data":[],'+raw[1:]
                batch['responses'][0]['body'] = b64encode(raw).decode()
                self.reject(role, canonical_json(batch))

    def test_large_journal_and_raw_trace_batch_fit_the_capture_window(self):
        role = self._journal()
        original = self.raw(role)
        last = decode_json(original.splitlines()[-1])
        more = b''.join(canonical_json({**last, '__CURSOR': str(i), 'MESSAGE': 'x'*1024})+b'\n'
                        for i in range(2048))
        replace_artifact(self.root, self.result, role, original+more)
        role = self._outputs(kata.R04_RAW_TRACES)[4]
        batch = decode_json(self.raw(role))
        for row in batch['responses']:
            raw = b64decode(row['body'])+b' '*100_000
            row['body'] = b64encode(raw).decode()
        self.assertGreater(len(canonical_json(batch)), 2*1024**2)
        replace_artifact(self.root, self.result, role, canonical_json(batch))
        (self.root/'result.json').write_bytes(canonical_json(self.result)+b'\n')
        report = self.reader(self.root)
        self.assertEqual(report['status'], 'startup_observation_verified', report)

    def test_big_streams_only_for_the_admitted_commands(self):
        limit = 2*1024**2
        process = self._outputs(trace.NATIVE)[0]
        self.reject(process, self.raw(process)+b' '*limit)
        self.reject(process.replace('.stdout', '.stderr'), b' '*(limit+1))
        saved = deepcopy(self.result)
        reads = self._outputs(kata.R04_RAW_TRACES)
        for labels in (reads[:1], reads):
            for role in labels:
                saved['artifacts'][role]['size'] = 32*1024**2+int(len(labels) == 1)
            with (patch.object(result_bundle, '_read_manifest', return_value=saved),
                  patch.object(result_bundle, '_validate_receipt',
                               side_effect=AssertionError('hashed oversized artifacts'))):
                self.assertEqual(self.reader(self.root)['status'], 'held')
