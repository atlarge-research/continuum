"""Join the R07 startup phases to the original Pod and CRI attempt on each worker."""

from base64 import b64decode
from collections import Counter, defaultdict
import re
from typing import NamedTuple

from modules.benchmarks import analysis
from modules.benchmarks.analysis import decode, integer, require, sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty.analysis import parse_event
from modules.benchmarks.empty_kata import trace as kata
from modules.benchmarks.kube_startup import phase_capture as capture


# kubernetes/node/bin/kubelet in the R03 node archive pinned by kube_sleep.
KUBELET = '3e99474569c27f8ad1f5f9d33fc3d8be0a235ce40b9d592e186e76604bd662d5'
_ACTIONS = {'0500': 'Kubelet starts processing pod', '0504': 'Make data directories',
            '0505': 'SyncPod', '0514': 'Start containers', '0517': 'Start container'}
_RESULT = 'container_start_result'
_ORDER = ['0500', 'sync', '0504', '0505', '0514', 'sandbox', '0517', _RESULT]


class _Marker(NamedTuple):
    line: int
    code: str
    wall_ns: int
    body: dict


def _markers(messages, pid):
    """Preserve LF-based journal line numbers and distinguish legacy and typed copies."""
    for line, text in enumerate(messages.decode().split('\n')[:-1], 1):
        event = parse_event(text)
        if not event or event['event'] not in (*_ACTIONS, _RESULT):
            continue
        code, body = event['event'], event.get('structured', {})
        prefix = text.split(maxsplit=4)
        require(len(prefix) == 5 and prefix[2] == str(pid), 'Kubelet log PID differs')
        if body:
            require(body['component'] == 'kubelet' and body['pid'] == pid
                    and body['local_event_id'] == body['sync_id'], 'Kubelet sync identity differs')
            key = body['namespace'], body['pod_name']
            code = {'0500': 'sync', '0514': 'sandbox', _RESULT: _RESULT}[code]
        else:
            suffix = r' container=[^ ]+' if code == '0517' else ''
            match = re.fullmatch(_ACTIONS[code]+r' pod=([^ /]+)/([^ /]+)'+suffix,
                                 event['lexical_payload'])
            require(match, 'Kubelet marker payload differs')
            key = match.groups()
            if code == '0517' and not event['lexical_payload'].endswith(' container=empty'):
                code = 'other_container'
        yield key, _Marker(line, code, event['timestamp_ns'], body)


def _select(rows, uid, cid, sid, syncs):
    """Use one unambiguous SyncPod invocation even when other Pods interleave."""
    results = [r for r in rows if r.code == _RESULT]
    require(len(results) == 1, 'Expected one kubelet start result')
    end, = results
    result = end.body
    sync = result['sync_id']
    typed = [r for r in rows if r.body.get('sync_id') == sync]
    require([r.code for r in typed] == ['sync', 'sandbox', _RESULT] and syncs[sync] == 3,
            'Ambiguous kubelet sync')
    start, stage, _ = typed
    version = result['resource_version']
    require(isinstance(version, str) and version and all(
        r.body['pod_uid'] == uid and r.body['resource_version'] == version for r in typed),
        'Kubelet Pod identity differs')
    require(all(r.body['sandbox_id'] == sid and r.body['sandbox_attempt'] == 0
                for r in (stage, end))
            and stage.body['phase'] == 'start_containers_stage'
            and not {'container_id', 'container_name', 'container_attempt'}.intersection(stage.body)
            and result['stage'] == 'complete' and result['success'] is True
            and result['container_id'] == 'containerd://'+cid
            and result['container_name'] == 'empty' and result['container_attempt'] == 0,
            'Initial kubelet attempt differs')
    # A conflict by either journal position or time invalidates the association.
    first = rows.index(start)
    require(first > 0, 'Missing initial kubelet marker')
    opening = rows[first-1]
    window = [r for r in rows if opening.line <= r.line <= end.line
              or start.wall_ns <= r.wall_ns <= end.wall_ns]
    require([r.code for r in window] == _ORDER, 'Missing or conflicting kubelet markers')
    times = {r.code: r.wall_ns for r in window if not r.body}
    ordered = [*times.values(), end.wall_ns]
    require(times['0500'] == start.wall_ns and times['0514'] == stage.wall_ns
            and all(a < b for a, b in zip(ordered, ordered[1:])), 'Kubelet marker order differs')
    earlier = [r.line for r in rows[:first] if r.code == 'sync' and r.body.get('pod_uid') == uid]
    return {'sync_id': sync, 'resource_version': version, 'earlier_sync_lines': earlier,
            'lines': {r.code: r.line for r in window}, 'wall_ns': times}


def kubelet_stages(journal, boot, pid, current):
    """Map replayed UIDs to stages. Line one is the first record after the retained cursor."""
    messages = trace.journal_messages(journal, boot, pid, native_cap=32*1024**2)
    rows, syncs, containers, pods = defaultdict(list), Counter(), Counter(), Counter()
    for key, row in _markers(messages, pid):
        rows[key].append(row)
        if row.body:
            syncs[row.body['sync_id']] += 1
        if row.code == _RESULT:
            containers[row.body['container_id']] += 1
            pods[row.body['pod_uid']] += 1
    selected = {}
    for uid, (name, cid, sid) in current.items():
        require(pods[uid] == containers['containerd://'+cid] == 1,
                'Conflicting kubelet Pod or container results')
        selected[uid] = _select(rows['default', name], uid, cid, sid, syncs)
    return selected


def _streams(inputs):
    """Use only the VM and receipt of each replayed command, including interleaved reads."""
    workers = defaultdict(lambda: defaultdict(list))
    prior = {}
    for line in inputs.read('commands.jsonl').split(b'\n')[:-1]:
        command = decode(line)
        name, args, vm = command['receipt'], tuple(command['argv']), command['vm_id']
        previous, prior[vm] = prior.get(vm), args
        if previous == capture.MAIN_PID and args == (*capture.PYTHON, trace.NATIVE):
            group = 'process'
        elif args[:5] == capture.JOURNAL and args[5].startswith('--cursor='):
            group = 'journal'
        elif args == (*capture.PYTHON, capture.START_LOG_BATCH):
            group = 'logs'
        elif args == (*capture.PYTHON, kata.R04_RAW_TRACES):
            group = 'traces'
        else:
            continue
        workers[vm][group].append(name+'.stdout')
    return workers


def _logs(inputs, roles, current):
    paths = {f'/var/log/pods/default_{name}_{uid}/empty/0.log': uid
             for uid, (name, _, _) in current.items()}
    files, starts = set(), {}
    for role in roles:
        for index, row in enumerate(inputs.document(role)['logs']):
            uid = paths.pop(row['path'])
            device, inode = integer(row['device']), integer(row['inode'])
            require(inode and (device, inode) not in files, 'Reused initial CRI log')
            files.add((device, inode))
            raw = b64decode(row['data'], validate=True)
            starts[uid] = {'role': role, 'index': index, 'sha256': row['sha256'],
                           'wall_ns': analysis.timestamp(raw.split(b' ', 1)[0].decode())}
    require(not paths, 'Missing initial CRI logs')
    return starts


def _operands(document, anchor):
    """Require the selected trace spans and anchor to share a root and Jaeger process."""
    operands = kata.kata_startup_operands(document, anchor)
    record, = document['data']
    spans = {s['spanID']: s for s in record['spans']}
    root = operands['T0']['span_id']
    connected = {root}
    # The unselected StartVM and StartContainer also determine chronological selection.
    operations = {v['operation'] for v in operands.values()}
    for key, span in spans.items():
        if key != anchor['span_id'] and span['operationName'] not in operations:
            continue
        require(span['processID'] == spans[root]['processID'], 'Kata process differs')
        visiting = set()
        while key not in connected:
            require(key not in visiting, 'Cyclic Kata timing reference')
            visiting.add(key)
            parent, = spans[key]['references']
            key = parent['spanID']
        connected.update(visiting)
    return operands


def _traces(inputs, roles, current):
    by_cid = {cid: (uid, sid) for uid, (_, cid, sid) in current.items()}
    traces = {}
    for role in roles:
        batch = inputs.document(role, analysis.TOTAL_CAP)
        for index, row in enumerate(batch['responses']):
            if not row['path'].endswith('?raw=true'):
                continue
            raw = b64decode(row['body'], validate=True)
            document = decode(raw)
            record, = document['data']
            create, = (s for s in record['spans'] if s['operationName'] == 'CreateContainer')
            cid, = (t['value'] for t in create['tags'] if t['key'] == 'container_id')
            uid, sid = by_cid[cid]
            require(uid not in traces, 'Reused initial Kata attempt')
            anchor = kata.anchor(document, cid, sid)
            try:
                operands = _operands(document, anchor)
            except (KeyError, TypeError, IndexError, ValueError) as error:
                raise ValueError(f'Invalid Kata phases for Pod {uid} in {role}[{index}]') from error
            times = [r['timestamp_us'] for r in operands.values()]
            traces[uid] = {'role': role, 'index': index, 'sha256': sha(raw),
                           'trace_id': anchor['trace_id'], 'anchor_span_id': anchor['span_id'],
                           'operands': operands,
                           'deltas_us': [b-a for a, b in zip(times, times[1:])]}
    require(traces.keys() == current.keys(), 'Missing raw Kata phases')
    return traces


def _deployment(stage, log, clock, window):
    origin = window['origin']
    values = {**stage['wall_ns'], 'application': log['wall_ns']}
    require(values['0517'] < values['application'], 'CRI start precedes container creation')
    bounds = {}
    for marker, wall in values.items():
        event = analysis.causal_event(wall, clock)
        require(event['upper_ns'] > origin['before_ns'] and event['lower_ns'] < window['end_ns'],
                'Worker event outside startup interval')
        bounds[marker] = {'lower_ns': event['lower_ns']-origin['after_ns'],
                          'upper_ns': event['upper_ns']-origin['before_ns']}
    return {**stage, 'cri_log': log, 'wall_ns': values, 'elapsed': bounds}


def _worker(inputs, placement, streams, measured, with_traces):
    vm, name = placement['vm_id'], placement['runtime_node']
    current = {uid: (measured['pod_names'][uid], *measured['pairs'][uid])
               for uid, pod in measured['pods'].items() if pod['worker'] == name}
    require(len(current) == 50, 'Expected 50 current Pods per worker')
    boot = measured['worker_boot_ids'][name]
    before, after = streams['process']
    process = trace.process_identity(inputs.document(before), boot=boot, executable_sha256=KUBELET)
    journal, = streams['journal']
    entries = inputs.read(journal).split(b'\n', 1)[1]
    stages = kubelet_stages(entries, boot, process['pid'], current)
    logs = _logs(inputs, streams['logs'], current)
    traces = _traces(inputs, streams['traces'], current) if with_traces else {}
    clock_role = f'clock-node-{vm}.json'
    clock = analysis.validate_causal_clock(inputs.document(clock_role), inputs.token,
                                           f'node-{vm}', resource=True)
    pods = {}
    order = sorted(current, key=lambda uid: (stages[uid]['wall_ns']['0500'], uid))
    for rank, uid in enumerate(order, 1):
        pod, cid, sid = current[uid]
        deployment = _deployment(stages[uid], logs[uid], clock, measured['phase_clocks'])
        pods[uid] = {'pod_name': pod, 'worker_rank': rank, 'container_id': cid, 'sandbox_id': sid,
                     'deployment': deployment, 'kata': traces.get(uid)}
    return {'vm_id': vm, 'boot_id': boot, 'node_uid': clock['node_uid'],
            'clock': clock_role, 'owner_boot_id': clock['reference']['boot_id'],
            'kubelet': {'pid': process['pid'], 'start_ticks': process['start_ticks'],
                        'executable_sha256': KUBELET, 'process_roles': [before, after],
                        'journal': journal},
            'pods': pods}


def breakdown(inputs, measured, runtime):
    """Project one replayed startup without reading the original workspace or private paths."""
    require('phase_clocks' in measured, 'Missing R07 startup phase observations')
    streams = _streams(inputs)
    workers = [_worker(inputs, p, streams[p['vm_id']], measured, runtime != 'runc')
               for p in inputs.result['placements']]
    return {'submission': measured['phase_clocks']['origin'], 'workers': workers}
