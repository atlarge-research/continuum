"""Capture the native inputs for a worker-local startup breakdown."""

# Use the same live and replay clocks as the surrounding startup procedure.
# pylint: disable=protected-access
import base64
from contextlib import contextmanager
import re
import time

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.empty import clock, trace
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.empty_kata.timing_inputs import START_LOG_BATCH

PYTHON = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c')
JOURNAL = ('sudo', '-n', 'journalctl', '-u', 'kubelet')
MAIN_PID = ('systemctl', 'show', 'kubelet', '--property=MainPID', '--value')


def raw_time():
    """Use the same reference as the two foreground clock observers."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


@contextmanager
def observe(run):
    """Keep the live clocks through process identification and stop even on partial startup."""
    guests, names = [], {}
    for name, worker in run.workers.items():
        guest = worker.guest
        uid = run.node_identities[guest.vm_id]['uid']
        guests.append((guest, {'metadata': {'uid': uid},
                               'status': {'nodeInfo': {'bootID': worker.boot}}}))
        names[f'clock-node-{guest.vm_id}.json'] = name
    data = {'workers': {}}

    def retain(role, raw):
        run.save(role, raw)
        require(len(raw) <= 2*1024**2, 'Startup clock receipt too large')
        data['workers'][names[role]] = decode(raw)

    window = clock.Window(run.deployment, guests, run.directory.name, retain,
                          resource=True, initial_sampling=(.1, 120), sample_interval=.25)
    try:
        window.start()
        yield data
        data['end_ns'] = raw_time()
    except BaseException as error:
        try:
            window.finish()
        except BaseException as secondary:
            error.add_note('Startup clock cleanup failed: '+type(secondary).__name__)
        raise
    window.finish()


def clocks(run, data, monotonic_ns):
    """Bind the unmodified create stamp and the worker windows to the same owner boot."""
    require(set(data) == {'workers', 'origin', 'end_ns'}, 'Startup clock keys differ')
    origin = data['origin']
    start, stop = integer(origin['before_ns']), integer(origin['after_ns'])
    end = integer(data['end_ns'])
    require(set(origin) == {'before_ns', 'monotonic_ns', 'after_ns'}
            and integer(origin['monotonic_ns']) == monotonic_ns and 0 < start <= stop < end
            and data['workers'].keys() == run.workers.keys(), 'Startup clock origin differs')
    values = {}
    for name, worker in run.workers.items():
        guest = worker.guest
        observer = analysis.validate_causal_clock(data['workers'][name], run.directory.name,
                                                   f'node-{guest.vm_id}', resource=True)
        require(observer['node_uid'] == run.node_identities[guest.vm_id]['uid']
                and observer['boot_id'] == worker.boot and observer['stderr_encoding'] == 'base64'
                and observer['argv'] == clock.observer_argv(run.deployment, guest, resource=True)
                and observer['samples'][0]['after_ns'] <= start
                and observer['samples'][-1]['before_ns'] >= end, 'Startup worker clock differs')
        values[name] = observer
    require(len({obs['reference']['boot_id'] for obs in values.values()}) == 1,
            'Startup clocks used different owners')
    return values


def _kubelet(run, worker):
    pid = int(run.command(worker.guest, MAIN_PID))
    require(pid > 1, 'Expected a running kubelet')
    raw = run.command(worker.guest, (*PYTHON, trace.NATIVE),
                      payload=canonical_json({'action': 'process', 'pid': pid}))
    process = trace.process_identity(decode(raw), boot=worker.boot)
    require(pid == process['host_pid'] == process['pid'], 'Kubelet PID differs')
    return process


def begin(run):
    """Retain the kubelet process and starting journal cursor before submission."""
    starts = {}
    for name, worker in run.workers.items():
        process = _kubelet(run, worker)
        raw = run.command(worker.guest, (*JOURNAL, '-n', '1', '--show-cursor',
                                         '--no-pager', '-o', 'json'))
        first, marker = raw.splitlines()
        cursor = decode(first)['__CURSOR']
        require(re.fullmatch(r'\S{1,1024}', cursor) and marker == b'-- cursor: '+cursor.encode(),
                'Kubelet cursor differs')
        starts[name] = process, cursor
    return starts


def _logs(run, worker, paths):
    for index in range(0, len(paths), 16):
        batch = paths[index:index+16]
        result = decode(run.command(worker.guest, (*PYTHON, START_LOG_BATCH),
                                    payload=canonical_json({'paths': batch})))
        require(result['boot_id'] == worker.boot and [r['path'] for r in result['logs']] == batch,
                'Startup log paths or boot changed')
        for row in result['logs']:
            require('missing' not in row and 'error_type' not in row, 'Startup log unavailable')
            raw = base64.b64decode(row['data'], validate=True)
            require(integer(row['bytes']) == len(raw) <= 65536
                    and analysis.sha(raw) == row['sha256']
                    and raw.endswith(b' stdout F Start the application\n')
                    and trace.cri_messages(raw) == b'Start the application\n',
                    'Startup application log differs')


def collect(run, starts, pods):
    """Read the initial attempt logs while the verified tasks are still running."""
    for name, worker in run.workers.items():
        process, cursor = starts[name]
        paths = [f'/var/log/pods/default_{run.pod_names[uid]}_{uid}/empty/0.log'
                 for uid in sorted(pods) if pods[uid]['worker'] == name]
        _logs(run, worker, paths)
        raw = run.command(worker.guest, (*JOURNAL, '--cursor='+cursor, '--no-pager', '-o', 'json'),
                          stream_limit=analysis.TOTAL_CAP)
        first, _, entries = raw.partition(b'\n')
        require(decode(first)['__CURSOR'] == cursor and entries, 'Kubelet journal boundary differs')
        trace.journal_messages(entries, worker.boot, process['pid'], native_cap=analysis.TOTAL_CAP)
        require(_kubelet(run, worker) == process, 'Kubelet process changed')


def _worker_traces(run, worker, pending, accepted):
    def read(paths):
        documents = run.trace_documents(paths, guest=worker.guest, stream_limit=analysis.TOTAL_CAP)
        for document in documents:
            rows = document['data']
            require(isinstance(rows, list) and len(rows) <= 1,
                    'Unexpected traces beside current anchor')
            if rows:
                creates = sum(span['operationName'] == 'CreateContainer'
                              for span in rows[0]['spans'])
                require(creates == 1, 'Expected one CreateContainer per startup trace')
        return documents

    for attempt in range(4):
        if attempt:
            run._pause(.5)
        kata.trace_anchors(read, pending, accepted)
        if not pending:
            break
    require(not pending, 'Missing startup trace anchors')
    kata.read_collector(run, worker.guest, worker.collector_id)


def traces(run, result):
    """Read the final raw Kata spans after teardown of the measured sandboxes."""
    if run.runtime == 'runc' or not run.options.get('phase_capture'):
        return
    accepted = {}
    run.phase_deadline = run._now()+120
    try:
        for name, worker in run.workers.items():
            pending = {uid: {'container_id': cid, 'sandbox_id': sid}
                       for uid, (cid, sid) in sorted(result['pairs'].items())
                       if result['pods'][uid]['worker'] == name}
            _worker_traces(run, worker, pending, accepted)
        require(run._now() < run.phase_deadline and accepted.keys() == result['pods'].keys()
                and len({row['trace_id'] for row in accepted.values()}) == len(accepted),
                'Late, missing or reused startup trace')
    finally:
        run.phase_deadline = None
