"""Verify the paired dense memory captures and their original sampling windows."""

# Reuse the same inert command reader as the stock and startup paths.
# pylint: disable=protected-access
import base64
from ipaddress import IPv4Network
from pathlib import Path

from modules.benchmarks import analysis
from modules.benchmarks.wasm_memory import memory_clock, runtime
from modules.benchmarks.wasm_memory.replay import Inputs, _StoredRun

_FAILURES = (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
             OverflowError)


def _created(inputs, run):
    """Read the exact CRI creation times from both verified command sequences."""
    index = inputs.document('dense-proofs.json')
    result = {}
    for before, after in zip(index['batches'], index['repeated'], strict=True):
        labels = [Path(row['native']['file']).stem for row in (before, after)]
        batches = [inputs.document(label+'.stdout')['records'] for label in labels]
        for uid in before['pod_uids']:
            container = run.cri[uid]['container_id']
            path = ['sudo', '-n', 'crictl', 'inspect', '-o', 'json', container]
            observed = set()
            for records in batches:
                inspection, = (row for row in records if row['argv'] == path)
                raw = base64.b64decode(inspection['stdout'], validate=True)
                status = analysis.decode(raw)['status']
                created = analysis.timestamp(status['createdAt'])
                analysis.require(status['id'] == container and created > 0,
                                 'R12 dense CRI creation identity differs')
                observed.add(created)
            analysis.require(len(observed) == 1, 'R12 dense CRI creation changed')
            result[uid] = {'container_id': container, 'created_ns': observed.pop(),
                           'before_batch': labels[0], 'after_batch': labels[1]}
    return result


def _pod_args(run):
    selector = ','.join(key+'='+value for key, value in sorted(run.labels.items()))
    return [*memory_clock.KUBE, 'get', 'pods', '-l', selector, '-o', 'json']


def _400_wide_roles(inputs, ledger, run):
    """Admit larger portable artifacts only for explicitly selected report and list roles."""
    for role, pin in inputs.result['artifacts'].items():
        label, _, extension = role.rpartition('.')
        row = ledger.get(label, {})
        if (extension == 'stdout' and row.get('argv') ==
                [*memory_clock.KUBE, 'get', '--raw', memory_clock.METRICS_PODS]):
            analysis.require(pin['size'] <= runtime.DENSE_400_METRICS_LIMIT,
                             '400-Pod Metrics collection is oversized')
        if pin['size'] <= runtime.NATIVE_STREAM_LIMIT or role in ('running.json', 'loaded.json'):
            continue
        if role in inputs.wide_producer_roles:
            continue
        if role == 'commands.jsonl':
            analysis.require(pin['size'] <= runtime.DENSE_400_LEDGER_LIMIT,
                             '400-Pod command ledger is oversized')
            continue
        analysis.require(extension == 'stdout' and row.get('argv') == _pod_args(run)
                         and row.get('vm_id') == run.controller.vm_id,
                         '400-Pod large native artifact is outside the scoped PodList roles')


def _nodes(inputs, ledger, run, *, checks, phases, first_rebind, deletion):
    """Bind every native Node list at its exact position around the two sample phases."""
    args = [*memory_clock.KUBE, 'get', 'nodes', '-o', 'json']
    labels = [label for label, row in ledger.items() if row['argv'] == args]
    start, idle_before, idle_after, capacity, loaded_before, loaded_after, rebind, finish = labels
    idle, loaded = (phases[phase]['data']['observations'] for phase in ('baseline', 'loaded'))
    require = analysis.require
    require(start < checks['idle_absent_pods_receipt'] < idle_before
            < idle[0]['raw_commands']['node']['receipt']
            <= idle[-1]['raw_commands']['meminfo']['receipt'] < idle_after < capacity
            < checks['precreate_absent_pods_receipt'] < checks['before_loaded']['pods_receipt']
            < loaded_before < loaded[0]['raw_commands']['node']['receipt']
            <= loaded[-1]['raw_commands']['meminfo']['receipt'] < loaded_after
            < checks['after_loaded']['pods_receipt'] < rebind < first_rebind
            < checks['final']['job_receipt']
            < finish < deletion, 'R12 dense native Node list order differs')
    name = run.worker.name.replace('_', '')
    for label in labels:
        raw = inputs.native(ledger, label, run.controller, args)

        def kube(*suffix, body=raw):
            require([*memory_clock.KUBE, *suffix] == args, 'R12 dense Node read route differs')
            return body

        run.kube = kube
        worker, = (node for node in run.node_identities() if node['metadata']['name'] == name)
        spec = worker['spec']
        require(worker['status']['allocatable']['pods'] == '500'
                and IPv4Network(spec['podCIDR']).prefixlen == 22
                and spec['podCIDRs'] == [spec['podCIDR']],
                'R12 dense native worker advertised capacity differs')


def _phase(inputs, ledger, run, phase, *, submission):
    """Replay the same raw Linux and Metric pairs under their actual worker clock."""
    data = run.memory_phase(phase)
    worker = run.worker.name.replace('_', '')
    identity = run.nodes[run.worker.vm_id]
    loaded = phase == 'loaded'
    # Preserve the canonical name order used by the recorded phase and its reports.
    pods = dict(sorted(run.pod_uids.items())) if loaded else {}
    capture = data['clock_capture']
    require = analysis.require
    contract = tuple(analysis.integer(data[key]) for key in ('requested_duration_seconds',
                                                            'max_attempts'))
    require(data['phase'] == phase and data['node'] == identity and data['pod_uids'] == pods
            and contract == run.memory_sample_contract(phase)
            and data['continuous_coverage'] is False
            and capture['reference'] == memory_clock.RAW_CLOCK
            and capture['errors'] == [], 'R12 dense phase scope or clock differs')
    stop = data.get('sample_stop_reason')
    require(stop is None or (loaded and stop in (memory_clock.LOADED_RESERVE_STOP,
            'dense_memory_sample_byte_reserve')), 'R12 dense sample stop reason differs')
    observer, start, end = memory_clock._phase_observer(
        inputs.read, data, run.directory.name, run.worker.vm_id, identity)
    owner = data['capture_bounds']['owner_boot_id']
    require(end-start >= (contract[0]-1)*10**9, 'R12 dense owner phase fences differ')
    routes = {'node': (run.controller.vm_id, memory_clock.KUBE+['get', '--raw',
                                                               memory_clock.METRICS_NODE]),
              'pods': (run.controller.vm_id, memory_clock.KUBE+['get', '--raw',
                                                               memory_clock.METRICS_PODS]),
              'free': (run.worker.vm_id, list(memory_clock.FREE)),
              'meminfo': (run.worker.vm_id, list(memory_clock.MEMINFO))}
    observations = data['observations']
    report = {'samples': [], 'holds': [], 'joint_attempts': []}
    memory_clock._replay_observations(inputs.read, ledger, observations, routes,
        (start, end, worker, identity['node_uid'], pods, observer),
        report=report, submission=submission, max_attempts=contract[1])
    # The provisional wire-second test is distinct from exact future producer operands.
    return {'data': data, 'observer': observer, 'owner': owner, 'bounds': [start, end],
            'provisional': report, 'sample_stop_reason': stop}


def _authenticate(directory, *, allow_private_400=False):
    inputs = Inputs(directory, allow_private_400=allow_private_400)
    analysis.require(inputs.count in (100, 400)
                     and inputs.result['resolved_inputs']['arm'] in runtime.DENSE_ARMS,
                     'R12 dense memory scope differs')
    run = _StoredRun(inputs, memory_pass=True)
    run.verify()
    rows = (analysis.decode(line) for line in run.ledger.splitlines())
    ledger = {row['receipt']: row for row in rows}
    if inputs.dense_400:
        _400_wide_roles(inputs, ledger, run)
    submission, = (key for key, row in ledger.items()
                   if row['argv'] == [*memory_clock.KUBE, 'create', '-f', '-', '-o', 'json'])
    deletion, = (key for key, row in ledger.items()
                 if row['argv'][:len(memory_clock.KUBE)+1] == [*memory_clock.KUBE, 'delete'])
    checks = inputs.document('dense-memory-checkpoints.json')
    created = _created(inputs, run)
    phases = {phase: _phase(inputs, ledger, run, phase, submission=submission)
              for phase in memory_clock.PHASES}
    _nodes(inputs, ledger, run, checks=checks, phases=phases,
           first_rebind=min(row['after_batch'] for row in created.values()), deletion=deletion)
    idle, loaded = phases['baseline'], phases['loaded']
    analysis.require(idle['owner'] == loaded['owner'] and idle['bounds'][1] < loaded['bounds'][0],
                     'R12 dense idle/loaded owner clock differs')
    return inputs, run, ledger, phases, checks, created, submission, deletion


def replay(directory, *, allow_private_400=False):
    """Authenticate exact native dense identity and nominally paired API/Linux reads."""
    result = {'kind': 'R12DenseNativeReplayV1', 'status': 'held', 'holds': [],
              'continuous_coverage': False, 'scientific_qualified': False}
    try:
        inputs, run, _ledger_rows, phases, checks, created, submission, deletion = _authenticate(
            directory, allow_private_400=allow_private_400)
        result.update(status='discrete_native_scope_verified', run_id=inputs.result['run_id'],
            worker=run.worker.name.replace('_', ''), create_command=submission,
            delete_command=deletion, checkpoints=checks, bound_pods=len(created),
            created_at=created, phases={name: {'owner_raw_ns': row['bounds'],
                'owner_boot_id': row['owner'], 'sample_stop_reason': row['sample_stop_reason'],
                'verified_samples': len(row['provisional']['samples']),
                'provisional_metrics_enclosures': row['provisional']}
                for name, row in phases.items()})
    except _FAILURES as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
