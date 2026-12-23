"""Pure current-identity Kata evidence checks; no clock alignment or host application PID."""

import hashlib
import json
import base64
from copy import copy
import csv
import io
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace

from modules.benchmarks import result_bundle
from modules.benchmarks.empty import trace as raw_trace
from modules.benchmarks.empty.trace import require
from modules.benchmarks import analysis
from modules.benchmarks.empty.analysis import correlated_selection, parse_event

CID = re.compile(r'[0-9a-f]{64}')
R04_BUNDLE_CAP = 320 * 1024 * 1024
R04_READ_CAP = 64 * 1024 * 1024
R04_NATIVE_CAP = 32 * 1024 * 1024
R04_PHASE_READ_CAP = 32 * 1024 * 1024
R04_UNRESOLVED = ('0400', '0401', '0200', '0202', '0204', '0504', '0505', '0517')
R04_CLOUD_SLOTS = ('kubectl_start', 'kubectl_parsed', 'api_workload_arrived',
    'controller_read_workload', 'controller_unpacked_workload', 'api_pod_created',
    'scheduler_read_pod', 'scheduled_pod', 'kubelet_pod_received',
    'kubelet_created_cgroup', 'kubelet_mounted_volume', 'kubelet_applied_sandbox',
    'kubelet_created_container', 'started_application')
R04_KATA_SLOTS = ('kata_create_runtime', 'kata_create_vm', 'kata_connect_to_vm',
                  'kata_create_container_and_launch')
R04_KATA_DEPLOYMENT_SLOTS = ('kubelet_pod_received', 'kubelet_created_cgroup',
                             'kubelet_mounted_volume', 'started_application')
R04_EXPORT_IDENTITIES = ('pod_uid', 'pod_name', 'container_id', 'sandbox_id')


class _R04Inputs:
    """Authenticate the complete portable bundle, then charge each selected read once."""

    def __init__(self, directory):
        self.root = Path(directory).resolve(strict=True)
        require(self.root == Path(directory).absolute(), 'Noncanonical R04 bundle root')
        fd = os.open(self.root/'result.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(fd)
            require(stat.S_ISREG(before.st_mode) and before.st_size <= 1024*1024,
                    'R04 manifest bound')
            raw = bytearray()
            while len(raw) <= 1024*1024:
                part = os.read(fd, min(65536, 1024*1024+1-len(raw)))
                if not part:
                    break
                raw.extend(part)
            after = os.fstat(fd)
            identity = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
            require(len(raw) == before.st_size and all(getattr(before, key) == getattr(after, key)
                    for key in identity),
                    'R04 manifest changed or exceeded bound')
        finally:
            os.close(fd)
        declared = analysis.decode(bytes(raw))
        artifacts = declared['artifacts']
        require(isinstance(artifacts, dict) and 0 < len(artifacts) <= 4096,
                'R04 artifact count bound')
        sizes = [row['size'] for row in artifacts.values()]
        require(all(isinstance(size, int) and not isinstance(size, bool)
                    and 0 <= size <= R04_NATIVE_CAP for size in sizes)
                and sum(sizes) <= R04_BUNDLE_CAP, 'R04 bundle byte bound')
        self.receipt = result_bundle.load_result_bundle(self.root)
        require(self.receipt == declared, 'R04 manifest changed during authentication')
        self.artifacts = artifacts
        self.remaining = R04_READ_CAP
        self.cache = {}

    def read(self, role, cap=raw_trace.RAW_CAP):
        """Use the shared stable-FD/hash reader, preserving bundle role identities."""
        require(role in self.artifacts, 'Missing R04 artifact '+role)
        row = self.artifacts[role]
        require(isinstance(row['size'], int) and not isinstance(row['size'], bool)
                and row['size'] <= cap, 'R04 input byte bound')
        if role not in self.cache:
            require(row['size'] <= self.remaining, 'R04 cumulative read bound')
            self.remaining -= row['size']
            self.cache[role] = analysis.read_input(self.root, {
                'path': row['path'], 'bytes': row['size'], 'sha256': row['sha256'][7:]},
                row['size'], cap)
        return self.cache[role]

    def document(self, role):
        """Decode only an authenticated explicitly bounded artifact."""
        return analysis.decode(self.read(role))

    def projection(self, budget):
        """Reuse authenticated inputs; bound additional phase-source reads independently."""
        projection = copy(self)
        projection.cache = dict(self.cache)
        projection.remaining = budget
        return projection

    def lock(self):
        """Bind the adjacent portable lock bytes, without renewing their runtime claims."""
        size = (self.root/'experiment_lock.json').lstat().st_size
        require(size <= min(raw_trace.RAW_CAP, self.remaining), 'R04 lock/read byte bound')
        self.remaining -= size
        return analysis.read_input(self.root, {'path': 'experiment_lock.json', 'bytes': size,
            'sha256': self.receipt['lock_sha256'][7:]}, size, raw_trace.RAW_CAP)

def _r04_ref(event):
    return {key: event[key] for key in ('file', 'line', 'raw_sha256', 'file_sha256',
        'component', 'node_uid', 'boot_id', 'source_sha256', 'process_pid')}


def _r04_submission(inputs, job, controller, run_id, successor=False):
    """Bind one retained create invocation and raw marker, without executable or clock proof."""
    # Native JSON operands use exact types so booleans cannot pass as integer identities/exits.
    # pylint: disable=unidiomatic-typecheck
    if 'measured.request.json' not in inputs.artifacts:
        require(not successor, 'Missing R04 successor measured request')
        return None  # Older bundles retain their five joins without submission evidence.
    request_raw = inputs.read('measured.request.json')
    commands_raw = inputs.read('commands.jsonl')
    lines = commands_raw.splitlines()
    require(len(lines) <= 2048, 'R04 command count bound')
    candidates = []
    for number, line in enumerate(lines, 1):
        command = analysis.decode(line)
        prefix = command['receipt']
        if prefix+'.stdin' in inputs.artifacts and inputs.read(prefix+'.stdin') == request_raw:
            candidates.append((number, line, command))
    require(len(candidates) == 1, 'R04 missing/ambiguous measured submit command')
    number, command_line, command = candidates[0]
    prefix = command['receipt']
    require(type(command['vm_id']) is int and command['vm_id'] == controller
            and type(command['returncode']) is int and command['returncode'] == 0
            and command['argv'] == ['/usr/bin/kubectl', '--namespace=default',
                '--request-timeout=10s', 'create', '-f', '-', '-o', 'json'],
            'R04 measured submit command differs')
    labels = {'continuum.io/run': run_id.replace('-', ''), 'continuum.io/phase': 'measured'}
    require(type(job.get('labels')) is dict
            and all(job['labels'].get(key) == value for key, value in labels.items()),
            'R04 measured submit completed Job labels differ')
    request = analysis.decode(request_raw)
    response = inputs.document(prefix+'.stdout')
    for document in (request, response):
        require(type(document) is dict and document.get('apiVersion') == 'batch/v1'
                and document.get('kind') == 'Job', 'R04 measured submit is not a Job')
        metadata = document.get('metadata')
        require(type(metadata) is dict and metadata.get('namespace') == 'default'
                and metadata.get('name') == job['name']
                and type(metadata.get('labels')) is dict
                and all(metadata['labels'].get(key) == value for key, value in labels.items()),
                'R04 measured submit Job/run/phase differs')
    require(response['metadata'].get('uid') == job['uid'], 'R04 measured submit Job UID differs')
    stderr = inputs.read(prefix+'.stderr')
    if successor:
        # pylint: disable-next=import-outside-toplevel
        from modules.benchmarks.empty_kata.timing_inputs import accept_create_stderr
        require(accept_create_stderr(stderr, inputs.read(prefix+'.stdout'), request),
                'R04 successor measured create differs')
    markers = []
    for marker_number, line in enumerate(stderr.splitlines(), 1):
        require(len(line) <= analysis.LINE_CAP, 'R04 submit stderr line bound')
        if re.search(rb'\[CONTINUUM\]\s+0400\b', line):
            require(re.fullmatch(rb'I\S+ \S+ +[0-9]+ kubectl\.go:32\] '
                    rb'%!s\(int64=[0-9]+\) \[CONTINUUM\] 0400', line) is not None,
                    'R04 measured submit producer framing differs')
            event = parse_event(line.decode())
            require(event['event'] == '0400' and event['lexical_payload'] == '',
                    'R04 measured submit marker differs')
            markers.append((marker_number, line, event['timestamp_ns']))
    require(len(markers) <= 1, 'Duplicate R04 measured submit marker')
    if not markers:
        return None
    marker_number, line, timestamp = markers[0]
    def source(role):
        """Reference one authenticated artifact without adding another read."""
        return {'file': inputs.artifacts[role]['path'],
                'file_sha256': inputs.artifacts[role]['sha256'][7:]}
    submission = {**source(prefix+'.stderr'), 'line': marker_number,
        'raw_sha256': analysis.sha(line), 'timestamp_ns': timestamp, 'vm_id': controller,
        'job_uid': job['uid'], 'command': {**source('commands.jsonl'), 'line': number,
            'raw_sha256': analysis.sha(command_line)},
        'request': source('measured.request.json'), 'stdin': source(prefix+'.stdin'),
        'response': source(prefix+'.stdout')}
    if successor:
        create_line = stderr.splitlines()[1]
        create = analysis.decode(create_line.split(b'[CONTINUUM-R04-CORRELATED-v1] ', 1)[1])
        submission['create'] = {**source(prefix+'.stderr'), 'line': 2,
            'raw_sha256': analysis.sha(create_line), 'timestamp_ns': create['wall_ns'],
            'event': '0401', 'phase': 'pre_create', 'component': 'kubectl',
            'process_pid': create['pid'], 'job_uid': create['job_uid'],
            'job_name': create['job_name'], 'namespace': create['namespace'],
            'resource_version': create['resource_version']}
    return submission


def _r04_parse(text):
    """Accept only the separately versioned successor's exact producer boundaries."""
    # pylint: disable=unidiomatic-typecheck,too-many-locals
    match = re.fullmatch(
        r'I(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]) '
        r'(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6} +'
        r'([1-9][0-9]*) continuum_r04\.go:(92|35|34)\] '
        r'\[CONTINUUM-R04-CORRELATED-v1\] (\{[^\r\n]+\})', text)
    require(match is not None and len(match[3].encode()) <= 8192,
            'R04 successor producer framing differs')
    body = analysis.decode(match[3])
    common = {'schema_version', 'event', 'wall_ns', 'component', 'pid', 'local_event_id',
              'namespace', 'resource_version', 'phase'}
    pod = {'pod_name', 'pod_uid'}
    fields = {
        '0200': ({'request_id', 'job_name', 'job_uid'}, 'apiserver', 'apf_arrival', '92'),
        '0202': (pod | {'request_id', 'owner_job_uid', 'owner_kind', 'owner_controller'},
                 'apiserver', 'apf_arrival', '92'),
        '0204': (pod | {'request_id', 'owner_job_uid', 'owner_kind', 'owner_controller'},
                 'apiserver', 'apf_arrival', '92'),
        '0504': (pod | {'sync_id'}, 'kubelet', 'make_pod_data_dirs', '35'),
        '0505': (pod | {'sync_id'}, 'kubelet', 'runtime_sync_pod', '35'),
        '0517': (pod | {'sync_id', 'container_id', 'container_name', 'container_attempt',
                       'sandbox_id', 'sandbox_attempt'}, 'kubelet', 'pre_start_container', '34')}
    require(type(body) is dict and body.get('event') in fields, 'Unknown R04 successor event')
    extra, component, phase, source_line = fields[body['event']]
    require(set(body) == common | extra and type(body['schema_version']) is int
            and body['schema_version'] == 1 and body['component'] == component
            and body['phase'] == phase and match[2] == source_line
            and body['pid'] == int(match[1]), 'R04 successor schema/producer differs')
    numbers = {'wall_ns', 'pid', 'local_event_id', 'request_id', 'sync_id'} & set(body)
    for key in numbers:
        require(analysis.integer(body[key]) > 0, 'R04 successor integer identity differs')
    for key in ('container_attempt', 'sandbox_attempt'):
        if key in body:
            require(analysis.integer(body[key]) <= 4294967295, 'R04 successor attempt differs')
    for key in set(body) - numbers - {'schema_version', 'container_attempt', 'sandbox_attempt',
                                     'owner_controller', 'owner_kind', 'owner_job_uid'}:
        require(type(body[key]) is str and 0 < len(body[key].encode()) <= 512,
                'R04 successor string differs')
    if component == 'apiserver':
        require(body['request_id'] == body['local_event_id'], 'R04 request/local ID differs')
        if body['event'] != '0200':
            require((body['owner_kind'] is None and body['owner_controller'] is None
                     and body['owner_job_uid'] is None) or
                    (body['owner_kind'] == 'Job' and body['owner_controller'] is True
                     and type(body['owner_job_uid']) is str
                     and 0 < len(body['owner_job_uid'].encode()) <= 512),
                    'R04 successor owner schema differs')
    else:
        require(body['sync_id'] == body['local_event_id'], 'R04 sync/local ID differs')
    return {'event': body['event'], 'timestamp_ns': body['wall_ns'], 'structured': body,
            'protocol': 'r04-correlated-v1', 'lexical_payload': ''}


def _r04_successor_selection(events, job, uid=None, name=None, terminal=None, cri=None):
    """Join independent API requests and only the successfully selected runtime sync."""
    def unique(code, identity):
        candidates = [event for event in events if event['event'] == code
                      and all(event['structured'].get(key) == value
                              for key, value in identity.items())]
        require(len(candidates) == 1, 'R04 missing/ambiguous successor '+code)
        return candidates[0]
    if uid is None:
        event = unique('0200', {'job_uid': job['uid']})
        require(event['structured']['namespace'] == 'default'
                and event['structured']['job_name'] == job['name'], 'R04 successor Job differs')
        return {'0200': event}
    selected = {code: unique(code, {'pod_uid': uid}) for code in ('0202', '0204')}
    for event in selected.values():
        body = event['structured']
        require(body['owner_job_uid'] == job['uid'] and body['owner_kind'] == 'Job'
                and body['owner_controller'] is True, 'R04 successor Pod owner differs')
    require(selected['0202']['structured']['request_id'] !=
            selected['0204']['structured']['request_id'] and
            selected['0202']['structured']['resource_version'] !=
            selected['0204']['structured']['resource_version'], 'R04 independent requests differ')
    sync = terminal['structured']['sync_id']
    for code in ('0504', '0505', '0517'):
        candidates = [event for event in events if event['event'] == code
                      and event['file'] == terminal['file']
                      and event['process_pid'] == terminal['process_pid']
                      and (event['structured']['sync_id'] == sync or
                           (code == '0517' and event['structured']['container_id'] ==
                            cri['container_id']))]
        require(len(candidates) == 1, 'R04 missing/ambiguous successor sync '+code)
        event = candidates[0]
        require(event['structured']['sync_id'] == sync
                and event['structured']['pod_uid'] == uid, 'R04 successor sync Pod differs')
        selected[code] = event
    for event in selected.values():
        require(event['structured']['namespace'] == 'default'
                and event['structured']['pod_name'] == name, 'R04 successor Pod differs')
    start = selected['0517']['structured']
    for key in ('container_id', 'sandbox_id', 'container_name',
                'container_attempt', 'sandbox_attempt'):
        require(type(start[key]) is type(cri[key]) and start[key] == cri[key],
                'R04 successor current CRI '+key+' differs')
    return selected


def _r04_streams(inputs, timing, nodes, worker, successor=False):
    """Recheck raw projection and the original component process continuity."""
    # pylint: disable=too-many-locals
    events = []
    require(len(nodes) == 2 and str(worker) in nodes, 'R04 node allocation differs')
    controller, = (node for key, node in nodes.items() if key != str(worker))
    components = ('controller-manager', 'scheduler', 'kubelet')
    for component in components + (('apiserver',) if successor else ()):
        row, process = timing['streams'][component], timing['processes'][component]
        require({'node_uid': row['node_uid'], 'boot_id': row['boot_id']} ==
                (nodes[str(worker)] if component == 'kubelet' else controller),
                'R04 component node/boot differs')
        for suffix in ('before', 'after'):
            native = inputs.document('timing.'+component+'.process.'+suffix)
            identity = raw_trace.process_identity(native, boot=row['boot_id'],
                executable_sha256=process['executable_sha256'],
                container_id=process.get('container_id'))
            require(identity == process, 'R04 component process continuity differs')
        raw = inputs.read('timing.'+component+'.log')
        require(inputs.artifacts['timing.'+component+'.log']['path'] ==
                timing['streams_base']+'/'+row['path'], 'R04 stream path differs')
        if component == 'kubelet':
            require(row['source_sha256'] == process['executable_sha256'],
                    'R04 kubelet source executable differs')
            native = inputs.read('timing.kubelet.journal.jsonl', R04_NATIVE_CAP)
            require(analysis.sha(native) == row['projection']['native_sha256'],
                    'R04 native journal hash differs')
            cursor = inputs.read('timing.kubelet.cursor')
            cursors = re.findall(rb'^-- cursor: (\S+)$', cursor, re.MULTILINE)
            lines = native.splitlines(keepends=True)
            require(len(cursors) == 1 and lines and
                    analysis.decode(lines[0])['__CURSOR'] == cursors[0].decode(),
                    'R04 exact journal cursor differs')
            projected = raw_trace.journal_messages(b''.join(lines[1:]), row['boot_id'],
                process['pid'], native_cap=R04_NATIVE_CAP)
        else:
            native = inputs.read('timing.'+component+'.cri')
            projected = raw_trace.cri_messages(native)
            captures = []
            for suffix in ('before', 'after'):
                inspection = inputs.document('timing.'+component+'.1.inspect.'+suffix+'.json')
                status = inspection['status']
                require(status['id'] == process['container_id'].removeprefix('containerd://')
                        and inspection['info']['pid'] == process['host_pid']
                        and status['metadata']['attempt'] == 0
                        and status['imageRef'].endswith('@sha256:'+row['source_sha256']),
                        'R04 component CRI/source differs')
                capture = inputs.document('timing.'+component+'.log.'+suffix+'.json')
                payload = base64.b64decode(capture['data'], validate=True)
                require(capture['boot_id'] == row['boot_id']
                        and capture['path'] == status['logPath']
                        and capture['bytes'] == len(payload)
                        and capture['sha256'] == analysis.sha(payload), 'R04 native log differs')
                captures.append((capture, payload))
            require(captures[0][0]['device'] == captures[1][0]['device']
                    and captures[0][0]['inode'] == captures[1][0]['inode']
                    and native == captures[1][1] and native.startswith(captures[0][1]),
                    'R04 component log rotated/truncated')
        require(projected == raw, 'R04 component projection differs')
        file_sha256 = analysis.sha(raw)
        lines = raw.splitlines()
        require(len(lines) <= 100000, 'R04 stream line bound')
        for number, line in enumerate(lines, 1):
            require(len(line) <= analysis.LINE_CAP, 'R04 event line bound')
            text = line.decode()
            if successor and '[CONTINUUM-R04-CORRELATED-v1]' in text:
                parsed = _r04_parse(text)
            elif '[CONTINUUM-R03-CORRELATED-v1]' in text:
                parsed = parse_event(text)
            else:
                continue
            body = parsed['structured']
            require(body['component'] == component and body['pid'] == process['pid'],
                    'R04 typed component/process differs')
            events.append({**parsed, 'component': component, 'process_pid': process['pid'],
                'file': inputs.artifacts['timing.'+component+'.log']['path'], 'line': number,
                'raw_sha256': analysis.sha(line), 'file_sha256': file_sha256,
                'node_uid': row['node_uid'], 'boot_id': row['boot_id'],
                'source_sha256': row['source_sha256']})
    require(len(events) <= 10000, 'R04 typed event bound')
    if successor:
        requests = [event['structured']['request_id'] for event in events
                    if event['protocol'] == 'r04-correlated-v1'
                    and event['component'] == 'apiserver']
        require(len(set(requests)) == len(requests), 'R04 duplicate request identity')
    return events


def _r04_native(inputs, worker, expected_paths):
    """Recover existing native CRI batches and exact application log observations."""
    bindings, logs = {}, {}
    commands = inputs.read('commands.jsonl').splitlines()
    require(len(commands) <= 2048, 'R04 command count bound')
    for line in commands:
        command = analysis.decode(line)
        prefix = command['receipt']
        if prefix+'.stdin' not in inputs.artifacts:
            continue
        request_raw = inputs.read(prefix+'.stdin')
        try:
            request = analysis.decode(request_raw)
        except ValueError:
            continue  # Non-JSON workload manifests are not native observation requests.
        if not isinstance(request, dict):
            continue
        batch = set(request) == {'cids'}
        log = request.get('action') == 'log' and request.get('path') in expected_paths
        if not batch and not log:
            continue
        program = BINDINGS if batch else raw_trace.NATIVE
        require(command['vm_id'] == worker and command['returncode'] == 0
                and command['argv'] == ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', program]
                and not inputs.read(prefix+'.stderr'), 'R04 native command differs')
        document = inputs.document(prefix+'.stdout')
        source = {'file': inputs.artifacts[prefix+'.stdout']['path'],
                  'file_sha256': inputs.artifacts[prefix+'.stdout']['sha256'][7:]}
        if log:
            require(request['path'] not in logs, 'Duplicate R04 application log observation')
            logs[request['path']] = {'capture': document, 'source': source}
            continue
        require('error_type' not in document and 1 <= len(request['cids']) <= 16
                and [row['cid'] for row in document['containers']] == request['cids'],
                'R04 native CRI batch differs')
        for row in document['containers']:
            cid, sid = row['cid'], row['sid']
            require(CID.fullmatch(cid) and CID.fullmatch(sid) and cid not in bindings
                    and len(row['commands']) == 6, 'R04 native CRI identity reused')
            inspected = []
            for record, args in zip(row['commands'][:2], (
                    ['crictl', 'inspect', '-o', 'json', cid],
                    ['crictl', 'inspectp', '-o', 'json', sid])):
                require(record['argv'] == args and isinstance(record['returncode'], int)
                        and not isinstance(record['returncode'], bool)
                        and record['returncode'] == 0 and not record.get('cleanup_errors')
                        and not base64.b64decode(record['stderr'], validate=True),
                        'R04 native CRI readback differs')
                native = base64.b64decode(record['stdout'], validate=True)
                require(len(native) <= 1024*1024, 'R04 CRI object bound')
                inspected.append((analysis.decode(native), analysis.sha(native)))
            bindings[cid] = (document['boot_id'], *inspected, source)
    require(len(bindings) == 100 and set(logs) == expected_paths,
            'R04 native identity/log coverage incomplete')
    return bindings, logs


def _r04_adjacent_stages(pods, starts, clocks, nodes, worker, submission, job_events, staged):
    """Retain raw adjacent bounds from already authenticated successor operands."""
    # pylint: disable=too-many-locals
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata.timing_inputs import LEGACY_CODES
    order = (*LEGACY_CODES, 'application')
    controller, = (key for key in nodes if key != str(worker))
    output = []
    for pod in pods:
        uid = pod['pod_uid']
        points = []
        for code in order:
            point = {'code': code, 'status': 'held_identity'}
            try:
                if code == 'application':
                    start = starts[uid]
                    clock_id, source = start['clock_id'], start
                    timestamp = start['interval']['raw_ns']
                elif code in ('0400', '0401'):
                    require(str(submission['vm_id']) == controller,
                            'R04 submission controller clock differs')
                    clock_id = 'node-'+controller
                    source = submission if code == '0400' else submission['create']
                    timestamp = source['timestamp_ns']
                else:
                    event = {**job_events, **staged[uid]}[code]
                    clock_id = 'node-'+(str(worker) if event['component'] == 'kubelet'
                                       else controller)
                    source, timestamp = _r04_ref(event), event['timestamp_ns']
                clock = clocks[clock_id]
                point.update(clock_id=clock_id, source=source, timestamp_ns=timestamp,
                             node_uid=clock['node_uid'], boot_id=clock['boot_id'])
                if code not in ('0400', '0401'):
                    require(source['node_uid'] == clock['node_uid']
                            and source['boot_id'] == clock['boot_id'],
                            'R04 stage Node/boot differs from its selected clock')
                require({'node_uid': clock['node_uid'], 'boot_id': clock['boot_id']} ==
                        nodes[clock_id.removeprefix('node-')], 'R04 stage clock identity differs')
                analysis.integer(timestamp)
                point['status'] = 'outside_enclosure'
                point['interval'] = analysis.causal_event(timestamp, clock)
                point['status'] = 'enclosed'
            except (ValueError, KeyError, TypeError) as error:
                point['detail'] = str(error)[:512]
            points.append(point)
        intervals = []
        for before, after in zip(points, points[1:]):
            row = {'before': before['code'], 'after': after['code']}
            if any(point['status'] != 'enclosed' for point in (before, after)):
                row['status'] = ('outside_enclosure' if any(
                    point['status'] == 'outside_enclosure' for point in (before, after))
                    else 'held_identity')
            else:
                first, last = before['interval'], after['interval']
                same = before['clock_id'] == after['clock_id']
                row['same_clock'] = same
                if same:
                    elapsed = last['raw_ns']-first['raw_ns']
                    row['elapsed_ns'] = elapsed
                    lower = upper = elapsed
                else:
                    lower = last['lower_ns']-first['upper_ns']
                    upper = last['upper_ns']-first['lower_ns']
                    row.update(elapsed_lower_ns=lower, elapsed_upper_ns=upper)
                row['status'] = 'ordered' if lower > 0 else 'reversed' if upper < 0 else 'overlap'
            intervals.append(row)
        holds = [row['before']+'->'+row['after']+': '+row['status']
                 for row in intervals if row['status'] != 'ordered']
        output.append({'pod_uid': uid, 'status': 'held' if holds else 'ordered',
                       'boundaries': points, 'intervals': intervals, 'holds': holds})
    return {'kind': 'KataR04AdjacentStageBounds', 'boundary_order': list(order), 'pods': output,
            'ordered_pods': sum(row['status'] == 'ordered' for row in output),
            'held_pods': sum(row['status'] == 'held' for row in output),
            'calibrated': False, 'scientific_qualified': False, 'legacy_csv_qualified': False,
            'clock_qualified': False, 'timing_qualified': False,
            'fourteen_stages_qualified': False, 'csv_families_qualified': False,
            'scope': 'Raw causal ordering only; no calibrated timing '
                     'or stage-semantics qualification'}


def _r04_causal_report(inputs, pods, nodes, worker, *, submission=None,
                       job_events=None, staged=None):
    """Replay optional raw causal operands; failure holds only this additional report."""
    # Exact JSON types and finite native operands are part of the evidence contract.
    # pylint: disable=too-many-locals,unidiomatic-typecheck
    report = {'kind': 'KataR04OfflineCausalIntegrity', 'status': 'held', 'starts': [],
              'errors': [], 'clock_qualified': False, 'timing_qualified': False,
              'fourteen_stages_qualified': False, 'csv_families_qualified': False,
              'source': {'file': inputs.artifacts['causal-inputs.json']['path'],
                         'file_sha256': inputs.artifacts['causal-inputs.json']['sha256'][7:]}}
    try:
        # pylint: disable-next=import-outside-toplevel
        from modules.benchmarks.empty_kata.timing_inputs import START_LOG_BATCH
        def pinned(path, digest, cap, size=None):
            analysis.digest(digest)
            roles = [role for role, row in inputs.artifacts.items() if row['path'] == path]
            require(len(roles) == 1, 'Missing/ambiguous causal artifact path')
            row = inputs.artifacts[roles[0]]
            require(row['sha256'] == 'sha256:'+digest
                    and (size is None or analysis.integer(size) == row['size']),
                    'Causal artifact pin differs')
            return inputs.read(roles[0], cap)
        causal = inputs.document('causal-inputs.json')
        require(causal['kind'] == 'KataR04RawCausalInputs' and causal['complete'] is True
                and causal['errors'] == [], 'Raw R04 causal inputs incomplete')
        starts = causal['starts']
        require(type(starts) is dict and len(starts) == 100
                and set(starts) == {pod['pod_uid'] for pod in pods},
                'R04 causal initial Pod coverage differs')
        require(0 < analysis.integer(causal['batch_commands']) <= 64
                and analysis.integer(causal['read_bytes']) <= 16*1024*1024
                and set(causal['attempts']) == set(starts)
                and all(0 < analysis.integer(count) <= 8
                        for count in causal['attempts'].values()),
                'R04 causal capture budget differs')
        commands = [analysis.decode(line) for line in inputs.read('commands.jsonl').splitlines()]
        require(len(commands) <= 2048, 'R04 causal command count bound')
        pins, clocks, reference, names = causal['clock_files'], {}, None, set()
        require(type(pins) is dict and set(pins) == {'node-'+key for key in nodes},
                'R04 causal clock allocation differs')
        for clock_id, pin in pins.items():
            require(pin['path'] not in names, 'Duplicate R04 causal clock path')
            names.add(pin['path'])
            raw = pinned(pin['path'], pin['sha256'], 4*1024*1024, pin['bytes'])
            clock = analysis.validate_causal_clock(analysis.decode(raw),
                inputs.receipt['run_id'].replace('-', ''), clock_id)
            node = nodes[clock_id.removeprefix('node-')]
            require({'node_uid': clock['node_uid'], 'boot_id': clock['boot_id']} == node
                    and reference in (None, clock['reference']),
                    'R04 causal Node/reference differs')
            clocks[clock_id], reference = clock, clock['reference']
        selected, native_names, selected_bytes = [], set(), 0
        for pod in pods:
            uid = pod['pod_uid']
            start = starts[uid]
            for key, value in {'pod_uid': uid, 'container_id': pod['container_id'],
                               'sandbox_id': pod['sandbox_id'], 'container_attempt': 0,
                               'sandbox_attempt': 0}.items():
                require(type(start[key]) is type(value) and start[key] == value,
                        'R04 causal current CRI '+key+' differs')
            path = '/var/log/pods/default_'+pod['pod_name']+'_'+uid+'/empty/0.log'
            require(start['path'] == path and start['file'] not in names | native_names,
                    'R04 causal Start path differs/reused')
            names.add(start['file'])
            raw = pinned(start['file'], start['file_sha256'], 65536)
            selected_bytes += len(raw)
            require(selected_bytes <= causal['read_bytes'],
                    'R04 causal selected byte budget differs')
            native = start['native_read']
            require(native['file'] not in names, 'R04 causal native/Start path reused')
            native_raw = pinned(native['file'], native['file_sha256'], 2*1024*1024)
            document = analysis.decode(native_raw)
            logs = document['logs']
            require(document['boot_id'] == nodes[str(worker)]['boot_id']
                    and type(logs) is list and 1 <= len(logs) <= 16
                    and len({row['path'] for row in logs}) == len(logs)
                    and all(analysis.integer(row.get('bytes', 0)) <= 65536 for row in logs)
                    and sum(analysis.integer(row.get('bytes', 0)) for row in logs) <= 1024*1024,
                    'R04 causal native batch identity/bound differs')
            if native['file'] not in native_names:
                native_names.add(native['file'])
                require(len(native_names) <= causal['batch_commands'],
                        'R04 causal selected batch budget differs')
                candidates = [command for command in commands
                    if command['receipt']+'.stdout' in inputs.artifacts
                    and inputs.artifacts[command['receipt']+'.stdout']['sha256'] ==
                    'sha256:'+native['file_sha256']]
                require(len(candidates) == 1, 'R04 causal native command missing/ambiguous')
                command = candidates[0]
                prefix = command['receipt']
                require(type(command['vm_id']) is int and command['vm_id'] == worker
                        and type(command['returncode']) is int and command['returncode'] == 0
                        and command['argv'] == ['sudo', '-n', '/usr/bin/python3', '-I', '-B',
                                                 '-c', START_LOG_BATCH]
                        and not inputs.read(prefix+'.stderr')
                        and inputs.read(prefix+'.stdout', 2*1024*1024) == native_raw
                        and inputs.document(prefix+'.stdin') == {'paths': [row['path']
                                                                          for row in logs]},
                        'R04 causal native command custody differs')
            observations = [row for row in logs if row['path'] == path]
            require(len(observations) == 1, 'R04 causal native path missing/ambiguous')
            observation = observations[0]
            require('error_type' not in observation and 'missing' not in observation
                    and analysis.integer(observation['device']) > 0
                    and analysis.integer(observation['inode']) > 0
                    and analysis.integer(observation['bytes']) == len(raw)
                    and observation['sha256'] == analysis.sha(raw)
                    and base64.b64decode(observation['data'], validate=True) == raw,
                    'R04 causal Start is not exact native bytes')
            raw_trace.cri_messages(raw)
            markers = [(number, line) for number, line in enumerate(raw.splitlines(), 1)
                       if b'Start the application' in line]
            require(len(markers) == 1 and analysis.integer(start['line']) == markers[0][0]
                    and analysis.digest(start['raw_sha256']) == analysis.sha(markers[0][1])
                    == pod['application']['raw_sha256'],
                    'R04 causal Start marker differs/ambiguous')
            event = parse_event(markers[0][1].decode())
            require(event['event'] == 'application', 'R04 causal marker is not application Start')
            before, after = (analysis.integer(start['owner_before_ns']),
                             analysis.integer(start['owner_after_ns']))
            require(before <= after and all(clock['samples'][0]['after_ns'] <= before
                    and clock['samples'][-1]['before_ns'] >= after for clock in clocks.values()),
                    'R04 causal observers do not enclose native read')
            selected.append({'pod_uid': uid,
                'clock_id': 'node-'+str(worker), **nodes[str(worker)],
                'interval': analysis.causal_event(event['timestamp_ns'],
                                                  clocks['node-'+str(worker)]),
                'file': start['file'], 'file_sha256': start['file_sha256'],
                'line': start['line'], 'raw_sha256': start['raw_sha256'],
                'native_read': native, 'owner_before_ns': before, 'owner_after_ns': after})
        report.update(status='verified', starts=selected, clock_files=pins, reference=reference)
        if staged is not None:
            report['stages'] = _r04_adjacent_stages(pods, {row['pod_uid']: row for row in selected},
                clocks, nodes, worker, submission, job_events, staged)
    except (ValueError, KeyError, TypeError, OSError, UnicodeError, RecursionError) as error:
        report['errors'].append({'type': type(error).__name__, 'detail': str(error)[:512]})
    return report


def kata_startup_operands(document, current):
    """Select historical span operands within one authenticated CID/SID trace."""
    require(isinstance(document, dict), 'R04 exact trace response is not an object')
    selected = anchor(document, current['container_id'], current['sandbox_id'])
    require(selected == current, 'R04 exact trace proof changed')
    record, = document['data']
    spans = record['spans']
    for span in spans:
        require(analysis.integer(span['startTime']) > 0
                and analysis.integer(span['duration']) >= 0,
                'R04 Kata span time/unit differs')
    ordered = sorted(spans, key=lambda span: span['startTime'])
    root = ordered[0]
    require(root['operationName'] == 'rootSpan' and not root.get('references')
            and sum(span['startTime'] == root['startTime'] for span in spans) == 1,
            'R04 earliest span is not an unambiguous rootSpan')
    groups = {name: [span for span in ordered if span['operationName'] == name]
              for name in ('StartVM', 'connect', 'ttrpc.StartContainer')}
    require([len(rows) for rows in groups.values()] == [2, 1, 2],
            'R04 missing/duplicate Kata phase operations')
    for name in ('StartVM', 'ttrpc.StartContainer'):
        require(groups[name][0]['startTime'] < groups[name][1]['startTime'],
                'R04 ambiguous chronological Kata operation')
    vm, connect, container = (groups['StartVM'][0], groups['connect'][0],
                               groups['ttrpc.StartContainer'][1])
    require(vm['startTime'] < connect['startTime']
            < groups['ttrpc.StartContainer'][0]['startTime'],
            'R04 Kata chronological selection differs from pinned helper')
    operands = {}
    for label, span, edge in (('T0', root, 'start'), ('T1', vm, 'start'),
                              ('T2', vm, 'end'), ('T3', connect, 'end'),
                              ('T4', container, 'end')):
        require(record['processes'][span['processID']]['serviceName'] == 'kata',
                'R04 Kata operand service differs')
        operands[label] = {'span_id': span['spanID'], 'operation': span['operationName'],
            'edge': edge, 'start_time_us': span['startTime'], 'duration_us': span['duration'],
            'timestamp_us': span['startTime']+(span['duration'] if edge == 'end' else 0)}
    require([row['timestamp_us'] for row in operands.values()] == sorted(
        row['timestamp_us'] for row in operands.values()), 'R04 Kata operands reversed')
    return operands


def _r04_phase_export(inputs, pods, worker, causal):
    """Add optional identity-preserving phase rows; older/partial bundles remain held."""
    # pylint: disable=too-many-locals,unidiomatic-typecheck
    report = {'kind': 'KataR04IdentityPhaseExport', 'cloud': {'status': 'held', 'rows': []},
        'kata': {'status': 'held', 'rows': []}, 'errors': [],
        'calibrated': False, 'scientific_qualified': False, 'clock_qualified': False,
        'fourteen_stages_qualified': False, 'csv_families_qualified': False,
        'semantics': {'commit': '2e1d6ed1022b660beb5b859fb8d21e327d8e97c7',
            'cloud': {'path': 'application/empty_kata/empty_kata.py',
                'sha256': '86dd64f6d30e392efa3a4aae879a852c22a83fe75abc4410d3365056669753b4'},
            'kata': {'path': 'resource_manager/kube_kata/kube_kata.py',
                'sha256': '79b12db078fcf35ce73dcf00f9252b78e6cc22a1074981d3146e426f71e7f310'}},
        'scope': 'Raw timestamp slots and signed differences, not legacy elapsed-second CSVs; '
                 'no positional Pod/trace join or cross-clock midpoint'}
    identities = {row['pod_uid']: {key: row[key] for key in
                  ('pod_uid', 'pod_name', 'container_id', 'sandbox_id')} for row in pods}
    # Each CSV time is relative to submission. Overlap holds the adjacent order only.
    stages = causal.get('stages', {}).get('pods', [])
    if len(stages) == 100 and all(edge['status'] in ('ordered', 'overlap')
                                  for pod in stages for edge in pod['intervals']):
        report['cloud'] = {'status': 'identity_verified', 'timestamp_unit': 'ns',
            'slot_order': list(R04_CLOUD_SLOTS), 'rows': [
                {**identities[row['pod_uid']], 'slots': dict(zip(R04_CLOUD_SLOTS,
                    row['boundaries'])), 'adjacent_intervals': row['intervals']}
                for row in stages]}
    else:
        report['errors'].append('CLOUD requires 100 enclosed boundary sets without reversals')
    inputs = inputs.projection(R04_PHASE_READ_CAP)
    try:
        proof = inputs.document('trace-proof.json')['pods']
        require(type(proof) is dict and set(proof) == set(identities),
                'R04 trace proof Pod coverage differs')
        by_trace = {}
        for uid, row in proof.items():
            require(all(row[key] == identities[uid][key]
                        for key in ('container_id', 'sandbox_id'))
                    and row['trace_id'] not in by_trace, 'R04 trace proof CID/SID reused/differs')
            by_trace[row['trace_id']] = uid
        commands_raw = inputs.read('commands.jsonl')
        commands = commands_raw.splitlines()
        require(len(commands) <= 2048, 'R04 trace command count bound')
        rows, raw_query = {}, None
        for number, line in enumerate(commands, 1):
            command = analysis.decode(line)
            prefix = command['receipt']
            request = _r04_trace_request(inputs, command, worker)
            if request is None:
                continue
            paths, is_raw, exact = request
            if not exact:
                continue
            require(raw_query is None or raw_query == is_raw, 'R04 mixed exact trace query modes')
            raw_query = is_raw
            require(type(command['returncode']) is int and command['returncode'] == 0
                    and not inputs.read(prefix+'.stderr'), 'R04 trace native command differs')
            raw = inputs.read(prefix+'.stdout', R04_NATIVE_CAP)
            document = analysis.decode(raw)
            require('error_type' not in document and len(document['responses']) == len(paths)
                    and [response['path'] for response in document['responses']] == paths,
                    'R04 exact trace native response differs/incomplete')
            for index, response in enumerate(document['responses']):
                if response['path'] not in exact:
                    continue
                trace_id = exact[response['path']]
                require(trace_id in by_trace and trace_id not in rows,
                        'R04 missing/duplicate/foreign exact trace identity')
                uid = by_trace[trace_id]
                body = base64.b64decode(response['body'], validate=True)
                require(len(body) <= 1024*1024, 'R04 trace body bound')
                operands = kata_startup_operands(analysis.decode(body), proof[uid])
                rows[trace_id] = {**identities[uid], 'trace_id': trace_id, 'operands': operands,
                    'slots': {name: {'before': 'T'+str(i), 'after': 'T'+str(i+1),
                        'timestamp_us': operands['T'+str(i+1)]['timestamp_us'],
                        'raw_delta_us': operands['T'+str(i+1)]['timestamp_us']-
                                        operands['T'+str(i)]['timestamp_us']}
                              for i, name in enumerate(R04_KATA_SLOTS)},
                    'source': {'file': inputs.artifacts[prefix+'.stdout']['path'],
                        'file_sha256': analysis.sha(raw), 'response_index': index,
                        'body_sha256': analysis.sha(body),
                        'trace_sha256': proof[uid]['trace_sha256'],
                        'request_file': inputs.artifacts[prefix+'.stdin']['path'],
                        'request_sha256': inputs.artifacts[prefix+'.stdin']['sha256'][7:],
                        'command_line': number, 'command_raw_sha256': analysis.sha(line),
                        'commands_file': inputs.artifacts['commands.jsonl']['path'],
                        'commands_sha256': analysis.sha(commands_raw)}}
        require(set(rows) == set(by_trace), 'R04 incomplete exact trace response coverage')
        report['kata'] = {'status': 'identity_verified', 'timestamp_unit': 'us',
            'slot_order': list(R04_KATA_SLOTS), 'rows': sorted(rows.values(),
                key=lambda row: row['pod_uid']),
            'proof': {'file': inputs.artifacts['trace-proof.json']['path'],
                      'file_sha256': inputs.artifacts['trace-proof.json']['sha256'][7:]}}
        if raw_query:
            report['kata']['jaeger_query'] = 'raw'
    except (ValueError, KeyError, TypeError, OSError, UnicodeError, RecursionError) as error:
        report['errors'].append('KATA: '+str(error)[:512])
    report['kata'].update(incremental_read_cap_bytes=R04_PHASE_READ_CAP,
                         incremental_read_bytes=R04_PHASE_READ_CAP-inputs.remaining)
    return report


def _r04_trace_request(inputs, command, worker):
    """Bind each recorded path to the fixed legacy or raw Jaeger command."""
    # Native command JSON must reject booleans as integer VM identifiers.
    # pylint: disable=unidiomatic-typecheck
    argv = command['argv']
    known = argv and argv[-1] in (TRACES, R04_RAW_TRACES)
    role = command['receipt']+'.stdin'
    if role not in inputs.artifacts:
        require(not known, 'R04 trace request missing')
        return None
    try:
        request = inputs.document(role)
    except ValueError:
        require(not known, 'R04 trace request unreadable')
        return None
    if not isinstance(request, dict) or set(request) != {'paths'}:
        require(not known, 'R04 trace request shape differs')
        return None
    paths = request['paths']
    require(type(paths) is list and 1 <= len(paths) <= 100
            and all(type(path) is str and len(path) <= 2048 for path in paths)
            and len(set(paths)) == len(paths), 'R04 trace request paths differ')
    if not known and not any(path.startswith('/api/traces/') for path in paths):
        return None
    require(argv[:-1] == ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c']
            and known
            and type(command['vm_id']) is int and command['vm_id'] == worker,
            'R04 trace native command differs')
    raw = argv[-1] == R04_RAW_TRACES
    pattern = r'/api/traces/([0-9a-f]{16}|[0-9a-f]{32})' + (r'\?raw=true' if raw else '')
    exact = {}
    for path in paths:
        match = re.fullmatch(pattern, path)
        if match:
            exact[path] = match[1]
        else:
            require(re.fullmatch(r'/api/traces\?[A-Za-z0-9%_.~=&+-]+', path),
                    'R04 trace request path differs from native program')
    return paths, raw, exact


def r04_coverage(directory):
    """Read a moved hundred-Pod bundle: identity joins, no timing/CSV qualification."""
    return _r04_coverage(_R04Inputs(directory))


def _r04_coverage(inputs):
    """Replay using the one authenticated manifest and source reader."""
    # The explicit source/identity operands remain local to this single offline replay.
    # pylint: disable=too-many-locals
    # Import lazily: runtime consumes the live trace helpers defined below.
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata.runtime import cri_identity
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata.timing_inputs import successor_source
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata import resource_replay
    inputs.lock()
    receipt = inputs.receipt
    require(receipt['procedure_id'] == 'empty_kata'
            and receipt['resolved_inputs']['applications_per_worker'] == 100
            and receipt['counts']['applications.requested'] == 100
            and receipt['counts']['applications.completed'] == 100,
            'Not an R04 hundred-Pod result')
    timing = inputs.document('timing-inputs.json')
    successor = successor_source(SimpleNamespace(source=timing['source']))
    require(timing['kind'] == 'KataR04RawTimingInputs' and timing['raw_complete'] is True
            and timing['errors'] == []
            and (timing['source']['patch_sha256'] == raw_trace.PATCH_SHA256 or successor),
            'R04 raw timing/source incomplete')
    completed = inputs.document('measured.completed.json')
    runtime = inputs.document('runtime-proof.json')
    job = completed['job']['metadata']
    require(job['namespace'] == 'default' and completed['applications_completed'] == 100
            and job['name'] == 'kata-'+receipt['run_id'].replace('-', '')+'-measured'
            and len(completed['pods']) == len(runtime['pods']) == 100,
            'R04 completion count/run identity differs')
    proofs = {row['current']['pod_uid']: row for row in runtime['pods']}
    pods = {row['pod']['metadata']['uid']: row for row in completed['pods']}
    require(len(proofs) == len(pods) == 100 and set(proofs) == set(pods),
            'R04 measured Pod identities differ')
    image, = [row for row in receipt['observed_images'] if row['role'] == 'worker']
    worker = image['vm_id']
    node = runtime['nodes'][str(worker)]
    controller, = (int(vm_id) for vm_id in runtime['nodes'] if vm_id != str(worker))
    submission = _r04_submission(inputs, job, controller, receipt['run_id'], successor)
    paths = {uid: '/var/log/pods/default_'+row['pod']['metadata']['name']+'_'+uid+'/empty/0.log'
             for uid, row in pods.items()}
    bindings, logs = _r04_native(inputs, worker, set(paths.values()))
    events = _r04_streams(inputs, timing, runtime['nodes'], worker, successor)
    successor_events = [event for event in events if event['protocol'] == 'r04-correlated-v1']
    events = [event for event in events if event['protocol'] == 'r03-correlated-v1']
    job_events = _r04_successor_selection(successor_events, job) if successor else {}
    output, cids, sids, names, staged = [], set(), set(), set(), {}
    for uid, row in sorted(pods.items()):
        pod, proof = row['pod'], proofs[uid]
        name = pod['metadata']['name']
        owners = [r for r in pod['metadata']['ownerReferences'] if r.get('controller')]
        require(pod['metadata']['namespace'] == 'default' and len(owners) == 1
                and owners[0]['kind'] == 'Job' and owners[0]['uid'] == job['uid']
                and owners[0]['name'] == job['name'] and proof['job_uid'] == job['uid']
                and proof['nodes'] == runtime['nodes'] and row['seen_running'] is True,
                'R04 measured Job/Pod ownership differs')
        container, = pod['status']['containerStatuses']
        require(container['restartCount'] == 0
                and container['state']['terminated']['exitCode'] == 0,
                'R04 measured application did not complete at attempt zero')
        current = row['cri']
        cid, sid = current['container_id'], current['sandbox_id']
        require(current == proof['current'] and cid not in cids and sid not in sids
                and name not in names
                and current['container_attempt'] == current['sandbox_attempt'] == 0
                and container['containerID'] == 'containerd://'+cid,
                'R04 current native identity differs/reused')
        cids.add(cid)
        sids.add(sid)
        names.add(name)
        boot, (record, record_sha), (sandbox, sandbox_sha), binding_source = bindings[cid]
        require(boot == node['boot_id'] == proof['processes']['boot_id']
                and analysis.integer(record['status']['metadata']['attempt']) == 0
                and analysis.integer(sandbox['status']['metadata']['attempt']) == 0
                and cri_identity(record, sandbox, pod, cid, image['staged_ref'],
                                 image['config_digest']) == current,
                'R04 native CRI association differs')
        terminal_identity = {'namespace': 'default', 'job': job['name'], 'job_uid': job['uid'],
            'owner_job_uid': job['uid'], 'pod': name, 'pod_uid': uid,
            'container_id': 'containerd://'+cid}
        creates = [e for e in events if e['event'] == 'pod_create_result'
                   and e['structured'].get('pod_uid') == uid
                   and e['structured'].get('job_uid') == job['uid']
                   and e['structured'].get('success') is True]
        require(len(creates) == 1, 'R04 missing/ambiguous measured create result')
        terminal_identity['attempt_id'] = str(creates[0]['structured']['create_id'])
        cri = {**current, 'container_id': 'containerd://'+cid, 'container_name': 'empty',
               'container_inspect_sha256': record_sha, 'sandbox_inspect_sha256': sandbox_sha}
        selected, results = correlated_selection(events, terminal_identity, cri)
        for event in [*selected.values(), *results.values()]:
            body = event['structured']
            require(body['namespace'] == 'default', 'R04 typed namespace differs')
            if event['component'] == 'controller-manager' and event['event'] in ('0028', '0277'):
                require(body['job_name'] == job['name'] and body.get('pod_uid') is None,
                        'R04 typed Job identity differs')
            else:
                require(body['pod_uid'] == uid and body['pod_name'] == name,
                        'R04 typed Pod identity differs')
            if event['component'] == 'scheduler':
                require(body['owner_job_uid'] == job['uid'], 'R04 scheduler owner differs')
        if successor:
            selected.update(_r04_successor_selection(successor_events, job, uid, name,
                            results['container_result'], cri))
            staged[uid] = selected
        app_role = 'measured-'+uid+'.application.cri'
        require(timing['applications'][app_role] == inputs.artifacts[app_role]['path'],
                'R04 application artifact association differs')
        raw = inputs.read(app_role)
        capture = logs[paths[uid]]['capture']
        require(capture['boot_id'] == node['boot_id'] and capture['path'] == paths[uid]
                and capture['bytes'] == len(raw) and capture['sha256'] == analysis.sha(raw)
                and base64.b64decode(capture['data'], validate=True) == raw,
                'R04 exact application native log differs')
        raw_trace.cri_messages(raw)
        starts = [(number, parse_event(line.decode()), line)
                  for number, line in enumerate(raw.splitlines(), 1)
                  if b'Start the application' in line]
        require(len(starts) == 1 and starts[0][1]['event'] == 'application',
                'R04 missing/ambiguous application start')
        output.append({'pod_uid': uid, 'pod_name': name, 'container_id': cid, 'sandbox_id': sid,
            'native_cri': {**binding_source, 'container_inspect_sha256': record_sha,
                           'sandbox_inspect_sha256': sandbox_sha},
            'events': {code: _r04_ref(event) for code, event in selected.items()},
            'results': {key: _r04_ref(event) for key, event in results.items()},
            'application': {'file': inputs.artifacts[app_role]['path'], 'line': starts[0][0],
                            'file_sha256': analysis.sha(raw),
                            'raw_sha256': analysis.sha(starts[0][2]),
                            'cri_timestamp': starts[0][2].split(b' ', 1)[0].decode(),
                            'native_source': logs[paths[uid]]['source'],
                            'association': 'native-UID-attempt-zero-log-path'}})
    proven = (['0400'] if submission is not None else [])+['0028', '0277', '0124', '0500', '0514']
    if successor:
        proven += ['0401', '0200', '0202', '0204', '0504', '0505', '0517']
    operands = ({'submission': submission, 'job_events': job_events, 'staged': staged}
                if successor else {})
    causal = ({'causal': _r04_causal_report(inputs, output, runtime['nodes'], worker, **operands)}
              if 'causal-inputs.json' in inputs.artifacts else {})
    phases = _r04_phase_export(inputs, output, worker, causal.get('causal', {}))
    resources = {}
    if 'resource-inputs.json' in inputs.artifacts:
        reference = causal.get('causal', {}).get('reference') or {}
        resources['resource_replay'] = resource_replay.replay(
            inputs, runtime['nodes'], controller, worker, submission=submission,
            owner_boot=reference.get('boot_id'), completed_job=completed['job'],
            measured_pods={uid: row['pod']['metadata']['name'] for uid, row in pods.items()})
    return {'phase_export': phases, **causal, **resources,
            **({'events': {code: _r04_ref(event) for code, event in job_events.items()}}
              if successor else {}), 'kind': 'KataR04OfflineIdentityCoverage',
        'run_id': receipt['run_id'],
        'lock_sha256': receipt['lock_sha256'],
        'instrumentation_patch_sha256': timing['source']['patch_sha256'],
        'pods': output, 'applications': len(output), 'submission': submission,
        'proven_codes': proven,
        'unresolved_codes': [code for code in R04_UNRESOLVED if code not in proven],
        'timing_qualified': False,
        'fourteen_stages_qualified': False, 'csv_families_qualified': False,
        'clock_qualified': False, 'selected_read_bytes': R04_READ_CAP-inputs.remaining,
        'scope': 'Offline native identity/coverage only; no new acceptance or calibrated timings'}


def r04_csvs(directory):
    """Export all four tables from a single verified run after teardown."""
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata import resource_replay
    inputs = _R04Inputs(directory)
    receipt = inputs.receipt
    require(receipt['acceptance']['passed']
            and receipt['deployment_teardown']['status'] == 'succeeded',
            'R04 complete export requires acceptance and teardown')
    coverage = _r04_coverage(inputs)
    return {
        'deployment-bounds.csv': _r04_deployment_bounds_csv(coverage),
        'kata-operands.csv': _r04_kata_operands_csv(coverage),
        'kubernetes-resource-operands.csv': resource_replay.metrics_resource_csv(
            coverage, inputs.artifacts),
        'os-resource-operands.csv': resource_replay.os_resource_csv(coverage, inputs.artifacts),
    }


def r04_deployment_bounds_csv(directory):
    """Serialize successor deployment bounds from an authenticated portable result."""
    return _r04_deployment_bounds_csv(r04_coverage(directory))


def r04_os_resource_csv(directory):
    """Serialize boot-bound native OS operands wholly inside the successor window."""
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata import resource_replay
    inputs = _R04Inputs(directory)
    return resource_replay.os_resource_csv(_r04_coverage(inputs), inputs.artifacts)


def r04_metrics_resource_csv(directory):
    """Serialize native Metrics API operands from the authenticated successor window."""
    # pylint: disable-next=import-outside-toplevel
    from modules.benchmarks.empty_kata import resource_replay
    inputs = _R04Inputs(directory)
    return resource_replay.metrics_resource_csv(_r04_coverage(inputs), inputs.artifacts)


def r04_kata_operands_csv(directory):
    """Serialize the exact historical field selection with separate native clock domains."""
    return _r04_kata_operands_csv(r04_coverage(directory))


def _r04_cloud_export_operands(coverage):
    """Resolve the authenticated deployment slots and their common 0400 origin."""
    causal = coverage.get('causal', {})
    cloud = coverage['phase_export']['cloud']
    rows = cloud['rows']
    require(causal.get('status') == 'verified' and cloud['status'] == 'identity_verified'
            and cloud['slot_order'] == list(R04_CLOUD_SLOTS)
            and len(rows) == len({row['pod_uid'] for row in rows}) == 100,
            'R04 deployment bounds require 100 authenticated stage rows')
    reference = causal['reference']
    require(reference['clock'] == 'CLOCK_MONOTONIC_RAW', 'R04 deployment owner clock differs')
    origin = rows[0]['slots']['kubectl_start']
    require(origin['code'] == '0400' and origin['status'] == 'enclosed',
            'R04 deployment origin is unavailable')
    origin_lower = analysis.integer(origin['interval']['lower_ns'])
    origin_upper = analysis.integer(origin['interval']['upper_ns'])
    require(origin_lower <= origin_upper, 'R04 deployment origin bounds differ')
    for row in rows:
        slots = row['slots']
        require(set(slots) == set(R04_CLOUD_SLOTS), 'R04 deployment slot set differs')
        require(slots['kubectl_start'] == origin, 'R04 deployment common 0400 origin differs')
    return rows, reference, origin, (origin_lower, origin_upper)


def _r04_elapsed(point, origin_ns):
    require(point['status'] == 'enclosed', 'R04 deployment marker outside enclosure')
    lower = analysis.integer(point['interval']['lower_ns'])
    upper = analysis.integer(point['interval']['upper_ns'])
    require(lower <= upper, 'R04 deployment marker bounds differ')
    return lower-origin_ns[1], upper-origin_ns[0]


def _r04_deployment_bounds_csv(coverage):
    """Express each marker relative to the same controller create event on owner RAW."""
    rows, reference, _origin, origin_ns = _r04_cloud_export_operands(coverage)
    out = io.StringIO(newline='')
    writer = csv.writer(out, lineterminator='\n')
    writer.writerow(('run_id', 'pod_uid', 'pod_name', 'container_id', 'sandbox_id', 'slot',
        'marker', 'origin_marker', 'owner_clock', 'owner_boot_id', 'event_clock_id',
        'event_node_uid', 'event_boot_id', 'event_file', 'event_file_sha256', 'event_line',
        'event_raw_sha256', 'elapsed_lower_ns', 'elapsed_upper_ns', 'scientific_qualified'))
    for row in rows:
        slots = row['slots']
        for slot in R04_CLOUD_SLOTS:
            point = slots[slot]
            source = point['source']
            elapsed = (0, 0) if slot == 'kubectl_start' else _r04_elapsed(point, origin_ns)
            writer.writerow((coverage['run_id'], row['pod_uid'], row['pod_name'],
                row['container_id'], row['sandbox_id'], slot, point['code'], '0400',
                reference['clock'], reference['boot_id'], point['clock_id'], point['node_uid'],
                point['boot_id'], source['file'], source['file_sha256'], source['line'],
                source['raw_sha256'], *elapsed, 'false'))
    return out.getvalue()


_R04_SPAN_FIELDS = ('span_id', 'operation', 'edge', 'start_time_us', 'duration_us', 'timestamp_us')
_R04_EVENT_SOURCE_FIELDS = ('file', 'file_sha256', 'line', 'raw_sha256')
_R04_TRACE_SOURCE_FIELDS = ('response_index', 'body_sha256', 'trace_sha256', 'request_file',
                            'request_sha256', 'command_line', 'command_raw_sha256',
                            'commands_file', 'commands_sha256')


def _r04_kata_operands_csv(coverage):
    """Join four deployment points and four raw span endpoints by exact runtime identity."""
    # pylint: disable=too-many-locals
    cloud, reference, origin, origin_ns = _r04_cloud_export_operands(coverage)
    kata = coverage['phase_export']['kata']
    require(kata['status'] == 'identity_verified' and kata.get('jaeger_query') == 'raw'
            and kata['slot_order'] == list(R04_KATA_SLOTS), 'R04 export requires raw Jaeger traces')
    by_uid = {row['pod_uid']: row for row in kata['rows']}
    require(len(kata['rows']) == len(by_uid) == len({row['trace_id'] for row in kata['rows']})
            == 100 and set(by_uid) == {row['pod_uid'] for row in cloud},
            'R04 Kata export trace identities differ')
    out = io.StringIO(newline='')
    fields = ('run_id', *R04_EXPORT_IDENTITIES, 'trace_id', 'slot', 'kind', 'marker',
        'native_clock', 'event_node_uid', 'event_boot_id', 'owner_clock', 'owner_boot_id',
        'origin_marker', 'origin_file', 'origin_file_sha256', 'origin_line', 'origin_raw_sha256',
        'elapsed_lower_ns', 'elapsed_upper_ns', 'raw_delta_us',
        *(prefix+'_'+key for prefix in ('before', 'after') for key in _R04_SPAN_FIELDS),
        'source_file', 'source_file_sha256', 'source_line', 'source_raw_sha256',
        *_R04_TRACE_SOURCE_FIELDS, 'scientific_qualified')
    writer = csv.DictWriter(out, fields, lineterminator='\n')
    writer.writeheader()
    slot_order = (*R04_KATA_DEPLOYMENT_SLOTS[:3], *R04_KATA_SLOTS,
                  R04_KATA_DEPLOYMENT_SLOTS[-1])
    origin_source = origin['source']
    for deployment in cloud:
        native = by_uid[deployment['pod_uid']]
        identities = {key: deployment[key] for key in R04_EXPORT_IDENTITIES}
        require(all(native[key] == value for key, value in identities.items()),
                'R04 Kata export Pod identity differs')
        common = {**identities, 'run_id': coverage['run_id'], 'trace_id': native['trace_id'],
                  'scientific_qualified': 'false'}
        for slot in slot_order:
            if slot in R04_KATA_DEPLOYMENT_SLOTS:
                point = deployment['slots'][slot]
                lower, upper = _r04_elapsed(point, origin_ns)
                writer.writerow({**common, 'slot': slot, 'kind': 'deployment',
                    'marker': point['code'], 'native_clock': point['clock_id'],
                    'event_node_uid': point['node_uid'], 'event_boot_id': point['boot_id'],
                    'owner_clock': reference['clock'], 'owner_boot_id': reference['boot_id'],
                    'origin_marker': '0400', 'elapsed_lower_ns': lower, 'elapsed_upper_ns': upper,
                    **{'origin_'+key: origin_source[key] for key in _R04_EVENT_SOURCE_FIELDS},
                    **{'source_'+key: point['source'][key]
                       for key in _R04_EVENT_SOURCE_FIELDS}})
                continue
            point = native['slots'][slot]
            before, after = (native['operands'][point[label]] for label in ('before', 'after'))
            source = native['source']
            writer.writerow({**common, 'slot': slot, 'kind': 'kata',
                'native_clock': 'unaligned_jaeger_us', 'raw_delta_us': point['raw_delta_us'],
                **{prefix+'_'+key: operand[key] for prefix, operand in (
                    ('before', before), ('after', after)) for key in _R04_SPAN_FIELDS},
                'source_file': source['file'], 'source_file_sha256': source['file_sha256'],
                **{key: source[key] for key in _R04_TRACE_SOURCE_FIELDS}})
    return out.getvalue()

# Fixed local collector reads keep a hundred identity queries inside one SSH
# deadline. Every response remains raw evidence for controller-side validation.
TRACES = r'''
import base64,json,re,sys,time,urllib.request
q=json.load(sys.stdin)
assert set(q)=={'paths'} and type(q['paths']) is list and 1<=len(q['paths'])<=100
assert all(type(p)is str and len(p)<=2048 and re.fullmatch(
 '/api/traces(?:/(?:[0-9a-f]{16}|[0-9a-f]{32})|\\?[A-Za-z0-9%_.~=&+-]+)',p) for p in q['paths'])
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
out={'responses':[]};deadline=time.monotonic()+25;remaining=16*1024*1024
try:
 for path in q['paths']:
  budget=deadline-time.monotonic();assert budget>0,'trace read deadline'
  response=None;primary=None;raw=b''
  try:
   response=opener.open('http://127.0.0.1:16686'+path,timeout=min(5,budget))
   assert response.getcode()==200,'collector status differs'
   raw=response.read(min(1024*1024,remaining)+1)
   remaining-=len(raw)
   assert len(raw)<=1024*1024 and remaining>=0,'trace read byte cap'
  except BaseException as error:primary=error
  finally:
   out['responses'].append({'path':path,'body':base64.b64encode(raw).decode()})
   if response is not None:
    try:response.close()
    except BaseException as error:
     if primary is None:primary=error
     else:primary.add_note('collector close: '+type(error).__name__)
  if primary is not None:raise primary
 assert time.monotonic()<deadline,'trace read deadline'
except BaseException as error:out['error_type']=type(error).__name__
print(json.dumps(out))
'''

# Keep the original program bytes for archived native command receipts.
R04_RAW_TRACES = TRACES.replace(
    '[0-9a-f]{32})|', r'[0-9a-f]{32})\\?raw=true|', 1)

# One finite read batch, run as the existing guest root observer. The caller still
# validates every native response and retains this exact complete response.
BINDING_CAPTURE = r'''
import base64,json,os,pathlib,re,selectors,subprocess,sys,time
q=json.load(sys.stdin)
assert set(q)=={'cids'} and type(q['cids']) is list and 1<=len(q['cids'])<=16
assert len(set(q['cids']))==len(q['cids'])
assert all(type(cid)is str and re.fullmatch('[0-9a-f]{64}',cid) for cid in q['cids'])
out={'boot_id':pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
     'containers':[]}
deadline=time.monotonic()+30
remaining=4*1024*1024
def read(args, record):
 global remaining
 record.update(argv=args,returncode=None,stdout='',stderr='')
 buffers={'stdout':bytearray(),'stderr':bytearray()}
 process=None; primary=None; selected=selectors.DefaultSelector()
 try:
  assert deadline>time.monotonic(), 'binding batch deadline'
  process=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
  for name in buffers:
   selected.register(getattr(process,name),selectors.EVENT_READ,name)
  while selected.get_map():
   budget=deadline-time.monotonic()
   assert budget>0, 'binding batch deadline'
   for key,_ in selected.select(min(budget,.2)):
    raw=os.read(key.fileobj.fileno(),min(65536,remaining+1))
    if not raw: selected.unregister(key.fileobj);continue
    remaining-=len(raw)
    assert remaining>=0, 'binding batch byte cap'
    buffers[key.data].extend(raw)
  record['returncode']=process.wait(timeout=max(.001,deadline-time.monotonic()))
 except BaseException as error:
  primary=error
 finally:
  errors=[]
  if process is not None:
   running=True
   try:running=process.poll() is None
   except BaseException as error:errors.append(('poll',error))
   if running:
    try: process.kill()
    except BaseException as error:errors.append(('kill',error))
    try: process.wait(timeout=5)
    except BaseException as error:errors.append(('reap',error))
   for name in buffers:
    try:getattr(process,name).close()
    except BaseException as error:errors.append((name+' close',error))
  try:selected.close()
  except BaseException as error:errors.append(('selector close',error))
  for operation,error in errors:
   record.setdefault('cleanup_errors',[]).append({'operation':operation,'type':type(error).__name__})
   if primary is None:primary=error
   elif error is not primary:primary.add_note(operation+': '+type(error).__name__)
  record.update({name:base64.b64encode(raw).decode() for name,raw in buffers.items()})
 if primary is not None:raise primary
 assert record['returncode']==0, 'native binding command failed'
'''

# Both overlay observers retain the native command streams in the same order.
_OVERLAY_START = BINDING_CAPTURE + r''' return json.loads(buffers['stdout'])
try:
 prefix=['ctr','--address','/run/containerd/containerd.sock','-n','k8s.io']
'''
_QEMU_CONFIG = (
    " with pathlib.Path('/opt/kata/share/defaults/kata-containers/configuration-qemu.toml')"
    ".open('rb') as stream:\n"
    "  config=stream.read(65537)\n"
    " assert len(config)<=65536, 'Kata configuration cap'\n"
    " out['configuration']=base64.b64encode(config).decode()\n"
)
_OVERLAY_CONTAINERS = r''' for cid in q['cids']:
  row={'cid':cid,'commands':[]};out['containers'].append(row)
  def query(args):
   record={};row['commands'].append(record);return read(args,record)
  inspect=query(['crictl','inspect','-o','json',cid])
  sid=inspect['info']['sandboxID'];assert re.fullmatch('[0-9a-f]{64}',sid)
  row['sid']=sid
  query(['crictl','inspectp','-o','json',sid])
  for identifier in (sid,cid):
   container=query(prefix+['containers','info',identifier])
   key=container['SnapshotKey'];assert type(key)is str and 0<len(key)<=4096
'''
_OVERLAY_FINISH = r'''   query(prefix+['snapshots','--snapshotter','overlayfs','info',key])
 assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==out['boot_id']
except BaseException as error:
 out['error_type']=type(error).__name__
 out['error_detail']=str(error)[:256]
json.dump(out,sys.stdout,sort_keys=True)
'''

BINDINGS = _OVERLAY_START + _QEMU_CONFIG + _OVERLAY_CONTAINERS + _OVERLAY_FINISH
RUNC_BINDINGS = (_OVERLAY_START + _OVERLAY_CONTAINERS +
                 "   assert key==identifier\n" + _OVERLAY_FINISH)


def cri_vmm_pid(container, sandbox):
    """Bind the two selected, live Kata CRI records to the same host VMM."""
    pid = container['info'].get('pid')
    sandbox_pid = sandbox['info'].get('pid')
    require(container['status'].get('state') == 'CONTAINER_RUNNING'
            and sandbox['status'].get('state') == 'SANDBOX_READY'
            and type(pid) is int and type(sandbox_pid) is int and pid > 1
            and sandbox_pid == pid, 'Current Kata CRI VMM task differs')
    return pid


def task_pid(raw, cid, sid):
    """Kata State.Pid is the host VMM, including the application task row."""
    rows = raw.decode().splitlines()
    require(rows and rows[0].split() == ['TASK', 'PID', 'STATUS'], 'Unexpected task listing')
    selected = {}
    for line in rows[1:]:
        fields = line.split()
        require(len(fields) == 3, 'Malformed task listing row')
        if fields[0] in (cid, sid):
            require(fields[0] not in selected and fields[1].isdigit()
                    and int(fields[1]) > 1 and fields[2] == 'RUNNING', 'Current task differs')
            selected[fields[0]] = int(fields[1])
    require(set(selected) == {cid, sid} and selected[cid] == selected[sid],
            'Current sandbox/application VMM task binding differs')
    return selected[cid]


def anchor(document, cid, sid):
    """Select exactly by current string tags, then validate typed span references."""
    require(isinstance(document.get('data'), list) and len(document['data']) <= 100,
            'Kata trace response bound exceeded')
    found = []
    for record in document['data']:
        spans = record['spans']
        require(len(spans) <= 10000, 'Kata span bound exceeded')
        identities = {}
        for span in spans:
            key = (span['traceID'], span['spanID'])
            require(re.fullmatch(r'(?:[0-9a-f]{16}|[0-9a-f]{32})', key[0])
                    and re.fullmatch(r'[0-9a-f]{16}', key[1]) and key not in identities,
                    'Invalid/duplicate Kata span identity')
            require(key[0] == record['traceID'], 'Mixed Kata trace IDs')
            identities[key] = span
        for span in spans:
            tags = {}
            for tag in span.get('tags', []):
                if tag['key'] in ('container_id', 'sandbox_id', 'source', 'package', 'subsystem'):
                    require(tag['key'] not in tags and tag['type'] == 'string'
                            and isinstance(tag['value'], str), 'Ambiguous Kata identity tag')
                    tags[tag['key']] = tag['value']
            if span['operationName'] != 'CreateContainer' or tags.get('container_id') != cid:
                continue
            require(tags == {'container_id': cid, 'sandbox_id': sid, 'source': 'runtime',
                             'package': 'katautils', 'subsystem': 'sandbox'},
                    'Current Kata anchor tags differ')
            require(record['processes'][span['processID']]['serviceName'] == 'kata',
                    'Kata anchor service differs')
            for current in spans:
                for ref in current.get('references', []):
                    require(ref['refType'] in ('CHILD_OF', 'FOLLOWS_FROM')
                            and (ref['traceID'], ref['spanID']) in identities,
                            'Missing/foreign Kata span reference')
            # Each traversal is completed synchronously within this exact trace.
            # pylint: disable=cell-var-from-loop
            def ancestors(key, pending):
                require(key not in pending, 'Cyclic Kata span reference')
                for ref in identities[key].get('references', []):
                    ancestors((ref['traceID'], ref['spanID']), pending | {key})
            ancestors((span['traceID'], span['spanID']), set())
            found.append({'trace_id': span['traceID'], 'span_id': span['spanID'],
                          'container_id': cid, 'sandbox_id': sid,
                          'trace_sha256': hashlib.sha256(
                              json.dumps(record, sort_keys=True).encode()).hexdigest()})
    require(len(found) == 1, 'Missing/ambiguous current Kata CreateContainer anchor')
    return found[0]


# Fixed guest observation through the existing bounded SSH capture. No PID scan or pidfile guess.
NATIVE = r'''
import hashlib,json,os,pathlib,sys
q=json.load(sys.stdin)
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
if q.get('action') in ('gone','gone_many'):
 records=q['processes'] if q['action']=='gone_many' else [q['processes']]
 assert type(records)is list and 1<=len(records)<=100
 absent=True
 for record in records:
  assert boot==record['boot_id']
  for role in ('vmm','shim'):
   old=record[role];p=pathlib.Path('/proc')/str(old['pid'])/'stat'
   try: raw=p.read_bytes()
   except FileNotFoundError:continue
   fields=raw[raw.rfind(b')')+2:].split()
   if int(fields[19])==old['start_ticks']:absent=False
 json.dump({'boot_id':boot,'absent':absent},sys.stdout)
 sys.exit(0)
hashes={}
def process(pid):
 assert type(pid) is int and pid>1
 p=pathlib.Path('/proc')/str(pid)
 raw=(p/'stat').read_bytes(); fields=raw[raw.rfind(b')')+2:].split()
 with (p/'exe').open('rb') as f:
  s=os.fstat(f.fileno());assert 0<s.st_size<=256*1024*1024
  key=(s.st_ino,s.st_dev,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
  if key not in hashes:
   h=hashlib.sha256()
   for chunk in iter(lambda:f.read(65536),b''):h.update(chunk)
   hashes[key]=h.hexdigest()
  e=os.fstat(f.fileno());assert key==(e.st_ino,e.st_dev,e.st_size,e.st_mtime_ns,e.st_ctime_ns)
 assert (p/'stat').read_bytes()[raw.rfind(b')')+2:].split()[19]==fields[19]
 args=(p/'cmdline').read_bytes();assert len(args)<=65536
 return {'pid':pid,'ppid':int(fields[1]),'start_ticks':int(fields[19]),
         'executable':os.readlink(p/'exe'),'executable_sha256':hashes[key],
         'argv':[a.decode() for a in args.rstrip(b'\0').split(b'\0')]}
def observe(pid):
 vmm=process(pid);shim=process(vmm['ppid'])
 environment=(pathlib.Path('/proc')/str(shim['pid'])/'environ').read_bytes()
 assert len(environment)<=1024*1024
 configuration=[row.split(b'=',1)[1].decode() for row in environment.split(b'\0')
                if row.startswith(b'KATA_CONF_FILE=')]
 assert len(configuration)==1
 fds=[]
 for f in (pathlib.Path('/proc')/str(vmm['pid'])/'fd').iterdir():
  try: value=os.readlink(f)
  except FileNotFoundError:continue
  if value=='/dev/kvm' or 'kvm-vm' in value or 'kvm-vcpu' in value:fds.append(value)
 assert process(vmm['pid'])==vmm and process(shim['pid'])==shim
 return {'boot_id':boot,'vmm':vmm,'shim':shim,'kvm_fds':fds,
         'shim_configuration':configuration[0]}
if 'pids' in q:
 pids=q['pids'];assert type(pids)is list and 1<=len(pids)<=16 and len(set(pids))==len(pids)
 result=[observe(pid) for pid in pids]
else:result=observe(q['pid'])
assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot
json.dump(result,sys.stdout)
'''
