"""Bounded R03 native receipts and adapter to the existing Columbo analyzer.

Raw functional correlation and timing qualification remain separate. Versioned
causal clock files are explicit pinned inputs. Absent clock evidence keeps timing held.
"""

import csv
import io
import re

from modules.benchmarks.empty import analysis

PROTOCOL = 'r03-correlated-v1'
PATCH_SHA256 = '142f104fbc21710a7cab6be3411fb66113e52fa730fbb4db112b9558bceeca1c'
COMPONENTS = ('controller-manager', 'scheduler', 'kubelet', 'application')
RAW_CAP = 4 * 1024 * 1024

# Fixed stdlib-only observation, executed through the admitted SSH transport.
# /proc/<pid>/exe is intentionally followed to hash the actual running executable.
_HEADER = r'''
import base64, hashlib, json, os, pathlib, stat, sys, time
q = json.load(sys.stdin)
boot = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()'''

_PROCESS = r'''
    assert type(pid) is int and pid > 0
    base = pathlib.Path('/proc') / str(pid)
    before = (base/'stat').read_bytes()
    fields = before[before.rfind(b')')+2:].split()
    ns = next(x.split()[1:] for x in (base/'status').read_text().splitlines()
              if x.startswith('NSpid:'))
    with (base/'exe').open('rb') as f:
        info = os.fstat(f.fileno())
        assert stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 256*1024*1024
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
        after = os.fstat(f.fileno())
        assert (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns) == (
            after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns)
    assert (base/'stat').read_bytes().split(b')')[-1].split()[19] == fields[19]
    out.update(host_pid=pid, namespace_pid=int(ns[-1]), start_ticks=int(fields[19]),
               executable=os.readlink(base/'exe'), executable_sha256=h.hexdigest(),
               cmdline_sha256=hashlib.sha256((base/'cmdline').read_bytes()).hexdigest(),
               cgroup=(base/'cgroup').read_text())
    assert len(out['cgroup']) <= 8192'''

NATIVE = _HEADER + r'''
out = {'boot_id': boot, 'wall_ns': time.time_ns()}
if q['action'] == 'process':
    pid = q['pid']''' + _PROCESS + r'''
elif q['action'] == 'log':
    path = q['path']
    assert path.startswith('/var/log/pods/') and path.endswith('/0.log')
    assert str(pathlib.PurePosixPath(path)) == path and '..' not in path.split('/')
    assert os.path.realpath(path) == path
    assert sorted(os.listdir(os.path.dirname(path))) == ['0.log'], 'rotated log window'
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as f:
        s = os.fstat(f.fileno())
        assert stat.S_ISREG(s.st_mode) and 0 <= s.st_size <= 4*1024*1024
        raw = f.read(s.st_size)
        end = os.fstat(f.fileno())
        assert len(raw) == s.st_size and (s.st_dev,s.st_ino) == (end.st_dev,end.st_ino)
    assert not raw or raw.endswith(b'\n'), 'incomplete CRI line'
    out.update(path=path, device=s.st_dev, inode=s.st_ino,
               bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
               data=base64.b64encode(raw).decode())
else:
    assert q['action'] == 'clock'
json.dump(out, sys.stdout, sort_keys=True)
'''

# One SSH round trip per group of application and sandbox pairs. A disappearing task
# must not erase the other observations or permit a successful partial proof.
PROCESS_LIMIT = 20
PROCESSES = _HEADER + f'''
pids = q['pids']
assert set(q) == {{'pids'}} and type(pids) is list and 1 <= len(pids) <= {PROCESS_LIMIT}
assert all(type(pid) is int and 1 < pid < 2**31 for pid in pids) and len(set(pids)) == len(pids)
def observe(pid, out):
''' + _PROCESS + r'''
rows = []
for pid in pids:
    out = {'boot_id': boot, 'wall_ns': time.time_ns(), 'host_pid': pid}
    try:
        observe(pid, out)
    except (OSError, ValueError, AssertionError, StopIteration, IndexError) as error:
        out['error'] = type(error).__name__
    rows.append(out)
for out in rows:
    if 'error' not in out:
        try:
            path = pathlib.Path('/proc') / str(out['host_pid']) / 'stat'
            assert int(path.read_bytes().rsplit(b')', 1)[1].split()[19]) == out['start_ticks']
        except (OSError, ValueError, AssertionError, IndexError) as error:
            out['error'] = type(error).__name__
assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip() == boot
json.dump(rows, sys.stdout, sort_keys=True)
'''



def require(condition, message):
    """Reject incomplete native identity instead of inferring it."""
    if not condition:
        raise ValueError(message)


def process_identity(record, *, boot, executable_sha256=None, container_id=None):
    """Bind a native host process and its namespace PID to source and boot."""
    require(record['boot_id'] == boot, 'process boot changed')
    for key in ('host_pid', 'namespace_pid', 'start_ticks'):
        require(isinstance(record[key], int) and not isinstance(record[key], bool)
                and record[key] > 0, 'invalid process '+key)
    analysis.digest(record['executable_sha256'])
    analysis.digest(record['cmdline_sha256'])
    if executable_sha256 is not None:
        require(record['executable_sha256'] == executable_sha256, 'running executable differs')
    identity = {key: value for key, value in record.items() if key != 'wall_ns'}
    if container_id is not None:
        cid = container_id.removeprefix('containerd://')
        analysis.digest(cid)
        require(cid in record['cgroup'], 'native process cgroup does not bind current container')
        identity['container_id'] = container_id
    return {'pid': record['namespace_pid'],
            'identity_sha256': analysis.sha(analysis.encode(identity)), **identity}


def journal_messages(raw, boot, pid, *, native_cap=RAW_CAP):
    """Keep the original JSON receipt separately; derive only exact MESSAGE strings."""
    require(len(raw) <= native_cap and (not raw or raw.endswith(b'\n')), 'journal byte/line cap')
    lines = []
    for item in raw.splitlines():
        row = analysis.decode(item)
        require(row['_BOOT_ID'].replace('-', '') == boot.replace('-', ''), 'journal boot changed')
        require(row['_PID'] == str(pid), 'journal contains another kubelet process')
        require(isinstance(row['MESSAGE'], str) and '\n' not in row['MESSAGE'],
                'unsupported journal MESSAGE')
        lines.append(row['MESSAGE'])
    return ('\n'.join(lines)+'\n').encode() if lines else b''


def cri_messages(raw):
    """Project complete native CRI records one-to-one; never guess partial reassembly."""
    require(len(raw) <= RAW_CAP and (not raw or raw.endswith(b'\n')), 'CRI byte/line cap')
    messages = []
    for line in raw.splitlines(keepends=True):
        require(line.endswith(b'\n') and len(line) <= analysis.LINE_CAP, 'CRI line framing/cap')
        text = line[:-1].decode('utf-8')
        match = re.fullmatch(r'(\S+) (stdout|stderr) F ([^\r\n]*)', text)
        require(match is not None, 'incomplete/unsupported CRI record (partial P is held)')
        analysis.timestamp(match[1])
        if '[CONTINUUM' in match[3]:
            require(match[2] == 'stderr', 'instrumented klog is not native stderr')
        messages.append(match[3])
    return ('\n'.join(messages)+'\n').encode() if messages else b''


def pin(path, raw):
    """Use the analyzer's existing explicit byte/hash input shape."""
    return {'path': path, 'bytes': len(raw), 'sha256': analysis.sha(raw)}


def annotate(directory, manifest, proof):
    """Persist raw proof operands and standard annotated/CSV output without clock repair."""
    raw = analysis.encode(proof)
    (directory/'proof.json').write_bytes(raw)
    manifest['proof'] = pin('proof.json', raw)
    (directory/'manifest.json').write_bytes(analysis.encode(manifest))
    result = analysis.analyze(manifest, directory.resolve())
    (directory/'annotated.json').write_bytes(analysis.encode(result))
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow([column for _code, column, _component in analysis.FIELDS])
    timings = {row['event']: row['offset_seconds'] for row in result['timings']}
    writer.writerow([timings.get(code) for code, _column, _component in analysis.FIELDS])
    (directory/'timings.csv').write_text(output.getvalue(), encoding='utf-8')
    return result


def assemble(directory, *, run_id, source, current, current_cri, origin, streams, processes,
             clock_files=None, clock_start=None):
    """Select through actual parser result IDs, never a chronological/name-only join.

    `streams` identify already persisted native or exactly derived raw files. The
    Historical callers retain their explicit offset proof path. Native callers
    provide separately pinned causal observations without a guessed calibration.
    """
    require(source['patch_sha256'] == PATCH_SHA256, 'unrecognized instrumentation source')
    require(set(streams) <= set(COMPONENTS), 'unknown component stream')
    manifest = {'schema_version': 1, 'case': 'r03-call-1', 'run_id': run_id,
                'source_commit': source['commit'], 'instrumentation_protocol': PROTOCOL,
                'instrumentation_patch_sha256': PATCH_SHA256, 'files': []}
    proof = {'schema_version': 1, 'source_commit': source['commit'],
             'instrumentation_patch_sha256': PATCH_SHA256, 'current': dict(current),
             'current_cri': current_cri, 'origin': origin, 'clocks': {},
             'processes': {}, 'source_artifacts': {}, 'associations': []}
    if clock_files is not None:
        proof.update(clock_protocol='r03-causal-envelope-v1', clock_files=clock_files,
                     clock_start=clock_start)
    for component, row in streams.items():
        name = row['path']
        raw = (directory/name).read_bytes()
        require(len(raw) <= RAW_CAP, 'component stream cap')
        process = processes.get(component, {})
        manifest['files'].append({**pin(name, raw), **row, 'component': component,
                                  'process_pid': process.get('pid'),
                                  'process_identity_sha256': process.get('identity_sha256')})
        proof['processes'][name] = process
        proof['source_artifacts'][component] = row['source_sha256']
    # First analysis retains all parsed operands even before a current chain exists.
    observed = annotate(directory, manifest, proof)
    try:
        events = observed['events']
        creates = [event for event in events if event.get('event') == 'pod_create_result'
                   and event['structured'].get('success') is True
                   and event['structured'].get('job_uid') == current['job_uid']
                   and event['structured'].get('pod_uid') == current['pod_uid']]
        require(len(creates) == 1, 'missing/ambiguous current creation')
        created, = creates
        attempt = str(created['structured']['create_id'])
        proof['current']['attempt_id'] = attempt
        proof['creation'] = {'successful': True, 'job_uid': current['job_uid'],
                             'pod_uid': current['pod_uid'], 'attempt_id': attempt,
                             'proof_sha256': analysis.sha(created['raw'].encode())}
        for event in events:
            if 'parse_error' in event:
                continue
            body = event.get('structured')
            if (body is None and event.get('event') == 'application'
                or body is not None and (body.get('job_uid') == current['job_uid']
                                          or body.get('pod_uid') == current['pod_uid'])):
                proof['associations'].append({
                    'file': event['file'], 'line': event['line'], 'event': event['event'],
                    'raw_sha256': analysis.sha(event['raw'].encode()), **proof['current'],
                    **{key: event[key] for key in ('node_uid', 'boot_id', 'source_sha256')}})
        selected, chain = analysis.correlated_chain(events, proof, manifest)
        refs = {(event['file'], event['line']) for event in selected.values()}
        refs.update((chain[key]['file'], chain[key]['line'])
                    for key in ('create_result', 'container_result', 'queue_result'))
        proof['associations'] = [row for row in proof['associations']
                                 if (row['file'], row['line']) in refs]
    except (ValueError, KeyError, TypeError) as error:
        proof['associations'] = []
        proof['collection_hold'] = str(error)
    return annotate(directory, manifest, proof)
