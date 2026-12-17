"""Replay private R04 shim clocks against two finite, boot-bound observations."""

# Share the existing bounded R04 readers without changing the execution path.
# pylint: disable=protected-access
import base64

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.empty_kata import clock_witness, runtime, timing_inputs, trace
from modules.benchmarks.empty_kata import resource_producer_replay as producer
from modules.benchmarks.empty_kata.descriptor import IMAGE_PIN
from modules.benchmarks.empty_kata.trace import require
from modules.software.kube_kata import artifact
from modules.benchmarks import analysis

# runtime.archive_hashes on the release pinned by artifact.RELEASE_SHA256.
HASHES = {
    runtime.QEMU: '73cf9c4aa2dfa23be14ce4e1c3eaa01b31fe1db719e2e8ce67736450dfc3fc92',
    artifact.WITNESS_EXECUTABLE: artifact.WITNESS_SHA256,
}


def _endpoint(stamp, observers):
    """Both handshakes must enclose the same instant, even at a sampled boundary."""
    windows = {key: analysis.causal_event(stamp, clock) for key, clock in observers.items()}
    lower = max(row['lower_ns'] for row in windows.values())
    upper = min(row['upper_ns'] for row in windows.values())
    require(lower <= upper, 'R04 owner endpoint enclosures are disjoint')
    return windows, lower, upper


def project(witness, observers):
    """Enclose actual realtime reads, keeping the SDK's synthesized ends separate."""
    require(set(observers) == {'causal', 'resource'}, 'Both R04 observers are required')
    clock = observers['causal']
    require(clock['boot_id'] == witness['boot_id']
            and clock['reference']['clock'] == 'CLOCK_MONOTONIC_RAW'
            and all(clock[key] == observers['resource'][key]
                    for key in ('boot_id', 'node_uid', 'clock_id', 'reference')),
            'R04 witness and observer identities differ')
    projection, edges = {}, {}
    previous = None
    for name in clock_witness.SELECTED:
        operand = witness['operands'][name]
        left, right = operand['witness_realtime_ns']
        starts, low, _ = _endpoint(left, observers)
        ends, _, high = _endpoint(right, observers)
        windows = {key: {'lower_ns': starts[key]['lower_ns'], 'upper_ns': ends[key]['upper_ns']}
                   for key in observers}
        projection[name] = {
            'sdk_in_observed_realtime_bracket': left <= operand['sdk_timestamp_ns'] <= right,
            'owner_enclosures': windows, 'owner_bounds_ns': [low, high]}
        if previous:
            before = witness['operands'][previous]['witness_monotonic_raw_ns']
            after = operand['witness_monotonic_raw_ns']
            edges[previous+'→'+name] = {
                'lower_ns': after[0]-before[1], 'upper_ns': after[1]-before[0],
                'strictly_ordered': after[0] > before[1]}
        previous = name
    return {'projection': projection, 'worker_monotonic_raw_edges': edges}


def check_record(witness, recorded, seen):
    """Each recorded observation must match one unique measured process generation."""
    require(canonical_json(witness) == canonical_json(recorded), 'R04 recorded witness differs')
    shim = witness['shim']
    generation = (witness['boot_id'], shim['pid'], shim['start_ticks'])
    require(generation not in seen, 'R04 shim generation reused')
    seen.add(generation)


def _clocks(inputs, causal, worker, node):
    name = 'node-'+str(worker)
    resource = inputs.document('resource-clock-window.json')
    require(causal['status'] == 'verified' and not causal['errors']
            and resource['kind'] == timing_inputs.RESOURCE_CLOCK_CUTOFF_KIND
            and resource['errors'] == [], 'R04 clock acquisition incomplete')
    observers, sources = {}, {}
    for label, record, role in (
            ('causal', causal, 'timing.clock-'+name+'.json'),
            ('resource', resource, 'resource-clock-'+name+'.json')):
        pin = record['clock_files'][name]
        raw = inputs.read(role, 4*1024*1024)
        require(pin == {'path': inputs.artifacts[role]['path'], 'bytes': len(raw),
                        'sha256': analysis.sha(raw)}, 'R04 worker clock source differs')
        observer = analysis.validate_causal_clock(
            analysis.decode(raw), inputs.receipt['run_id'].replace('-', ''), name,
            resource=label == 'resource')
        require(observer['reference'] == causal['reference']
                and all(observer[key] == node[key] for key in ('node_uid', 'boot_id')),
                'R04 clock reference or worker differs')
        observers[label], sources[label] = observer, pin
    return observers, sources


def _processes(inputs, ledger, worker):
    """Bind the live VMM batches to their exact native worker queries."""
    processes = {}
    for prefix, command in ledger.items():
        if command['argv'] != ['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE]:
            continue
        request = inputs.document(prefix+'.stdin')
        if 'pids' not in request:
            continue
        pids = request['pids']
        require(analysis.integer(command['vm_id']) == worker
                and analysis.integer(command['returncode']) == 0
                and not inputs.read(prefix+'.stderr') and set(request) == {'pids'}
                and isinstance(pids, list) and 1 <= len(pids) <= 16,
                'R04 native VMM query differs')
        rows = inputs.document(prefix+'.stdout')
        require([analysis.integer(row['vmm']['pid']) for row in rows] == pids,
                'R04 native VMM response differs')
        for pid, row in zip(pids, rows):
            require(analysis.integer(pid) > 1 and pid not in processes, 'R04 VMM PID reused')
            processes[pid] = (row, prefix)
    require(len(processes) == 100, 'R04 VMM coverage incomplete')
    return processes


def _documents(inputs, ledger, rows):
    """Read each already authenticated raw Jaeger response batch once."""
    commands = list(ledger)
    responses = {}
    for row in rows:
        source = row['source']
        prefix = commands[source['command_line']-1]
        if prefix not in responses:
            raw = inputs.read(prefix+'.stdout', trace.R04_NATIVE_CAP)
            require(analysis.sha(raw) == source['file_sha256'], 'R04 trace batch differs')
            responses[prefix] = analysis.decode(raw)['responses']
        response = responses[prefix][source['response_index']]
        body = base64.b64decode(response['body'], validate=True)
        require(analysis.sha(body) == source['body_sha256'], 'R04 trace response differs')
        yield row, analysis.decode(body)


def _worker_proofs(inputs, worker, placement):
    """Recheck the release pin and worker assignment before matching VMM observations."""
    settings = analysis.decode(inputs.lock())['payload']['settings']
    software, = settings['software']['modules']
    artifact.resolve_option(software['config']['kata_artifact'])
    image, = inputs.receipt['observed_images']
    require(all(image[key] == expected for key, expected in IMAGE_PIN.items())
            and image['observed_image_id'] == IMAGE_PIN['config_digest'],
            'R04 observed workload image differs from the locked pin')
    measured = inputs.document('measured.completed.json')['pods']
    require(analysis.integer(image['vm_id']) == worker and image['role'] == 'worker'
            and all(row['pod']['spec']['nodeName'] == placement for row in measured),
            'R04 measured worker placement differs')
    rows = inputs.document('runtime-proof.json')['pods']
    return {row['current']['pod_uid']: row for row in rows}


def _replay(inputs, coverage):
    roles, nodes, placement, *_ = producer._scope(inputs)
    worker = roles['worker']
    nonce = inputs.receipt['run_id'].replace('-', '')
    recorded = inputs.document(runtime.WITNESS_ROLE)
    phase = coverage['phase_export']['kata']
    require(inputs.receipt['resolved_inputs'].get('clock_witness_sha256') == artifact.WITNESS_SHA256
            and recorded['kind'] == 'R04KataHundredLocalShimClockWitness'
            and recorded['invocation_nonce'] == nonce and recorded['failures'] == {}
            and recorded['owner_clock_aligned'] is False
            and phase['status'] == 'identity_verified' and phase.get('jaeger_query') == 'raw',
            'R04 private witness or raw trace coverage incomplete')
    clocks, sources = _clocks(inputs, coverage['causal'], worker, nodes[str(worker)])
    ledger = producer._ledger(inputs)
    processes = _processes(inputs, ledger, worker)
    bindings, _ = trace._r04_native(inputs, worker, set())
    proofs = _worker_proofs(inputs, worker, placement)
    require(set(proofs) == set(recorded['pods']), 'R04 recorded Pod set differs')
    pods, seen, used = {}, set(), set()
    for row, document in _documents(inputs, ledger, phase['rows']):
        uid = row['pod_uid']
        proof = proofs[uid]
        boot, (container, _), (sandbox, _), source = bindings[row['container_id']]
        pid = trace.cri_vmm_pid(container, sandbox)
        native, prefix = processes[pid]
        runtime.process_identity(native, pid, row['sandbox_id'], boot, HASHES,
                                 shim_path=artifact.WITNESS_EXECUTABLE)
        require(pid not in used and canonical_json(native) == canonical_json(proof['processes']),
                'R04 native generation differs or is reused')
        used.add(pid)
        witness = clock_witness.verify(document, row['operands'], proof, nonce)
        check_record(witness, recorded['pods'][uid], seen)
        pods[uid] = {'witness': witness, 'process_command': prefix, 'cri_source': source,
                     'trace_source': row['source'], **project(witness, clocks)}
    require(len(pods) == 100, 'R04 incomplete witness coverage')
    return {'status': 'enclosed', 'pods': pods, 'clock_sources': sources,
            'reference': coverage['causal']['reference'], 'lock_sha256': coverage['lock_sha256'],
            'ordered_edges': sum(edge['strictly_ordered'] for pod in pods.values()
                                 for edge in pod['worker_monotonic_raw_edges'].values())}


def replay(directory):
    """Read a portable hundred-Pod invocation without changing its acceptance status."""
    result = {'kind': 'R04ShimClockReplayV1', 'status': 'held', 'holds': [],
              'scientific_qualified': False, 'clock_qualified': False}
    try:
        inputs = trace._R04Inputs(directory)
        result['run_id'] = inputs.receipt['run_id']
        coverage = trace._r04_coverage(inputs)
        result.update(_replay(inputs.projection(trace.R04_READ_CAP), coverage))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError,
            RecursionError, OverflowError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
