"""Verify the worker-local join of legacy kubelet markers to the initial CRI attempt."""

# pylint: disable=missing-function-docstring,protected-access
from base64 import b64decode, b64encode
from copy import deepcopy
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import trace as kata
from modules.benchmarks.kube_startup import phase_capture
from modules.benchmarks.kube_startup.replay import replay
from tests.unit import test_kata_successor_coverage as coverage
from tests.unit.project_cases import test_kata_startup_results as startup
from tests.unit.test_stress_inputs import replace_artifact
from tests.unit.test_mem_usage_runtime import PROJECT


SPEC = importlib.util.spec_from_file_location('r07_phase_figures', PROJECT/'phase_figures.py')
figures = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(figures)
phases = figures.phases
BOOT = '31384c62-ad18-447a-8db0-24b2417ceb7a'
CURRENT = {'one': ('worker-one', 'a'*64, 'b'*64), 'two': ('worker-two', 'c'*64, 'd'*64)}


def _cycle(uid='one', sync=30, origin=100, *, current=None, pid=12):
    name, cid, sid = (CURRENT if current is None else current)[uid]
    base = {'component': 'kubelet', 'pid': pid, 'schema_version': 1,
            'namespace': 'default', 'pod_name': name, 'pod_uid': uid, 'resource_version': '71',
            'sync_id': sync, 'local_event_id': sync}
    sandbox = {**base, 'sandbox_id': sid, 'sandbox_attempt': 0}
    pod = ' pod=default/'+name
    return [
        (origin, '0500 Kubelet starts processing pod'+pod),
        {**base, 'wall_ns': origin, 'event': '0500'},
        (origin+10, '0504 Make data directories'+pod),
        (origin+20, '0505 SyncPod'+pod),
        (origin+30, '0514 Start containers'+pod),
        {**sandbox, 'wall_ns': origin+30, 'event': '0514', 'phase': 'start_containers_stage'},
        (origin+40, '0517 Start container'+pod+' container=empty'),
        {**sandbox, 'wall_ns': origin+50, 'event': 'container_start_result', 'success': True,
         'stage': 'complete', 'container_attempt': 0, 'container_name': 'empty',
         'container_id': 'containerd://'+cid},
    ]


def _journal(rows, *, boot=BOOT, pid=12, klog=12):
    result = []
    for row in rows:
        if isinstance(row, dict):
            marker = '[CONTINUUM-R03-CORRELATED-v1] '+canonical_json(row).decode()
        else:
            marker = f'%!s(int64={row[0]}) [CONTINUUM] {row[1]}'
        message = f'I1218 10:11:12.123456    {klog} kubelet.go:1234] '+marker
        result.append(canonical_json({'_PID': str(pid), '_BOOT_ID': boot.replace('-', ''),
                                      'MESSAGE': message})+b'\n')
    return b''.join(result)


def _stages(rows, current=None, **options):
    return phases.kubelet_stages(_journal(rows, **options), BOOT, 12,
                                 {'one': CURRENT['one']} if current is None else current)


class KubeletStagesTests(unittest.TestCase):
    """Resolve one initial attempt amid interleaved kubelet syncs."""

    def test_interleaved_pods_and_other_syncs(self):
        older = _cycle(sync=29, origin=1)[:6]
        earlier = _cycle()
        later = _cycle('two', 31, 102)
        # Second Pod reaches its terminal record first.
        earlier[-1]['wall_ns'] = 156
        rows = (older+earlier[:2]+later[:2]+earlier[2:4]+later[2:4]+earlier[4:6]+later[4:6]
                +[(139, '0515 Other event pod=default/worker-one'), earlier[6]]
                +later[6:]+earlier[7:]+_cycle(sync=32, origin=170)[:2])
        result = _stages(rows, CURRENT)
        self.assertEqual(list(result), ['one', 'two'])
        self.assertEqual(result['one']['wall_ns'],
                         {'0500': 100, '0504': 110, '0505': 120, '0514': 130, '0517': 140})
        self.assertEqual(result['two']['wall_ns']['0517'], 142)
        self.assertEqual(result['one']['lines']['0504'], 11)
        self.assertEqual(result['two']['lines']['container_start_result'], 22)
        self.assertEqual(result['one']['sync_id'], 30)
        self.assertEqual(result['one']['earlier_sync_lines'], [2])
        self.assertEqual(result['two']['earlier_sync_lines'], [])

    def test_prior_starts_use_journal_order_and_the_same_uid(self):
        old = _cycle(sync=26, origin=1)[:2]
        old[1]['resource_version'] = '69'
        foreign = dict(_cycle(sync=27, origin=10)[1], pod_uid='previous')
        prior = _cycle(sync=28, origin=20)[1]
        unbound = _cycle(sync=29, origin=30)[1]
        del unbound['pod_uid']
        rows = old+[foreign, prior, unbound]+_cycle()+_cycle(sync=31, origin=200)[:2]
        stage = _stages(rows)['one']
        self.assertEqual(stage['earlier_sync_lines'], [2, 4])
        self.assertEqual(stage['wall_ns']['0500'], 100)

    def test_worker_and_initial_attempt(self):
        for options in ({'boot': '0'*32}, {'pid': 11}, {'klog': 13}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                _stages(_cycle(), **options)
        for index, key, value in (
                (1, 'pid', 99), (1, 'wall_ns', 99), (1, 'sync_id', 3), (1, 'pod_uid', 'two'),
                (5, 'pod_name', 'different'), (5, 'wall_ns', 131), (5, 'resource_version', '72'),
                (5, 'local_event_id', 31), (5, 'phase', 'later'), (5, 'container_id', None),
                (5, 'sandbox_id', 'b'*63+'c'), (5, 'sandbox_attempt', False),
                (7, 'namespace', 'other'), (7, 'container_name', 'sidecar'),
                (7, 'container_id', 'containerd://'+'b'*64), (7, 'sandbox_attempt', 1),
                (7, 'container_attempt', None), (7, 'stage', 'early'), (7, 'success', False)):
            with self.subTest(index=index, key=key), self.assertRaises(ValueError):
                rows = _cycle()
                rows[index][key] = value
                _stages(rows)

    def test_missing_extra_or_conflicting_markers(self):
        rows = _cycle()
        failed = {**rows[7], 'success': False, 'container_id': None, 'container_attempt': None}
        foreign = {**_cycle('two', 31)[7], 'container_id': rows[7]['container_id'],
                   'success': False}
        duplicate = _cycle('two', 30)[1]
        for extra in (rows[2], (151, rows[2][1]), _cycle(sync=36)[1], failed, foreign, duplicate):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                _stages(rows[:3]+[extra]+rows[3:])
        with self.assertRaises(ValueError):
            _stages([rows[0], (151, rows[2][1]), *rows[1:]])
        for index in range(len(rows)):
            with self.subTest(missing=index), self.assertRaises(ValueError):
                _stages(rows[:index]+rows[index+1:])
        for extra in (failed, foreign, duplicate, (119, rows[2][1])):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                _stages(rows+[extra])

    def test_marker_time_line_and_payload(self):
        rows = _cycle()
        for middle in ([rows[3], rows[2]], [(122, rows[2][1]), rows[3]],
                       [(110, rows[2][1]+'-other'), rows[3]],
                       [(110, rows[2][1].replace('Make', 'Skip')), rows[3]]):
            with self.subTest(middle=middle), self.assertRaises(ValueError):
                _stages(rows[:2]+middle+rows[4:])
        with self.assertRaises(ValueError):
            _stages(rows[:6]+[(140, rows[6][1]+'-other'), rows[7]])


def _raw(path, result, role):
    return (path/result['artifacts'][role]['path']).read_bytes()


def _add_spans(batch):
    for row in batch['responses']:
        record, = decode_json(b64decode(row['body']))['data']
        anchor, = record['spans']
        tags = {t['key']: t['value'] for t in anchor['tags']}
        doc = coverage.KataSuccessorCoverageTests().phase_trace(
            tags['container_id'], tags['sandbox_id'], record['traceID'])
        doc['data'][0]['spans'][3]['spanID'] = anchor['spanID']
        # The search copy must never supply phases, even when it has a complete span set.
        if not row['path'].endswith('?raw=true'):
            doc['data'][0]['spans'][1]['duration'] += 10
        row['body'] = b64encode(canonical_json(doc)).decode()


def _native(path, result, fault=''):
    """Add the science inputs to the replay fixture, retaining the original search anchors."""
    def raw(role):
        return _raw(path, result, role)

    measured = decode_json(raw('startup.json'))
    placements = {p['vm_id']: p['runtime_node'] for p in result['placements']}
    changed = False
    for line in raw('commands.jsonl').splitlines():
        command = decode_json(line)
        program, role, vm = command['argv'][-1], command['receipt']+'.stdout', command['vm_id']
        if program == trace.NATIVE:
            if decode_json(raw(command['receipt']+'.stdin'))['action'] != 'process':
                continue
            data = decode_json(raw(role))
            data['executable_sha256'] = 'f'*64 if fault == 'pin' else phases.KUBELET
            out = canonical_json(data)
        elif len(command['argv']) > 5 and command['argv'][5].startswith('--cursor='):
            name = placements[vm]
            current = {uid: (measured['pod_names'][uid], *measured['pairs'][uid])
                       for uid, pod in measured['pods'].items() if pod['worker'] == name}
            out = raw(role).splitlines(keepends=True)[0]
            for i, uid in enumerate(reversed(current), 1):
                rows = _cycle(uid, i, 600000000+i*1000000, current=current, pid=2099)
                if i == 1 and fault == 'missing':
                    del rows[2]
                out += _journal(rows, boot=measured['worker_boot_ids'][name], pid=2099, klog=2099)
        elif program == phase_capture.START_LOG_BATCH:
            data = decode_json(raw(role))
            for row in data['logs']:
                row.update(device=3, inode=1 if fault == 'file' else int(sha(
                    row['path'].encode())[:15], 16))
            if fault == 'outside' and not changed:
                row = data['logs'][0]
                line = b64decode(row['data']).replace(b':07.', b':27.')
                row.update(sha256=sha(line), data=b64encode(line).decode())
                changed = True
            out = canonical_json(data)
        elif program == kata.R04_RAW_TRACES:
            data = decode_json(raw(role))
            if fault != 'bare':
                _add_spans(data)
            out = canonical_json(data)
        else:
            continue
        replace_artifact(path, result, role, out)
    (path/'result.json').write_bytes(canonical_json(result)+b'\n')


class BreakdownTests(unittest.TestCase):
    """Rehash coherent substitutions that can pass operational startup replay."""

    def test_application_kubelet_and_raw_trace(self):
        for arm in ('runc', 'kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm), TemporaryDirectory() as tmp:
                path, result = startup._moved(Path(tmp), 2, arm=arm)
                _native(path, result)
                row = figures.read_case(path, startup.CATALOG['cases'])
                self.assertEqual(row['canonical_result_sha256'],
                                 sha((path/'result.json').read_bytes()))
                self.assertNotIn(tmp.encode(), canonical_json(row))
                self.assertNotIn(b'cloud2', canonical_json(row))
                workers = row['breakdown']['workers']
                self.assertEqual([w['vm_id'] for w in workers], [2, 3])
                for worker in workers:
                    self.assertEqual(len(worker['pods']), 50)
                    for rank, pod in enumerate(worker['pods'].values(), 1):
                        self.assertEqual(rank, pod['worker_rank'])
                        self.assertEqual(rank, pod['deployment']['sync_id'])
                        self.assertEqual(pod['deployment']['earlier_sync_lines'], [])
                        bounds = pod['deployment']['elapsed']
                        self.assertEqual(bounds['0500'], {'lower_ns': -500000300,
                                                          'upper_ns': 700000100})
                        self.assertEqual(bounds['application']['lower_ns'], 6499999700)
                        if arm == 'runc':
                            self.assertIsNone(pod['kata'])
                        else:
                            operands = pod['kata']['operands']
                            self.assertEqual(operands['T2']['timestamp_us'], 1110)
                            self.assertEqual(pod['kata']['deltas_us'], [100, 10, 200, 200])

    def test_incomplete_or_conflicting_replayed_observations(self):
        for fault in ('pin', 'missing', 'file', 'outside', 'bare'):
            with self.subTest(fault=fault), TemporaryDirectory() as tmp:
                path, result = startup._moved(Path(tmp), 2, arm='kata-qemu')
                _native(path, result, fault)
                self.assertEqual(replay(path)['status'], 'startup_observation_verified')
                expected = {'pin': 'executable', 'file': 'Reused initial CRI',
                            'missing': 'kubelet markers', 'outside': 'clock window',
                            'bare': r'Kata phases for Pod .+ in command-\d+.stdout'}
                with self.assertRaisesRegex(ValueError, expected[fault]):
                    figures.read_case(path, startup.CATALOG['cases'])

    def test_worker_clocks_with_distinct_wall_times_have_same_owner_bounds(self):
        window = {'origin': {'before_ns': 101, 'after_ns': 110, 'monotonic_ns': 10000000},
                  'end_ns': 5000}

        def bounds(offset):
            clock = {'samples': [{'before_ns': n, 'after_ns': n+10, 'wall_ns': offset+n}
                                 for n in (100, 200, 300)]}
            stage = {'sync_id': 1, 'resource_version': '7', 'lines': {},
                     'wall_ns': {'0500': offset+125, '0517': offset+225}}
            return phases._deployment(stage, {'wall_ns': offset+250}, clock, window)['elapsed']

        self.assertEqual(bounds(0), bounds(1234567000000))
        self.assertEqual(bounds(0)['0500'], {'lower_ns': -10, 'upper_ns': 109})
        self.assertEqual(bounds(0)['application'], {'lower_ns': 90, 'upper_ns': 209})

    def test_trace_timing_must_share_the_anchor_root_and_process(self):
        cid, sid, key = 'a'*64, 'b'*64, 'c'*32
        template = coverage.KataSuccessorCoverageTests().phase_trace(cid, sid, key)
        for index in range(1, len(template['data'][0]['spans'])):
            for fault in ('disconnected', 'cycle', 'producer'):
                with self.subTest(index=index, fault=fault), self.assertRaises(ValueError):
                    doc = deepcopy(template)
                    record = doc['data'][0]
                    span = record['spans'][index]
                    if fault == 'disconnected':
                        span['references'] = []
                    elif fault == 'cycle':
                        span['references'][0]['spanID'] = span['spanID']
                    else:
                        record['processes']['f'] = {'serviceName': 'kata'}
                        span['processID'] = 'f'
                    phases._operands(doc, kata.anchor(doc, cid, sid))


def _series():
    selected = []
    for row in startup._rows():
        if row['workers'] != 2 or 'strong' not in row['case']:
            continue
        workers = []
        for vm in (2, 3):
            values = {}
            for rank in range(1, 51):
                base = 800000000*rank+vm*100000000
                durations = (0, 10000000, 30000000, rank*100000000,
                             rank*101000000, rank*170000000)
                wall = {k: base+ns for k, ns in zip(figures._DEPLOYMENT, durations)}
                elapsed = {k: {'lower_ns': ns-150000000, 'upper_ns': ns+150000000}
                           for k, ns in wall.items()}
                values[f'pod-{vm}-{rank}'] = {
                    'worker_rank': rank,
                    'deployment': {'wall_ns': wall, 'elapsed': elapsed,
                                   'earlier_sync_lines': [2, 4] if rank == 1 else []},
                    'kata': (None if row['runtime'] == 'runc' else
                             {'deltas_us': [140000, rank*25000, 200000, rank*5000]}),
                }
            workers.append({'vm_id': vm, 'pods': values})
        row['breakdown'] = {'workers': workers}
        selected.append(row)
    return selected


class BreakdownPlotTests(unittest.TestCase):
    """Match the four distinct labels and retain the same Pod in each panel."""

    def test_mapping_and_cohort(self):
        rows = _series()
        with patch.object(figures, 'read_case', side_effect=lambda row, _: row):
            data = figures.analyze(rows)
            for name in ('figure_5_2', 'figure_5_3', 'figure_5_4', 'figure_5_5'):
                label = data['figures'][name]
                self.assertEqual([label['case']], startup.CATALOG['outputs'][name])
                self.assertEqual(data['runs'][label['run_id']]['case'], label['case'])
            self.assertFalse(data['trace_clock_qualified'] or data['scientific_qualified'])
            for bad in (rows[:3], [*rows[:3], rows[0]], [*rows[:3], dict(rows[3], case='other')]):
                with self.assertRaises(ValueError):
                    figures.analyze(bad)
            catalog = deepcopy(startup.CATALOG)
            catalog['outputs']['figure_5_5'] = catalog['outputs']['figure_5_2']
            with patch.object(figures, 'decode_json', return_value=catalog), self.assertRaises(
                    ValueError):
                figures.analyze(rows)

    def test_caption_counts_pods_once_across_both_workers(self):
        workers = _series()[0]['breakdown']['workers']
        pods = [pod for row in workers for pod in row['pods'].values()]
        caption = figures._caption(pods)
        self.assertIn('successful sync', caption)
        self.assertIn('2 of 100 Pods', caption)

    def test_stable_render(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            series = {root/row['case']: row for row in _series()}
            for path in series:
                path.mkdir()
            with patch.object(figures, 'read_case', side_effect=lambda p, _: series[p]):
                figures.render(series, root/'first')
                figures.render(reversed(series), root/'second')
            files = [p.name for p in (root/'first').iterdir()]
            self.assertEqual(set(files), {'analysis.json', *(f'figure-5.{i}.pdf'
                                                            for i in range(2, 6))})
            for name in files:
                raw = (root/'first'/name).read_bytes()
                self.assertEqual(raw, (root/'second'/name).read_bytes())
                if name.endswith('.pdf'):
                    self.assertTrue(raw.startswith(b'%PDF'))
