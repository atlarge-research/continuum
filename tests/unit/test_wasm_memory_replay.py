"""Exercise stock and private memory replay with independently sealed response sequences."""

# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
from base64 import b64decode, b64encode
from copy import deepcopy
import gzip
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis
from modules.benchmarks.empty import clock
from modules.benchmarks.wasm_memory import (
    dense_memory_replay, dense_producer_replay, memory_clock, memory_membership, metrics_producer,
    producer_replay, replay, runtime,
)
from tests.unit.empty_clock_fixtures import observation
from tests.unit.test_wasm_memory_clock import sealed_memory_bundle
from tests.unit.test_wasm_memory_membership import frames
from tests.unit.wasm_memory_fixtures import (
    UID, WasmRuntimeCase, binding_fixture, job_reply, pod_reply,
)
from tests.unit.test_wasm_startup_replay import (
    _bindings, _nodes, _profile, _repin, _replay_root, _seal,
)

SECOND = 10**9
EPOCH = analysis.timestamp('2026-11-26T00:00:00Z')


def _observer(run, phase, base):
    peer = observation('node-2', run.nodes[2]['node_uid'], UID)
    peer.update(run_id=run.directory.name, argv=clock.observer_argv(run.deployment, run.worker),
                stderr_encoding='base64')
    for index, row in enumerate(peer['samples']):
        elapsed = (170 if phase == 'loaded' and index == 9 else 10*index)*SECOND
        row.update(before_ns=base+elapsed+100, after_ns=base+elapsed+200)
        reply = json.loads(row['response'])
        row['response'] = json.dumps({**reply, 'wall_ns': EPOCH+base+elapsed})+'\n'
    peer['final']['wall_ns'] = EPOCH+base+(175 if phase == 'loaded' else 100)*SECOND
    peer['final_raw'] = json.dumps(peer['final'])+'\n'
    role = phase+'-clock-node-2.json'
    raw = run.save(role, canonical_json(peer))
    return {'path': 'benchmark/'+role, 'bytes': len(raw), 'sha256': analysis.sha(raw)}


def _sample_inputs(run, pods, second):
    minutes = 4 if pods else 0
    metric = {'timestamp': f'2026-11-26T00:{minutes:02d}:{second:02d}Z', 'window': '5s'}
    usage = {'memory': '200Ki', 'cpu': '1m'}
    worker = runtime.shared._hostname(run.worker)
    yield {'items': [{**metric, 'metadata': {'name': worker}, 'usage': usage}]}
    yield {'items': [{**metric, 'metadata': {'name': pod['metadata']['name'],
                                             'namespace': 'default'},
                      'containers': [{'name': 'empty', 'usage': usage}]} for pod in pods]}
    yield b'total used free shared buff/cache available\nMem: 1000 200 500 0 300 700\n'
    yield b'MemTotal: 1000 kB\nMemFree: 500 kB\nMemAvailable: 700 kB\n'


def _phase(run, phase, baseline_retries=1):
    """Retain the first lagging loaded read and two complete readings in both phases."""
    loaded = phase == 'loaded'
    base = 240*SECOND if loaded else 0
    run.node_identities()
    if run.membership is not None:
        run.membership.snapshot(phase)
    names = set(run.pod_uids) if loaded else set()
    observations = []
    worker = runtime.shared._hostname(run.worker)
    timer = memory_clock.PhaseClock(run, phase)
    ticks = (30, 42, 54, 66, 78) if run.dense_producer else (30, 42, 54)
    for index, owner in enumerate(ticks if loaded else (42, 54)):
        if loaded:
            run.memory_sample_checkpoint()
        start = base+owner*SECOND
        retries = baseline_retries if not loaded and index == 0 else 0
        before = start-retries*SECOND
        stamps = [tick+offset for tick in range(before, start, SECOND) for offset in (0, 1)]
        stamps.extend(range(start, start+8))
        with patch.object(timer, 'stamp', side_effect=stamps):
            row = run.memory_attempt(names, worker, timer.measure)
        if row:
            row.update(raw_commands=deepcopy(timer.commands), attempt=index+1,
                       capture_before={'wall_ns': EPOCH+before, 'monotonic_ns': before},
                       capture_after={'wall_ns': EPOCH+start+10, 'monotonic_ns': start+10})
            observations.append(row)
        if loaded:
            run.memory_sample_checkpoint()
    start = base+5*SECOND
    end = start+run.memory_sample_contract(phase)[0]*SECOND
    bounds = {'owner_boot_id': 'owner-boot', 'monotonic_start_ns': start,
              'wall_start_ns': EPOCH+start, 'monotonic_end_ns': end, 'wall_end_ns': EPOCH+end}
    capture = {'before_ns': start, 'after_ns': end, 'reference': memory_clock.RAW_CLOCK,
               'clock': _observer(run, phase, base), 'errors': []}
    run.save_samples(phase, bounds, capture, observations, stop={})
    run.node_identities()


def _responses(run):
    job = job_reply(run)
    job['metadata'].update(namespace='default', resourceVersion='created')
    pods = [pod_reply(run, i) for i in range(10)]
    for index, pod in enumerate(pods):
        pod.update(kind='Pod', apiVersion='v1')
        pod['metadata']['resourceVersion'] = f'initial-{index}'
        pod['spec']['nodeName'] = runtime.shared._hostname(run.worker)
    empty, ready = {'items': []}, {'items': pods}
    nodes = _nodes(run)

    def listings(phase):
        for resource, (_, api, kind) in memory_membership.RESOURCES.items():
            items = [job] if resource == 'jobs' else pods
            yield {'kind': kind+'List', 'apiVersion': api,
                   'metadata': {'resourceVersion': phase+'-list'},
                   'items': [] if phase == 'baseline' else items}

    yield nodes
    yield b'Pulled'
    yield {'status': {'id': run.config_digest, 'repoDigests': [run.reference]}}
    yield nodes
    yield from listings('baseline')
    yield empty  # The first baseline Node metrics poll needs a retry.
    for second in (35, 46):
        yield from _sample_inputs(run, [], second)
    yield from (nodes, b'', empty, job, job, ready)
    yield from _bindings(run, pods)
    yield from (job, ready, frames(('ADDED', job)), frames(('ADDED', pods[0])), nodes)
    yield from listings('loaded')
    for second in (20, 35, 46):
        yield from (job, ready)
        yield from _sample_inputs(run, pods[:-1] if second == 20 else pods, second)
        yield from (job, ready)
    yield from (nodes, job, ready, nodes)
    yield from _bindings(run, pods)
    yield from (job, ready, nodes)
    yield from listings('final')
    yield from (job, job, b'', empty, empty, {'containers': []},
                {'boot_id': UID, 'absent': True, 'alive': []})
    yield frames(('DELETED', job))
    yield frames(*[('DELETED', pod) for pod in pods])


def _bundle(root, *, producer=False, corrupt=False):
    source = _profile(root/'profile', memory=True, producer=producer)
    scope = replay._workload(source, memory_pass=True, ten_producer=producer)
    run = runtime._Run(**scope, memory=True)
    run.directory = root/run.directory
    run.directory.mkdir(mode=0o700)
    (run.directory/'benchmark').mkdir(mode=0o700)
    run.membership = memory_membership.Capture(run)
    times = (1, 2, 205, 228, 229, 238, 239, 420, 421, 425, 435, 436)
    stamps = (sec*SECOND+offset for sec in times for offset in range(2))
    responses = ((0, row if isinstance(row, bytes) else canonical_json(row), b'')
                 for row in _responses(run))
    with (patch.object(run, '_capture', side_effect=responses),
          patch.object(run, '_pause'),
          patch.object(run, 'memory_samples', side_effect=lambda phase: _phase(run, phase)),
          patch.object(memory_membership, 'owner_boot', return_value='owner-boot'),
          patch.object(run.membership, '_stamp', side_effect=stamps)):
        run.record_protocol(source.result['resolved_inputs'])
        run.node_identities()
        run.pre_pull()
        run.snapshot('baseline')
        run.execute()
        run.node_identities()
        run.membership.snapshot('final')
        run.cleanup(require_delete=True)
        run.membership.finish()
    if producer:
        _producer_reads(run, corrupt=corrupt)
    return _seal(run, source)


def _inspect(_call, _controller, worker, _reference, _option):
    return worker, {'container_id': 'c'*64, 'node': worker.name.replace('_', ''),
                    'pid': 12, 'mount': '/mount', 'path': '/tmp/selection'}


def _producer_reads(run, *, corrupt):
    """Emit the two framed mounted reads separately from the native ledger."""
    identity = run.nodes[run.worker.vm_id]
    body = b'node_memory_working_set_bytes 7 11\n'
    compressed = gzip.compress(body)
    if corrupt:
        compressed = compressed[:10]+b'\x07'+compressed[11:]
    source = {'node': run.worker.name.replace('_', ''), 'node_uid': identity['node_uid'],
              'endpoint': f'https://{run.worker.ip}:10250/metrics/resource',
              'http_status': 200, 'request_time_ns': 1, 'observed_time_ns': 2,
              'decoder_input_bytes': len(body), 'decoder_input_sha256': analysis.sha(body),
              'decoder_input_gzip': b64encode(compressed).decode(), 'status': 'decoder_input'}
    prefix = b''
    snapshots = {}
    option = {runtime.R12_DENSE_400_OPTION: True} if run.dense_400 else {}
    dense = metrics_producer.DenseCapture(run, '', option) if run.dense_producer else None
    for ordinal, stage, start in ((1, 'before', 100), (2, 'after', 418*SECOND)):
        prefix += canonical_json(dict(source, ordinal=ordinal))+b'\n'
        frame = {'boot_id': identity['boot_id'], 'pid': 12, 'start_ticks': 1, 'writer_fd': 3,
                 'device': 4, 'inode': 5, 'prefix_bytes': len(prefix), 'size_after': len(prefix),
                 'sha256': analysis.sha(prefix), 'raw_ns': [start, start+1],
                 'realtime_ns': [EPOCH+start, EPOCH+start+1]}
        raw = canonical_json(frame)+b'\n'+prefix
        with (patch.object(run, '_capture', return_value=(0, raw, b'')),
              patch.object(metrics_producer, 'inspect_producer', _inspect),
              patch.object(metrics_producer, 'owner_boot', return_value='owner-boot'),
              patch.object(metrics_producer.time, 'clock_gettime_ns',
                           side_effect=[start, start+2])):
            if dense:
                dense.observe(stage)
            else:
                snapshots[stage] = metrics_producer.capture(run, '', {})
    if dense:
        summary = dense.receipt()
    else:
        summary = metrics_producer.reconcile(snapshots['before'], snapshots['after'])
    run.save(metrics_producer.DENSE_ROLE, canonical_json(summary), producer=True)


def _original_loaded(data):
    data.update(requested_duration_seconds=110, max_attempts=16)
    for key, start, end in (('clock_capture', 'before_ns', 'after_ns'),
                            ('capture_bounds', 'monotonic_start_ns', 'monotonic_end_ns'),
                            ('capture_bounds', 'wall_start_ns', 'wall_end_ns')):
        data[key][end] = data[key][start]+110*SECOND


class PrivateMemoryReplayTests(unittest.TestCase):
    def setUp(self):
        root = _replay_root(self)
        self.directory = _bundle(root, producer=True).rename(root/'relocated')
        self.enterContext(patch.object(metrics_producer, 'inspect_producer', _inspect))

    def test_only_the_private_reader_can_use_the_native_history(self):
        self.assertEqual(replay.memory(self.directory)['status'], 'held')
        with self.assertRaisesRegex(ValueError, 'private producer'):
            dense_memory_replay.stock_inputs(self.directory)
        # Isolate native and producer custody. The fixture records no actual selections.
        report = producer_replay.replay(self.directory, include_operands=True)
        self.assertIn('fewer than two distinct', str(report['holds']))
        self.assertNotIn('operands', report)
        self.assertEqual(report['membership']['loaded_running'], 10)
        self.assertEqual(report['decoder_inputs'], 2)
        with patch.object(producer_replay, '_phase',
                          return_value={'distinct_joint_points': {'worker': 2}}):
            inputs, nodes, report = producer_replay.producer_inputs(self.directory)
        self.assertEqual(report['holds'], [])
        self.assertEqual((inputs.count, len(nodes), report['run_id']), (10, 2, UID))

    def _held(self, changes, reason):
        with _repin(self.directory, changes):
            inputs, nodes, report = producer_replay.producer_inputs(
                self.directory, include_operands=True)
        self.assertIsNone(inputs)
        self.assertIsNone(nodes)
        self.assertEqual(report['status'], 'held')
        self.assertNotIn('operands', report)
        self.assertIn(reason, str(report['holds']))

    def test_quarantined_stock_samples_cannot_enter_the_private_projection(self):
        root = _replay_root(self)
        sealed_memory_bundle(root, 'loaded', 'quarantine_valid', (110, 16), arm='crun-wasmtime')
        loaded = memory_clock.replay(root, 'loaded')
        self.assertEqual(loaded['holds'], [])
        self.assertEqual(loaded['joint_attempts'], [3, 4])
        self.assertTrue(loaded['metrics_quarantine'])
        original = replay._stock_phases

        def phases(run, report):
            original(run, report)
            report['phases']['loaded'] = loaded

        with (patch.object(replay, '_stock_phases', phases),
              patch.object(producer_replay, '_phase',
                           return_value={'distinct_joint_points': {'worker': 2}}) as projection):
            inputs, nodes, report = producer_replay.producer_inputs(self.directory)
        self.assertEqual(report['status'], 'held')
        projection.assert_not_called()
        self.assertIsNone(inputs)
        self.assertIsNone(nodes)
        self.assertIn('quarantined', str(report['holds']))

    def test_both_prefixes_precede_membership_lists(self):
        role = metrics_producer.DENSE_ROLE
        summary = replay.Inputs(self.directory).document(role)
        for key, late in [('before', 2*SECOND), ('after', 421*SECOND)]:
            changed = deepcopy(summary)
            changed[key]['owner_raw_ns'] = [late, late+1]
            self._held({role: canonical_json(changed)}, 'membership lists')

    def test_the_second_read_includes_bytes_seen_during_the_first_read(self):
        inputs = replay.Inputs(self.directory)
        role = metrics_producer.DENSE_ROLE
        summary = inputs.document(role)
        first = summary['before']['command']+'.stdout'
        raw, body = inputs.read(first).split(b'\n', 1)
        header = analysis.decode(raw)
        size = summary['after']['prefix_bytes']
        # A writer can append during the first read. A smaller later file loses that tail.
        for observed, reason in [(size, 'fewer than two distinct'), (size+1, 'producer shrank')]:
            header['size_after'] = summary['before']['size_after'] = observed
            with self.subTest(observed=observed):
                self._held({first: canonical_json(header)+b'\n'+body,
                            role: canonical_json(summary)}, reason)

    def test_copied_producer_identity_must_match_the_native_inspection(self):
        role = metrics_producer.DENSE_ROLE
        summary = replay.Inputs(self.directory).document(role)
        summary['producer']['container_id'] = 'e'*64
        self._held({role: canonical_json(summary)}, 'producer snapshot differs')

    def test_corrupt_deflate_stream_holds_the_entire_result(self):
        path = _bundle(_replay_root(self), producer=True, corrupt=True)
        report = producer_replay.replay(path, include_operands=True)
        self.assertEqual(report['status'], 'held')
        self.assertIn('invalid block type', str(report['holds']))
        self.assertNotIn('operands', report)

    def test_native_application_worker_and_teardown_must_survive_replay(self):
        inputs = replay.Inputs(self.directory)
        rows = [analysis.decode(line) for line in inputs.read('commands.jsonl').splitlines()]
        app, *_ = [row for row in rows if row['argv'][:4] == ['sudo', '-n', 'crictl', 'inspect']]
        role = app['receipt']+'.stdout'
        raw = inputs.document(role)
        raw['status']['labels']['io.kubernetes.pod.name'] = 'another'
        self._held({role: canonical_json(raw)}, 'application labels')
        role = 'command-0001.stdout'
        raw = inputs.document(role)
        raw['items'][1]['status']['daemonEndpoints']['kubeletEndpoint']['Port'] = 10251
        self._held({role: canonical_json(raw)}, 'kubelet port')
        inventory, = (row for row in rows
                      if row['argv'] == ['sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json'])
        self._held({inventory['receipt']+'.stdout': b'{"containers":null}'},
                   'invalid worker CRI container inventory')
        self._held({'cleanup.json': b'{}'}, 'artifact differs: benchmark/cleanup.json')


class MemoryReplayTests(unittest.TestCase):
    def setUp(self):
        root = _replay_root(self)
        self.directory = _bundle(root).rename(root/'relocated')

    def test_reconstruct_both_phases_and_every_command_without_owner_or_guests(self):
        with (patch.object(runtime.execution, 'capture', side_effect=AssertionError),
              patch.object(runtime.time, 'sleep', side_effect=AssertionError),
              patch.object(runtime, 'owner_boot', side_effect=AssertionError),
              patch.object(memory_clock, 'PhaseClock', side_effect=AssertionError),
              patch.object(memory_membership, 'Capture', side_effect=AssertionError),
              patch.object(runtime._Run, '_write', side_effect=AssertionError)):
            result = replay.memory(self.directory)
        self.assertEqual(result['holds'], [])
        self.assertEqual(result['status'], 'discrete_samples_verified')
        self.assertEqual(result['started'], 10)
        self.assertEqual(result['phases']['baseline']['joint_attempts'], [1, 2])
        self.assertEqual(result['phases']['loaded']['joint_attempts'], [2, 3])
        self.assertFalse(result['scientific_qualified'] or result['continuous_coverage'])
        self.assertEqual(replay.startup(self.directory)['status'], 'held')

    def test_return_stock_samples_from_the_verified_bundle(self):
        inputs, nodes, phases = dense_memory_replay.stock_inputs(self.directory)
        self.assertEqual(inputs.result['run_id'], UID)
        self.assertEqual(len(nodes), 2)
        for name, attempts in [('baseline', [1, 2]), ('loaded', [2, 3])]:
            data, report = phases[name]
            self.assertEqual(data, inputs.document(name+'.json'))
            self.assertEqual(report['joint_attempts'], attempts)
        with _repin(self.directory, {'cleanup.json': b'{}'}):
            with self.assertRaises(ValueError):
                dense_memory_replay.stock_inputs(self.directory)

    def _held(self, changes, *, reason=None):
        with _repin(self.directory, changes) as accepted:
            self.assertTrue(accepted['acceptance']['passed'])
            result = replay.memory(self.directory)
            self.assertEqual(result['status'], 'held')
            self.assertTrue(result['holds'])
            if reason:
                self.assertIn(reason, result['holds'][0])

    def test_archived_ten_load_requires_the_original_wait_and_both_limits(self):
        role = 'loaded.json'
        data = replay.Inputs(self.directory).document(role)
        _original_loaded(data)
        first, last = data['observations']
        before = first['capture_after']['monotonic_ns']+7*SECOND
        last['capture_before']['monotonic_ns'] = before
        with _repin(self.directory, {role: canonical_json(data)}):
            self.assertEqual(replay.memory(self.directory)['status'], 'discrete_samples_verified')
        last['capture_before']['monotonic_ns'] -= 1
        self._held({role: canonical_json(data)}, reason='attempt spacing')
        last['capture_before']['monotonic_ns'] = before
        self._held({role: canonical_json({**data, 'max_attempts': 12})})


    def test_both_owner_clocks_must_cover_each_current_memory_window(self):
        clocks = (('clock_capture', 'before_ns', 'after_ns'),
                  ('capture_bounds', 'monotonic_start_ns', 'monotonic_end_ns'))
        for phase, seconds in (('baseline', 80), ('loaded', 150)):
            role = phase+'.json'
            data = analysis.decode((self.directory/'benchmark'/role).read_bytes())
            for key, start, end in clocks:
                with self.subTest(phase=phase, clock=key):
                    changed = deepcopy(data)
                    stamp = changed[key]
                    stamp[end] = stamp[start]+(seconds-1)*SECOND
                    with _repin(self.directory, {role: canonical_json(changed)}):
                        report = replay.memory(self.directory)
                        self.assertEqual(report['status'], 'discrete_samples_verified', report)
                    stamp[end] -= 1
                    self._held({role: canonical_json(changed)}, reason='memory duration')
            with self.subTest(phase=phase, clock='both'):
                for key, start, end in clocks:
                    data[key][end] = data[key][start]+60*SECOND
                self._held({role: canonical_json(data)}, reason='memory duration')

    def test_clock_byte_count_must_be_an_integer(self):
        data = analysis.decode((self.directory/'benchmark/baseline.json').read_bytes())
        pin = data['clock_capture']['clock']
        pin['bytes'] = float(pin['bytes'])
        self._held({'baseline.json': canonical_json(data)})

    def test_initial_node_retry_needs_one_second_inside_the_capture(self):
        data = analysis.decode((self.directory/'benchmark/baseline.json').read_bytes())
        row = data['observations'][0]
        before = row['capture_before']
        before['monotonic_ns'] = row['capture_after']['monotonic_ns']-SECOND
        with _repin(self.directory, {'baseline.json': canonical_json(data)}):
            result = replay.memory(self.directory)
            self.assertEqual(result['status'], 'discrete_samples_verified', result)
        before['monotonic_ns'] += 1
        self._held({'baseline.json': canonical_json(data)}, reason='Node retry')

    def test_loaded_monotonic_window_cannot_overlap_baseline(self):
        data = analysis.decode((self.directory/'benchmark/loaded.json').read_bytes())
        bounds = data['capture_bounds']
        for field in ('monotonic_start_ns', 'monotonic_end_ns'):
            bounds[field] -= 240*SECOND
        for row in data['observations']:
            for fence in ('capture_before', 'capture_after'):
                row[fence]['monotonic_ns'] -= 240*SECOND
        self._held({'loaded.json': canonical_json(data)}, reason='phase order')

    def test_attempt_spacing_counts_lagging_metrics_reads(self):
        for phase, pause in (('baseline', 5), ('loaded', 11)):
            role = phase+'.json'
            data = analysis.decode((self.directory/'benchmark'/role).read_bytes())
            first, second = data['observations']
            for row, previous in (
                    (second, first['capture_after']['monotonic_ns']),
                    (first, data['capture_bounds']['monotonic_start_ns'])):
                if row['attempt'] == 1:
                    continue
                with self.subTest(phase=phase, attempt=row['attempt']):
                    stamp = row['capture_before']
                    stamp['monotonic_ns'] = previous+pause*SECOND
                    row['capture_after']['monotonic_ns'] = stamp['monotonic_ns']+SECOND
                    with _repin(self.directory, {role: canonical_json(data)}):
                        report = replay.memory(self.directory)
                        self.assertEqual(report['status'], 'discrete_samples_verified', report)
                    stamp['monotonic_ns'] -= 1
                    self._held({role: canonical_json(data)}, reason='attempt spacing')
                    stamp['monotonic_ns'] += 1

    def test_attempt_must_still_fit_before_the_last_five_seconds(self):
        for phase, pause in (('baseline', 5), ('loaded', 11)):
            role = phase+'.json'
            data = analysis.decode((self.directory/'benchmark'/role).read_bytes())
            first, last = data['observations']
            end = data['capture_bounds']['monotonic_end_ns']
            # The Job check can delay capture_before beyond the latest allowed start.
            first['capture_before']['monotonic_ns'] = end-(7+pause)*SECOND
            first['capture_after']['monotonic_ns'] = end-(5+pause)*SECOND
            last['capture_before']['monotonic_ns'] = end-4*SECOND
            last['capture_after']['monotonic_ns'] = end-3*SECOND
            with self.subTest(phase=phase):
                with _repin(self.directory, {role: canonical_json(data)}):
                    self.assertEqual(replay.memory(self.directory)['status'],
                                     'discrete_samples_verified')
                first['capture_after']['monotonic_ns'] += 1
                self._held({role: canonical_json(data)}, reason='attempt spacing')

    def test_phase_close_time_cannot_extend_a_node_read(self):
        role = 'baseline.json'
        data = analysis.decode((self.directory/'benchmark'/role).read_bytes())
        bounds = data['capture_bounds']
        end = bounds['monotonic_end_ns']
        bounds['monotonic_end_ns'] += SECOND
        last = data['observations'][-1]
        # A command can finish on time while parsing its response ends later.
        last['capture_before']['monotonic_ns'] = end-SECOND
        last['capture_after']['monotonic_ns'] = end+1
        with _repin(self.directory, {role: canonical_json(data)}):
            self.assertEqual(replay.memory(self.directory)['status'], 'discrete_samples_verified')
        last['capture_before']['monotonic_ns'] = end
        self._held({role: canonical_json(data)}, reason='Node retry')

    def test_loaded_checkpoint_needs_time_in_both_phase_and_attempt(self):
        role = 'loaded.json'
        data = analysis.decode((self.directory/'benchmark'/role).read_bytes())
        bounds = data['capture_bounds']
        end = bounds['monotonic_end_ns']
        bounds['monotonic_end_ns'] += SECOND
        last = data['observations'][-1]
        for before, deadline in ((end-SECOND, end), (end-20*SECOND, end-8*SECOND)):
            with self.subTest(before=before):
                last['capture_before']['monotonic_ns'] = before
                last['capture_after']['monotonic_ns'] = deadline-1
                with _repin(self.directory, {role: canonical_json(data)}):
                    self.assertEqual(replay.memory(self.directory)['status'],
                                     'discrete_samples_verified')
                last['capture_after']['monotonic_ns'] += 1
                self._held({role: canonical_json(data)}, reason='loaded checkpoint')

    def test_independently_resealed_native_operands_are_held(self):
        root = self.directory/'benchmark'
        data = analysis.decode((root/'loaded.json').read_bytes())
        first, second = data['observations']
        for field, altered in (
                ('attempt', 1),
                ('raw_commands', second['raw_commands']),
                ('capture_after', first['capture_before']),
                ('free_memory_bytes', first['free_memory_bytes']+1)):
            with self.subTest(field=field):
                changed = deepcopy(data)
                changed['observations'][0][field] = altered
                self._held({'loaded.json': canonical_json(changed)})
        self._held({'loaded.json': canonical_json({**data, 'observations': [second]})})
        receipt = analysis.decode((root/memory_membership.ROLE).read_bytes())
        receipt['lists']['loaded']['pods']['receipt'] = 'command-0001'
        self._held({memory_membership.ROLE: canonical_json(receipt)}, reason='membership sequence')
        proof = analysis.decode((root/'after.runtime-proof.json').read_bytes())
        next(iter(proof['pods'].values()))['sandbox_id'] = 'f'*64
        self._held({'after.runtime-proof.json': canonical_json(proof)})
        self._held({'completed.json': b'{"applications_naturally_completed":10}'})
        self._held({'cleanup.json': b'{"absent":true}'})

    def test_each_clock_rechecks_the_exact_worker_even_with_matching_hashes(self):
        root = self.directory/'benchmark'
        for phase in memory_clock.PHASES:
            with self.subTest(phase=phase):
                role = phase+'-clock-node-2.json'
                peer = analysis.decode((root/role).read_bytes())
                peer['argv'][-2] = 'other@192.0.2.1'
                raw = canonical_json(peer)
                data = analysis.decode((root/(phase+'.json')).read_bytes())
                data['clock_capture']['clock'].update(bytes=len(raw), sha256=analysis.sha(raw))
                self._held({role: raw, phase+'.json': canonical_json(data)},
                           reason='observer command')

    def test_second_binding_still_checks_the_actual_runc_hold_and_pause_directory(self):
        root = self.directory/'benchmark'
        rows = [analysis.decode(line) for line in (root/'commands.jsonl').read_bytes().splitlines()]
        records = [row['receipt']+'.stdout' for row in rows
                   if row['argv'][-3:-1] == ['containers', 'info']]
        self.assertEqual(len(records), 40)
        for role, field, altered, reason in (
                (records[-1], 'env', ['SLEEP_TIME=60'], 'OCI hold'),
                (records[-2], 'cwd', '/tmp', 'pause arguments or working directory')):
            with self.subTest(role=role):
                task = analysis.decode((root/role).read_bytes())
                task['Spec']['process'][field] = altered
                self._held({role: canonical_json(task)}, reason=reason)

    def test_changed_cri_start_is_rejected_even_with_a_matching_second_proof(self):
        root = self.directory/'benchmark'
        rows = [analysis.decode(line) for line in (root/'commands.jsonl').read_bytes().splitlines()]
        app = [row['receipt']+'.stdout' for row in rows
               if row['argv'][2:4] == ['crictl', 'inspect']][-1]
        inspect = analysis.decode((root/app).read_bytes())
        stamp = '1970-01-01T00:00:02.2Z'
        inspect['status']['startedAt'] = stamp
        proof = analysis.decode((root/'after.runtime-proof.json').read_bytes())
        uid = inspect['status']['labels']['io.kubernetes.pod.uid']
        proof['pods'][uid]['started_ns'] = analysis.timestamp(stamp)
        self._held({app: canonical_json(inspect),
                    'after.runtime-proof.json': canonical_json(proof)}, reason='identity changed')


class DenseReplayCase(WasmRuntimeCase):
    """Build portable dense captures for native replay and project readers."""

    def _responses(self, run, retained_polls, warmup_retries, baseline_retries):
        """Recreate delayed readiness, paired native batches and a cleanup retry."""
        worker = runtime.shared._hostname(run.worker)
        nodes = _nodes(run)
        current = nodes['items'][1]
        current['spec'] = {'podCIDR': '10.244.0.0/22', 'podCIDRs': ['10.244.0.0/22']}
        if run.dense_400:
            current['status']['conditions'].extend({'type': name, 'status': 'False'}
                for name in ('DiskPressure', 'PIDPressure'))
        current['status']['allocatable'] = {'pods': '500', 'cpu': '8', 'memory': '90Gi'}
        flannel = {'metadata': {'labels': {'app': 'flannel'}},
                   'spec': {'nodeName': worker, 'hostNetwork': True, 'containers': [{}]},
                   'status': {'phase': 'Running',
                              'conditions': [{'type': 'Ready', 'status': 'True'}]}}
        job = job_reply(run)
        job['metadata'].update(namespace='default', resourceVersion='created')
        active = {**job, 'status': {'active': run.count}}
        pods = [pod_reply(run, index, prefix=run.name) for index in range(run.count)]
        for i, pod in enumerate(pods):
            pod['metadata']['resourceVersion'] = f'pod-{i}'
            pod['spec']['nodeName'] = worker
        empty, ready = {'items': []}, {'items': pods}
        pending = {'items': [pod_reply(run, phase='Pending', prefix=run.name)]}

        def bindings():
            for offset in range(0, run.count, 8):
                yield from self._bind_ten(run.arm, dense=True, memory=True, offset=offset,
                                          cohort=run.count,
                                          batch_size=min(8, run.count-offset), replay_owner=run)

        yield nodes
        yield b'Pulled'
        yield {'status': {'id': run.config_digest, 'repoDigests': [run.reference]}}
        yield from (b'', empty)
        if run.worker_metrics_warmup:
            worker_metrics, *_ = _sample_inputs(run, [], 10)
            yield from [empty]*warmup_retries
            yield worker_metrics
        yield nodes
        yield from [empty]*baseline_retries
        for second in (35, 46):
            yield from _sample_inputs(run, [], second)
        yield from (nodes, nodes, {'items': [flannel]}, b'MemAvailable: 90000000 kB\n')
        if run.dense_400:
            headroom = self._worker_headroom()
            for group in headroom['groups'].values():
                group['max'] = '10000'
            job['spec']['selector'] = {'matchLabels': {'batch.kubernetes.io/controller-uid': UID}}
            names = ('\n'.join('pod/'+row['metadata']['name'] for row in pods)+'\n').encode()
            yield from (headroom, b'', empty, job)
            for _ in range(52):
                yield from (job, b'')
            yield from (active, names)
        else:
            yield from (b'', empty, job, job, pending, active, ready)
        yield from (active, ready)
        yield from bindings()
        yield from (active, ready, nodes)
        seconds = (20, 35, 46, 49, 54) if run.dense_producer else (20, 35, 46)
        for second in seconds:
            yield active
            yield from _sample_inputs(run, pods[:-1] if second == 20 else pods, second)
            yield active
        yield from (nodes, active, ready, nodes)
        yield from bindings()
        yield from (active, ready, nodes, active, job)
        for _ in range(retained_polls):
            yield active
        yield from (b'', empty, empty)
        if run.paced_dense_cleanup or (run.dense_400 and run.arm == 'crun-wamr'):
            yield {'containers': []}
        for _ in range(0, run.count, 8):
            yield {'boot_id': UID, 'absent': True, 'alive': []}

    def _fixture(self, arm, count=100, *, retained_polls=1, warmup_retries=0, baseline_retries=1,
                 producer=False):
        root = _replay_root(self)
        source = _profile(root/'profile', arm=arm, count=count, memory=True, producer=producer)
        run = runtime._Run(**replay._workload(source, memory_pass=True), memory=True)
        run.directory = root/run.directory
        run.directory.mkdir(mode=0o700)
        (run.directory/'benchmark').mkdir(mode=0o700)
        if run.dense_400:
            run.native_byte_limit = runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES
        else:
            run.native_byte_limit = (runtime.DENSE_MEMORY_BYTE_LIMIT
                                     - runtime.DENSE_MEMORY_CLEANUP_RESERVE)
        rows = self._responses(run, retained_polls, warmup_retries, baseline_retries)
        responses = ((0, row if isinstance(row, bytes) else canonical_json(row), b'')
                     for row in rows)
        with (patch.object(run, '_capture', side_effect=responses),
              patch.object(run, '_pause'),
              patch.object(run, 'memory_samples',
                           side_effect=lambda phase: _phase(run, phase, baseline_retries))):
            run.record_protocol(source.result['resolved_inputs'])
            run.node_identities()
            run.pre_pull()
            run.dense_idle_empty = run.dense_memory_empty()
            run.snapshot('baseline')
            run.execute()
            run.node_identities()
            run.cleanup(require_delete=True)
            self.assertIsNone(next(responses, None))
        if producer:
            _producer_reads(run, corrupt=False)
        return _seal(run, source).rename(root/'relocated')

    @staticmethod
    def _checked(path):
        with (patch.object(runtime.execution, 'capture', side_effect=AssertionError) as capture,
              patch.object(runtime.time, 'sleep', side_effect=AssertionError) as pause,
              patch.object(runtime, 'owner_boot', side_effect=AssertionError) as boot,
              patch.object(clock, 'Window', side_effect=AssertionError) as window,
              patch.object(runtime._Run, '_read', side_effect=AssertionError) as read,
              patch.object(runtime._Run, '_write', side_effect=AssertionError) as write):
            result = dense_memory_replay.replay(path)
        # Failed Pod diagnostics catch exceptions while preserving the original failure.
        for operation in (capture, pause, boot, window, read, write):
            operation.assert_not_called()
        return result

    def _held(self, path, changes, *, reason=None):
        with _repin(path, changes) as accepted:
            self.assertTrue(accepted['acceptance']['passed'])
            report = self._checked(path)
            self.assertEqual(report['status'], 'held')
            if reason:
                self.assertIn(reason, report['holds'][0])


class DenseMemoryReplayTests(DenseReplayCase):
    def test_hundred_pending_poll_must_leave_time_for_the_next_request(self):
        path = self._fixture('runc-python')
        inputs = replay.Inputs(path)
        baseline = inputs.document('baseline.json')
        loaded = inputs.document('loaded.json')
        # One Pending response requires a one-second wait and another successful read.
        baseline['capture_bounds']['monotonic_end_ns'] = (
            loaded['capture_bounds']['monotonic_start_ns']-SECOND)
        self._held(path, {'baseline.json': canonical_json(baseline)}, reason='readiness waits')

    def test_four_hundred_readiness_gap_allows_one_second_of_clock_drift(self):
        path = self._fixture('crun-wamr', 400)
        inputs = replay.Inputs(path)
        baseline = inputs.document('baseline.json')
        loaded = inputs.document('loaded.json')
        # Each of the 52 incomplete Running lists costs a three-second wait.
        baseline['clock_capture']['after_ns'] = loaded['clock_capture']['before_ns']-155*SECOND
        with _repin(path, {'baseline.json': canonical_json(baseline)}):
            self.assertEqual(self._checked(path)['holds'], [])
        baseline['clock_capture']['after_ns'] += 1
        self._held(path, {'baseline.json': canonical_json(baseline)}, reason='readiness waits')

    def test_hundred_cleanup_must_leave_time_for_the_successful_poll(self):
        for arm, private in (('crun-wamr', False), ('runc-python', True)):
            with self.subTest(arm=arm):
                last = self._fixture(arm, retained_polls=9, producer=private)
                self.assertEqual(self._checked(last)['holds'], [])
                late = self._fixture(arm, retained_polls=10, producer=private)
                self.assertIn('cleanup waits', ' '.join(self._checked(late)['holds']))

    def test_hundred_inventory_and_cleanup_record_must_agree(self):
        for arm, private in (('runc-python', False), ('crun-wamr', True)):
            with self.subTest(arm=arm):
                path = self._fixture(arm, producer=private)
                inputs = replay.Inputs(path)
                cleanup = inputs.document('cleanup.json')
                absence = cleanup.pop('native_absence')
                self.assertEqual(len(absence['processes']), 13)
                self._held(path, {'cleanup.json': canonical_json(cleanup)})
                role = absence['containers']+'.stdout'
                late = {'id': 'a'*64, 'podSandboxId': cleanup['sandbox_ids'][0]}
                self._held(path, {role: canonical_json({'containers': [late]})})

    def test_prior_private_hundred_cleanup_uses_its_original_poll_interval(self):
        for arm in ('runc-python', 'crun-wamr'):
            with self.subTest(arm=arm):
                with patch.multiple(runtime._Run, paced_dense_cleanup=False,
                                    worker_metrics_warmup=False):
                    path = self._fixture(arm, retained_polls=10, producer=True)
                self.assertNotIn('native_absence', replay.Inputs(path).document('cleanup.json'))
                self.assertEqual(self._checked(path)['holds'], [])

    def test_stock_inputs_keep_both_dense_sampling_protocols(self):
        for arm in ('runc-python', 'crun-wasmtime'):
            with self.subTest(arm=arm):
                path = self._fixture(arm)
                inputs, _nodes_list, phases = dense_memory_replay.stock_inputs(path)
                self.assertEqual(inputs.result['resolved_inputs']['arm'], arm)
                for name, (data, phase) in phases.items():
                    self.assertEqual(data, inputs.document(name+'.json'))
                    expected = [2, 3] if name == 'loaded' else [1, 2]
                    self.assertEqual(phase['joint_attempts'], expected)

    def test_original_hundred_window_accepts_stock_and_only_private_runc(self):
        for arm, private in (('crun-wamr', False), ('shim-wasmer', False),
                             ('runc-python', True), ('crun-wamr', True), ('crun-python', True)):
            with self.subTest(arm=arm, private=private):
                paced = arm not in runtime.DENSE_ARMS
                with patch.multiple(runtime._Run, paced_dense_cleanup=paced,
                                    worker_metrics_warmup=paced):
                    path = self._fixture(arm, producer=private)
                data = replay.Inputs(path).document('loaded.json')
                _original_loaded(data)
                with _repin(path, {'loaded.json': canonical_json(data)}):
                    if not private:
                        dense_memory_replay.stock_inputs(path)
                    elif arm == 'runc-python':
                        self.assertEqual(self._checked(path)['holds'], [])
                    else:
                        self.assertIn('memory duration', str(self._checked(path)['holds']))

    def test_private_dense_replay_checks_both_routes_before_projection(self):
        for arm, count in (('shim-wasmer', 100), ('crun-wasmtime', 100),
                           ('shim-wasmedge', 400), ('crun-python', 400)):
            with (self.subTest(arm=arm, count=count),
                  patch.object(metrics_producer, 'inspect_producer', _inspect)):
                path = self._fixture(arm, count, producer=True)
                self.assertEqual(replay.memory(path)['status'], 'held')
                reason = 'capacity/metrics differ' if count == 400 else 'private producer'
                with self.assertRaisesRegex(ValueError, reason):
                    dense_memory_replay.stock_inputs(path)
                native = dense_memory_replay.replay(path, allow_private_400=count == 400)
                self.assertEqual(native['holds'], [])
                self.assertEqual(len(native['created_at']), count)
                # The native capture is valid. The fixture has no selected decoder values.
                result = dense_producer_replay.replay(path, include_operands=True)
                self.assertIn('lacks repeated jointly enclosed', str(result['holds']))
                self.assertNotIn('operands', result)
                with patch.object(producer_replay, '_phase',
                                  return_value={'distinct_joint_points': {'worker': 2}}):
                    inputs, nodes, report = dense_producer_replay.producer_inputs(path)
                self.assertEqual(report['holds'], [])
                self.assertEqual((inputs.count, len(nodes), report['run_id']), (count, 2, UID))

    def test_private_hundred_replay_rejects_a_changed_producer_prefix(self):
        path = self._fixture('crun-wasmer', producer=True)
        role = metrics_producer.DENSE_ROLE
        data = replay.Inputs(path).document(role)
        data['snapshots']['after']['frame']['sha256'] = '0'*64
        with (_repin(path, {role: canonical_json(data)}),
              patch.object(metrics_producer, 'inspect_producer', _inspect),
              patch.object(producer_replay, '_phase', side_effect=AssertionError)):
            result = dense_producer_replay.replay(path, include_operands=True)
            self.assertIn('producer snapshot differs', str(result['holds']))
            self.assertNotIn('operands', result)

    def test_verified_private_producer_route_stays_outside_stock_inputs(self):
        path = self._fixture('runc-python')
        scope = replay._workload(replay.Inputs(path), memory_pass=True)
        with (patch.object(replay, '_workload', return_value={**scope, 'dense_producer': True}),
              self.assertRaisesRegex(ValueError, 'private producer')):
            dense_memory_replay.stock_inputs(path)

    def test_dense_private_conflict_excludes_both_attempts_and_holds_projection(self):
        path = self._fixture('shim-wasmer', producer=True)
        data = replay.Inputs(path).document('loaded.json')
        first, last = data['observations'][-2:]
        metric = last['node_metrics']
        metric['timestamp'] = first['node_metrics']['timestamp']
        metric['usage']['memory'] = '201Ki'
        role = last['raw_commands']['node']['receipt']+'.stdout'
        raw = canonical_json({'items': [metric]})
        self._held(path, {role: raw, 'loaded.json': canonical_json(data)})
        data['metrics_quarantine'] = [{'source': 'node', 'attempts': [4, 5],
                                       'timestamp_ns': analysis.timestamp(metric['timestamp'])}]
        with (_repin(path, {role: raw, 'loaded.json': canonical_json(data)}),
              patch.object(producer_replay, '_phase', side_effect=AssertionError)):
            native = self._checked(path)
            self.assertEqual(native['holds'], [])
            provisional = native['phases']['loaded']['provisional_metrics_enclosures']
            self.assertEqual(provisional['joint_attempts'], [2, 3])
            self.assertEqual(provisional['metrics_quarantine'], data['metrics_quarantine'])
            result = dense_producer_replay.replay(path, include_operands=True)
            self.assertIn('quarantined', str(result['holds']))
            self.assertNotIn('operands', result)

    def test_native_scope_alone_cannot_admit_a_held_phase(self):
        path = self._fixture('runc-python')
        phase = analysis.decode((path/'benchmark/loaded.json').read_bytes())
        row = phase['observations'][0]
        row['node_metrics']['timestamp'] = '2026-11-26T00:04:00Z'
        name = row['raw_commands']['node']['receipt']+'.stdout'
        with _repin(path, {'loaded.json': canonical_json(phase),
                           name: canonical_json({'items': [row['node_metrics']]})}):
            report = self._checked(path)
            self.assertEqual(report['status'], 'discrete_native_scope_verified')
            self.assertTrue(report['phases']['loaded']['provisional_metrics_enclosures']['holds'])
            with self.assertRaisesRegex(ValueError, 'phase held'):
                dense_memory_replay.stock_inputs(path)

    def test_dense_clock_pin_and_error_list_have_exact_types(self):
        path = self._fixture('runc-python')
        data = analysis.decode((path/'benchmark/baseline.json').read_bytes())
        capture = data['clock_capture']
        for errors in (None, {}, False, 0):
            with self.subTest(errors=errors), patch.dict(capture, errors=errors):
                self._held(path, {'baseline.json': canonical_json(data)})
        pin = capture['clock']
        pin['bytes'] = float(pin['bytes'])
        self._held(path, {'baseline.json': canonical_json(data)})

    def test_dense_replay_binds_current_pods_and_both_active_guards(self):
        path = self._fixture('crun-wamr')
        root = path/'benchmark'
        report = self._checked(path)
        self.assertEqual(report['status'], 'discrete_native_scope_verified', report['holds'])
        self.assertEqual(len(report['created_at']), 100)
        self.assertFalse(report['scientific_qualified'] or report['continuous_coverage'])
        checks = report['checkpoints']
        absent = checks['idle_absent_pods_receipt']+'.stdout'
        for items in (None, False, 0, {}, ''):
            with self.subTest(items=items):
                self._held(path, {absent: canonical_json({'items': items})})
        initial = checks['initial']['pods_receipt']+'.stdout'
        pods = json.loads((root/initial).read_bytes())
        failed = pods['items'][0]['status']
        failed['phase'] = 'Failed'
        state, = failed['containerStatuses']
        state['state'] = {'terminated': {'exitCode': 1, 'containerID': state['containerID']}}
        self._held(path, {initial: canonical_json(pods)}, reason='Pod failed')

        loaded = json.loads((root/'loaded.json').read_bytes())
        sample = loaded['observations'][0]
        self.assertEqual(sample['attempt'], 2)
        commands = sample['raw_commands']
        first = int(commands['node']['receipt'][8:])
        # Each read of four sources is bracketed by Job checks, even the lagging attempt.
        for begin in (first-6, first):
            for number in (begin-1, begin+4):
                role = f'command-{number:04d}.stdout'
                job = json.loads((root/role).read_bytes())
                self.assertEqual(job['status'].pop('active'), 100)
                with self.subTest(role=role):
                    self._held(path, {role: canonical_json(job)}, reason='active count')
        commands['pods']['receipt'] = commands['free']['receipt']
        self._held(path, {'loaded.json': canonical_json(loaded)}, reason='source ordinal')

    def test_dense_replay_requires_adjacent_controller_reads_and_exact_process_absence(self):
        path = self._fixture('crun-wamr')
        root = path/'benchmark'
        lines = (root/'commands.jsonl').read_bytes().splitlines(keepends=True)
        index = json.loads((root/'dense-proofs.json').read_bytes())
        label = Path(index['batches'][0]['native']['file']).stem
        offset = int(label[8:])
        lookup = json.loads(lines[offset])
        self.assertEqual(lookup['argv'], [
            *memory_clock.KUBE, 'get', 'runtimeclass', 'crun-wamr', '-o', 'json'])
        for changed in ({'receipt': f'command-{offset+2:04d}'}, {'vm_id': 2},
                        {'argv': lookup['argv'][:-1]}, {'returncode': False}):
            altered = lines.copy()
            altered[offset] = canonical_json({**lookup, **changed})+b'\n'
            with self.subTest(changed=changed):
                self._held(path, {'commands.jsonl': b''.join(altered)}, reason='command')
        queries = [row['receipt'] for row in map(json.loads, lines)
                   if (root/(row['receipt']+'.stdin')).is_file()
                   and json.loads((root/(row['receipt']+'.stdin')).read_bytes()).get('action')
                   == 'gone']
        self.assertEqual(len(queries), 13)
        for label in (queries[0], queries[-1]):
            role = label+'.stdout'
            gone = json.loads((root/role).read_bytes())
            with self.subTest(label=label):
                self._held(path, {role: canonical_json({**gone, 'absent': 1})},
                           reason='process absence')
        self._held(path, {'commands.jsonl': b''.join(lines[:-1])}, reason='command')

    def test_dense_replay_compares_application_and_sandbox_lifetimes(self):
        for arm, private in (('runc-python', False), ('shim-wasmer', True)):
            with self.subTest(arm=arm):
                self._check_lifetimes(self._fixture(arm, producer=private))

    def _check_lifetimes(self, path):
        root = path/'benchmark'
        report = self._checked(path)
        self.assertEqual(report['status'], 'discrete_native_scope_verified', report['holds'])
        self.assertEqual(len(report['created_at']), 100)
        for command, field, value, reason in (
                ('inspect', 'createdAt', '2026-11-23T11:00:00.009Z', 'CRI lifetime changed'),
                ('inspect', 'startedAt', '2026-11-23T11:00:00.02Z', 'CRI lifetime changed'),
                ('inspect', 'finishedAt', '2026-11-23T11:00:01Z', 'application lifetime'),
                ('inspectp', 'createdAt', '2026-11-23T11:00:00.001Z', 'CRI lifetime changed'),
                ('inspectp', 'runtimeHandler', 'other', 'sandbox runtime handler')):
            with self.subTest(command=command, field=field):
                index = json.loads((root/'dense-proofs.json').read_bytes())
                repeated = index['repeated'][0]
                batch = repeated['native']
                role = Path(batch['file']).name
                native = json.loads((root/role).read_bytes())
                row = next(item for item in native['records']
                           if item['argv'][2:4] == ['crictl', command])
                inspection = json.loads(b64decode(row['stdout']))
                inspection['status'][field] = value
                if field == 'runtimeHandler':
                    inspection['info'][field] = value
                row['stdout'] = b64encode(canonical_json(inspection)).decode()
                raw = canonical_json(native)
                batch['sha256'] = analysis.sha(raw)
                changes = {role: raw}
                # The shim proof also carries the CRI timestamps. Keep it consistent
                # with the changed inspection so comparison reaches the first binding.
                proof_role = Path(repeated['proof']['file']).name
                proof = json.loads((root/proof_role).read_bytes())
                pod = proof['pods'][repeated['pod_uids'][0]]
                if 'created_ns' in pod and field in ('createdAt', 'startedAt'):
                    key = ('sandbox_created_ns' if command == 'inspectp' else
                           'created_ns' if field == 'createdAt' else 'started_ns')
                    pod[key] = analysis.timestamp(value)
                    changes[proof_role] = canonical_json(proof)
                    repeated['proof']['sha256'] = analysis.sha(changes[proof_role])
                    reason = 'native container or process binding changed'
                changes['dense-proofs.json'] = canonical_json(index)
                self._held(path, changes, reason=reason)

    def test_dense_cohort_rejects_reuse_of_a_pid_with_another_start_tick(self):
        for arm, private, per_pod in (('crun-wamr', False, 3), ('shim-wasmer', True, 2)):
            with self.subTest(arm=arm):
                inputs = replay.Inputs(self._fixture(arm, producer=private))
                run = replay._StoredRun(inputs, memory_pass=True)
                run.verify()
                processes = run.dense_processes
                self.assertEqual(len(processes), per_pod*run.count)
                first, second, *_ = sorted(processes)
                processes.remove(second)
                processes.add((first[0], first[1]+1))
                self.assertEqual(len(processes), per_pod*run.count)
                with self.assertRaisesRegex(ValueError, 'dense live PID reused'):
                    dense_memory_replay._created(inputs, run)

    def test_dense_replay_checks_worker_capacity(self):
        path = self._fixture('runc-python')
        root = path/'benchmark'
        lines = (root/'commands.jsonl').read_bytes().splitlines()
        nodes = [row['receipt']+'.stdout' for row in map(json.loads, lines)
                 if row['argv'] == [*memory_clock.KUBE, 'get', 'nodes', '-o', 'json']]
        self.assertEqual(len(nodes), 8)
        row = json.loads((root/nodes[-1]).read_bytes())
        del row['items'][1]['spec']['podCIDRs']
        self._held(path, {nodes[-1]: canonical_json(row)})
        capacity = json.loads((root/nodes[3]).read_bytes())
        capacity['items'][0]['metadata']['uid'] = '11111111-1111-4111-8111-111111111111'
        self._held(path, {nodes[3]: canonical_json(capacity)})

    def test_dense_400_rechecks_the_cleanup_container_inventory(self):
        path = self._fixture('crun-wamr', 400)
        root = path/'benchmark'
        report = self._checked(path)
        self.assertEqual(report['status'], 'discrete_native_scope_verified', report['holds'])
        self.assertEqual(len(report['created_at']), 400)
        cleanup = json.loads((root/'cleanup.json').read_bytes())
        absence = cleanup['native_absence']
        self.assertEqual(len(absence['processes']), 50)
        role = absence.pop('containers')+'.stdout'
        self._held(path, {'cleanup.json': canonical_json(cleanup)}, reason='cleanup.json')
        cid = next(iter(report['created_at'].values()))['container_id']
        active = {'containers': [{'id': cid, 'labels': {}}]}
        self._held(path, {role: canonical_json(active)})

    def test_dense_replay_rejects_success_aliases_and_unexpected_pinned_stdin(self):
        path = self._fixture('runc-python')
        source = replay.Inputs(path)
        result = source.result
        for key, changed in (
                ('acceptance', {'passed': False}),
                ('workload_cleanup', {'status': 'succeeded', 'detail': 'failed'}),
                ('deployment_teardown', {**result['deployment_teardown'], 'requested': 1}),
                ('counts', {**result['counts'], 'applications.completed': False})):
            with (self.subTest(fault=key), patch.dict(result, {key: changed}),
                  self.assertRaises(ValueError)):
                replay._result(source, True, False)
        role = 'command-0001.stdin'
        self.assertNotIn(role, result['artifacts'])
        (path/'benchmark'/role).write_bytes(b'')
        result['artifacts'][role] = {'path': 'benchmark/'+role, 'size': 0,
                                     'sha256': 'sha256:'+analysis.sha(b'')}
        (path/'result.json').write_bytes(canonical_json(result)+b'\n')
        self.assertTrue(replay.Inputs(path).result['acceptance']['passed'])
        self.assertIn('unexpected or missing evidence', self._checked(path)['holds'][0])


class DenseStockReplayTests(DenseReplayCase):
    def test_replay_the_paired_hundred_pod_runs_without_live_operations(self):
        for arm in ('crun-wasmtime', 'crun-wasmer', 'crun-wasmedge', 'crun-python',
                    'shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
            with self.subTest(arm=arm):
                path = self._fixture(arm)
                with (patch.object(runtime.execution, 'capture', side_effect=AssertionError),
                      patch.object(runtime.time, 'sleep', side_effect=AssertionError),
                      patch.object(runtime, 'owner_boot', side_effect=AssertionError),
                      patch.object(memory_clock, 'PhaseClock', side_effect=AssertionError),
                      patch.object(memory_membership, 'Capture', side_effect=AssertionError),
                      patch.object(runtime._Run, '_read', side_effect=AssertionError),
                      patch.object(runtime._Run, '_write', side_effect=AssertionError)):
                    report = replay.memory(path)
                self.assertEqual(report['holds'], [])
                self.assertEqual(report['status'], 'discrete_samples_verified')
                self.assertEqual(report['started'], 100)
                if arm in ('shim-wasmer', 'crun-wasmer'):
                    native = self._checked(path)
                    self.assertEqual(native['holds'], [])
                    self.assertEqual(len(native['created_at']), 100)
                root = path/'benchmark'
                self.assertLess((root/'commands.jsonl').stat().st_size, runtime.NATIVE_STREAM_LIMIT)
                absence = json.loads((root/'cleanup.json').read_bytes())['native_absence']
                scale = 2 if arm.startswith('shim-') else 3
                pids = set()
                for n, label in enumerate(absence['processes']):
                    tasks = json.loads((root/(label+'.stdin')).read_bytes())['processes']
                    self.assertEqual(len(tasks), (8 if n < 12 else 4)*scale)
                    pids.update(task['pid'] for task in tasks)
                self.assertEqual(len(pids), 100*scale)
                self.assertEqual(report['phases']['loaded']['joint_attempts'], [2, 3])
                self.assertFalse(report['scientific_qualified'] or report['continuous_coverage'])
                self.assertTrue(memory_clock.replay(path, 'loaded')['holds'])

    def test_wasmer_memory_waits_for_starts_only_before_the_loaded_window(self):
        path = self._fixture('shim-wasmer')
        root = path/'benchmark'
        index = json.loads((root/'dense-proofs.json').read_bytes())
        for phase, reader, wrong in (
                ('batches', runtime._WASMER_START_LOG, runtime.DENSE_READER),
                ('repeated', runtime.DENSE_READER, runtime._WASMER_START_LOG)):
            batch = index[phase][-1]['native']
            name = Path(batch['file']).name
            native = json.loads((root/name).read_bytes())
            logs = [row for row in native['records'] if (row['input'] or {}).get('action') == 'log']
            self.assertEqual(len(logs), 4)
            self.assertTrue(all(row['argv'][-1] == reader for row in logs), phase)
            logs[0]['argv'][-1] = wrong
            raw = canonical_json(native)
            with self.subTest(phase=phase), patch.dict(batch, sha256=analysis.sha(raw)):
                changes = {name: raw, 'dense-proofs.json': canonical_json(index)}
                with _repin(path, changes) as sealed:
                    self.assertTrue(sealed['acceptance']['passed'])
                    report = replay.memory(path)
                    self.assertEqual(report['status'], 'held')
                    self.assertIn('dense native command identity', report['holds'][0])

    def test_worker_metrics_retries_must_leave_time_for_the_successful_read(self):
        # Warmup waits three seconds per miss. The first idle sample waits one.
        for warmup, baseline, reason in ((14, 11, None), (15, 1, 'warmup'), (0, 12, 'Node retry')):
            with self.subTest(warmup=warmup, baseline=baseline):
                path = self._fixture('crun-wasmer', warmup_retries=warmup,
                                     baseline_retries=baseline)
                report = replay.memory(path)
                if reason:
                    self.assertEqual(report['status'], 'held')
                    self.assertIn(reason, ' '.join(report['holds']))
                else:
                    self.assertEqual(report['status'], 'discrete_samples_verified', report)

    def test_hundred_controls_require_time_for_worker_metrics_before_baseline(self):
        for arm, private in (('crun-wamr', False), ('runc-python', True)):
            with self.subTest(arm=arm):
                ready = self._fixture(arm, producer=private, warmup_retries=14)
                self.assertEqual(self._checked(ready)['holds'], [])
                late = self._fixture(arm, producer=private, warmup_retries=15)
                self.assertIn('warmup', ' '.join(self._checked(late)['holds']))

    def test_hundred_controls_reject_mixed_readiness_and_cleanup_protocols(self):
        for warmup in (False, True):
            with self.subTest(warmup=warmup):
                with patch.multiple(runtime._Run, worker_metrics_warmup=warmup,
                                    paced_dense_cleanup=not warmup):
                    path = self._fixture('crun-wamr', producer=True)
                report = self._checked(path)
                self.assertEqual(report['status'], 'held')
                self.assertEqual(report['holds'], ['R12 command 6 differs'])

    def test_clipped_warmup_wait_cannot_allow_an_extra_success(self):
        path = self._fixture('crun-wamr')
        run = replay._StoredRun(replay.Inputs(path), memory_pass=True)
        for _ in range(14):
            run._pause(3)
        # A clipped last wait reaches the deadline before the next request.
        with self.assertRaisesRegex(ValueError, 'warmup'):
            run._pause(2)

    def test_stock_hundred_replay_requires_time_for_readiness_and_cleanup_retries(self):
        path = self._fixture('crun-wasmtime', retained_polls=9)
        self.assertEqual(replay.memory(path)['status'], 'discrete_samples_verified')
        baseline = json.loads((path/'benchmark/baseline.json').read_bytes())
        loaded = json.loads((path/'benchmark/loaded.json').read_bytes())
        # Leave half a second for a mandatory one-second wait after the Pending list.
        loaded['capture_bounds']['monotonic_start_ns'] = (
            baseline['capture_bounds']['monotonic_end_ns']+SECOND//2)
        with self.subTest(stage='readiness'), _repin(path, {'loaded.json': canonical_json(loaded)}):
            self.assertIn('readiness waits', ' '.join(replay.memory(path)['holds']))

        # Ten failed polls already require the entire 120-second cleanup budget.
        path = self._fixture('crun-wasmtime', retained_polls=10)
        self.assertIn('cleanup waits', ' '.join(replay.memory(path)['holds']))

    def test_stock_hundred_requires_dense_capacity_and_both_nodes_at_every_fence(self):
        path = self._fixture('crun-wasmer')
        root = path/'benchmark'
        ledger = map(json.loads, (root/'commands.jsonl').read_bytes().splitlines())
        nodes = [row['receipt']+'.stdout' for row in ledger
                 if row['argv'] == [*memory_clock.KUBE, 'get', 'nodes', '-o', 'json']]
        self.assertEqual(len(nodes), 8)
        for label, change in ((nodes[0], 'cidr'), (nodes[3], 'controller'), (nodes[-1], 'slots')):
            replies = json.loads((root/label).read_bytes())
            controller, worker = replies['items']
            if change == 'cidr':
                worker['spec']['podCIDRs'].append('10.245.0.0/22')
            elif change == 'controller':
                controller['metadata']['uid'] = '11111111-1111-4111-8111-111111111111'
            else:
                worker['status']['allocatable']['pods'] = '499'
            with self.subTest(change=change), _repin(path, {label: canonical_json(replies)}):
                self.assertEqual(replay.memory(path)['status'], 'held')

    def test_dense_replay_rejects_changed_commands_generations_clocks_and_cleanup(self):
        path = self._fixture('crun-wasmer')
        root = path/'benchmark'

        def read(role):
            return json.loads((root/role).read_bytes())

        def held(changes, reason):
            with self.subTest(reason=reason), _repin(path, changes) as result:
                self.assertTrue(result['acceptance']['passed'])
                report = replay.memory(path)
                self.assertEqual(report['status'], 'held')
                self.assertIn(reason, report['holds'][0])

        index = read('dense-proofs.json')
        first, second = index['batches'][:2]
        native = Path(second['native']['file']).name
        proof = Path(second['proof']['file']).name
        label = int(Path(native).stem.removeprefix('command-'))
        ledger = [json.loads(row) for row in (root/'commands.jsonl').read_bytes().splitlines()]
        lookup = ledger[label]
        lookup['vm_id'] = 2
        held({'commands.jsonl': b''.join(canonical_json(row)+b'\n' for row in ledger)},
             f'command {label+1} differs')
        changed = read(proof)
        changed['runtime_class']['metadata']['uid'] = 'f0000000-0000-0000-0000-000000000001'
        held({lookup['receipt']+'.stdout': canonical_json(changed['runtime_class']),
              proof: canonical_json(changed)}, 'runtime route/class changed')

        # Another live sandbox cannot own the same PID, even with a different tick.
        prior = read(Path(first['proof']['file']).name)['runtime']['shims']
        peer = read(native)
        census, = (r for r in peer['records'] if (r['input'] or {}).get('action') == 'runtime')
        value = json.loads(b64decode(census['stdout']))
        sandbox, shim = next(iter(value['shims'].items()))
        shim.update(pid=next(iter(prior.values()))['pid'], start_ticks=777)
        census['stdout'] = b64encode(canonical_json(value)).decode()
        changed = read(proof)
        changed['runtime']['shims'][sandbox] = shim
        held({native: canonical_json(peer), proof: canonical_json(changed)}, 'live PID reused')

        loaded = read('loaded.json')
        observer = read('loaded-clock-node-2.json')
        observer['reference']['boot_id'] = observer['owner_boot_id_after'] = 'another-boot'
        raw = canonical_json(observer)
        loaded['clock_capture']['clock'].update(bytes=len(raw), sha256=analysis.sha(raw))
        loaded['capture_bounds']['owner_boot_id'] = 'another-boot'
        held({'loaded.json': canonical_json(loaded), 'loaded-clock-node-2.json': raw},
             'owner clock changed')
        loaded = read('loaded.json')
        loaded['clock_capture']['before_ns'] = read('baseline.json')['clock_capture']['after_ns']
        held({'loaded.json': canonical_json(loaded)}, 'owner clock changed')
        for reason in (memory_clock.LOADED_RESERVE_STOP, 'dense_memory_sample_byte_reserve'):
            loaded = read('loaded.json')
            loaded['sample_stop_reason'] = reason
            held({'loaded.json': canonical_json(loaded)}, 'unexpected memory reserve stop')
        absence = read('cleanup.json')['native_absence']
        self.assertEqual(len(absence['processes']), 13)
        held({absence['containers']+'.stdout': b'{}'}, 'containers')
        last = absence['processes'][-1]
        pid = read(last+'.stdin')['processes'][0]['pid']
        held({last+'.stdout': canonical_json({'boot_id': UID, 'absent': False, 'alive': [pid]})},
             'command')

    def test_recorded_reserve_stop_needs_time_to_begin_another_attempt(self):
        path = self._fixture('runc-python')
        role = 'loaded.json'
        data = analysis.decode((path/'benchmark'/role).read_bytes())
        reason = memory_clock.LOADED_RESERVE_STOP
        data['sample_stop_reason'] = reason
        end = data['capture_bounds']['monotonic_end_ns']
        last = data['observations'][-1]
        last['capture_before']['monotonic_ns'] = end-13*SECOND
        # The reserve is checked on the fourth attempt, after a seven-second wait.
        for delay in (0, 1):
            last['capture_after']['monotonic_ns'] = end-12*SECOND+delay
            with (self.subTest(delay=delay), _repin(path, {role: canonical_json(data)}),
                  patch.object(replay._StoredRun, 'loaded_reserve',
                               side_effect=[None, None, None, reason])):
                result = self._checked(path)
                if delay:
                    self.assertIn('attempt spacing', ' '.join(result['holds']))
                else:
                    self.assertEqual(result['status'], 'discrete_native_scope_verified', result)
                    with (patch.object(replay._StoredRun, 'loaded_reserve',
                                       side_effect=[None, None, None, reason]),
                          self.assertRaisesRegex(ValueError, 'phase held')):
                        dense_memory_replay.stock_inputs(path)

    def test_dense_loaded_attempt_preserves_bytes_and_command_reserves(self):
        run = binding_fixture(_replay_root(self),
                              'crun-wasmtime', 100, True)
        run.native_byte_limit = 64*1024**2
        run.native_bytes = 48*1024**2
        run.serial = 512-240-8
        self.assertIsNone(run.loaded_reserve())
        run.native_bytes += 1
        self.assertEqual(run.loaded_reserve(), 'dense_memory_sample_byte_reserve')
        run.serial += 1
        self.assertEqual(run.loaded_reserve(), memory_clock.LOADED_RESERVE_STOP)

    def test_four_hundred_replay_checks_compact_readiness_and_fifty_process_batches(self):
        path = self._fixture('crun-python', count=400, retained_polls=3)
        root = path/'benchmark'
        with (patch.object(runtime.execution, 'capture', side_effect=AssertionError),
              patch.object(runtime.time, 'sleep', side_effect=AssertionError)):
            report = replay.memory(path)
            self.assertEqual(report['holds'], [])
            self.assertEqual(report['status'], 'discrete_samples_verified')
            self.assertEqual(report['started'], 400)
            self.assertEqual(self._checked(path)['holds'], [])
            absence = json.loads((root/'cleanup.json').read_bytes())['native_absence']
            self.assertEqual(len(absence['processes']), 50)
            self.assertGreater((root/'commands.jsonl').stat().st_size, runtime.NATIVE_STREAM_LIMIT)
            hints = [row['receipt']+'.stdout' for row in map(
                json.loads, (root/'commands.jsonl').read_bytes().splitlines())
                if '--field-selector=status.phase=Running' in row['argv']]
            self.assertGreater(report['native_commands'], runtime.NATIVE_COMMAND_LIMIT)
            self.assertEqual(len(hints), 53)
            names = (root/hints[-1]).read_bytes().splitlines()
            self.assertEqual(len(names), 400)
            names[0] += b'x'
            with _repin(path, {hints[-1]: b'\n'.join(names)+b'\n'}):
                self.assertIn('Running', replay.memory(path)['holds'][0])
            self.assertTrue(memory_clock.replay(path, 'loaded')['holds'])

            # The 52 incomplete Running lists require 156 s after the idle phase.
            baseline = json.loads((root/'baseline.json').read_bytes())
            capture = baseline['clock_capture']
            with patch.dict(capture, after_ns=capture['after_ns']+5*SECOND):
                # The RAW gap can be one second shorter than the mandatory pauses.
                with _repin(path, {'baseline.json': canonical_json(baseline)}):
                    self.assertEqual(replay.memory(path)['status'], 'discrete_samples_verified')
                capture['after_ns'] += 1
                with _repin(path, {'baseline.json': canonical_json(baseline)}):
                    self.assertIn('readiness waits', ' '.join(replay.memory(path)['holds']))
            for key in ('monotonic_start_ns', 'monotonic_end_ns'):
                baseline['capture_bounds'][key] += 5*SECOND
            with _repin(path, {'baseline.json': canonical_json(baseline)}):
                self.assertIn('readiness waits', ' '.join(replay.memory(path)['holds']))

    def test_prior_four_hundred_load_replays_only_with_stock_metrics(self):
        for arm, private in (('crun-wamr', False), ('crun-wasmer', False),
                             ('crun-wasmer', True)):
            with self.subTest(arm=arm, private=private):
                path = self._fixture(arm, 400, producer=private)
                data = json.loads((path/'benchmark/loaded.json').read_bytes())
                self.assertEqual((data['requested_duration_seconds'], data['max_attempts']),
                                 (160, 19))
                _original_loaded(data)
                with _repin(path, {'loaded.json': canonical_json(data)}, private_400=private):
                    if private:
                        report = dense_memory_replay.replay(path, allow_private_400=True)
                        self.assertIn('memory duration', str(report['holds']))
                    else:
                        dense_memory_replay.stock_inputs(path)

    def test_four_hundred_replay_rejects_an_extra_cleanup_poll(self):
        path = self._fixture('crun-wasmtime', 400, retained_polls=4)
        self.assertIn('cleanup waits', ' '.join(replay.memory(path)['holds']))

    def test_four_hundred_loaded_attempt_reserves_full_rebind_and_separate_cleanup(self):
        run = binding_fixture(_replay_root(self),
                              'crun-python', 400, True)
        run.native_byte_limit = runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES
        run.limit_memory_samples()
        self.assertEqual(run.native_byte_limit, 176*1024**2)
        self.assertEqual(run.native_command_limit, 640)
        run.serial = 640-160-runtime.LOADED_ATTEMPT_COMMANDS
        self.assertIsNone(run.loaded_reserve())
        run.serial += 1
        self.assertEqual(run.loaded_reserve(), memory_clock.LOADED_RESERVE_STOP)
        run.dense_cleanup_started = True
        self.assertEqual(run.native_command_limit, 1024)
