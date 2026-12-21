"""Read the matched inputs to an R12 development memory comparison."""

from fractions import Fraction
import importlib.util
from pathlib import Path

from modules.benchmarks.analysis import require, timestamp
from modules.benchmarks.kubernetes_metrics import metric_quantity
from modules.benchmarks.wasm_memory import (
    dense_memory_replay, dense_producer_replay, memory_operands, producer_replay, runtime,
)


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r12_results', PROJECT/'results.py')
results = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(results)


def _versions(inputs, checkpoint):
    """Match individual object versions. List versions may advance independently."""
    job = inputs.document(checkpoint['job_receipt']+'.stdout')
    pods = inputs.document(checkpoint['pods_receipt']+'.stdout', runtime.DENSE_400_LIST_LIMIT)
    versions = {}
    for obj in [job, *pods['items']]:
        meta = obj['metadata']
        version = meta.get('resourceVersion')
        require(isinstance(version, str) and version and version.strip() == version,
                'Missing R12 object version')
        versions[meta['uid']] = version
    require(len(versions) == inputs.count+1, 'R12 checkpoint population differs')
    return versions


def _metric(record, usage):
    return {'timestamp': record['timestamp'], 'window': record['window'],
            'memory_quantity': usage['memory']}


def _observation(row):
    node = row['node_metrics']
    return {
        'attempt': row['attempt'], 'raw_commands': row['raw_commands'],
        **memory_operands.linux_memory(row),
        'node': _metric(node, node['usage']),
        'pods': {name: _metric(pod, pod['containers'][0]['usage'])
                 for name, pod in row['pod_metrics'].items()},
    }


def _phase(data, report):
    joint = set(report['joint_attempts'])
    return {
        'requested_duration_seconds': data['requested_duration_seconds'],
        'max_attempts': data['max_attempts'],
        'owner_bounds': data['capture_bounds'],
        'owner_raw_ns': [data['clock_capture'][key] for key in ('before_ns', 'after_ns')],
        'samples': report['samples'], 'quarantine': report.get('metrics_quarantine', []),
        'joint': [_observation(row) for row in data['observations'] if row['attempt'] in joint],
    }


def _case(inputs, nodes):
    """Match the experiment and the original population for either measurement source."""
    source = results.verified_case(inputs, nodes)
    window = inputs.document('memory-window.json')
    versions = None
    if inputs.count > 10:
        checkpoints = inputs.document('dense-memory-checkpoints.json')
        versions = _versions(inputs, checkpoints['before_loaded'])
        require(versions == _versions(inputs, checkpoints['after_loaded']),
                'R12 object version changed during loaded sampling')
    return {
        **source, 'job_uid': window['job_uid'], 'pod_uids': window['pod_uids'],
        'checkpoint_versions': versions,
        'scientific_qualified': False, 'continuous_coverage': False,
        'producer_clock_qualified': False,
    }


def read_case(directory):
    """Return only discrete stock observations from the original held-open workload."""
    inputs, nodes, phases = dense_memory_replay.stock_inputs(directory)
    return {**_case(inputs, nodes),
            'phases': {name: _phase(*pair) for name, pair in phases.items()}}


def read_producer_case(directory, *, pods):
    """Require the selected density and keep every producer attempt, including exclusions."""
    require(isinstance(pods, int) and pods in (10, 100, 400), 'Invalid R12 producer density')
    reader = producer_replay if pods == 10 else dense_producer_replay
    inputs, nodes, report = reader.producer_inputs(directory, include_operands=True)
    require(inputs is not None, 'R12 private producer held. '+', '.join(report['holds']))
    require(inputs.count == pods, 'R12 producer density differs')
    return {**_case(inputs, nodes), 'producer_replay': report}


def _mean(values):
    samples = tuple(values)
    return sum(samples, Fraction())/len(samples)


def _metrics(records, *, producer=False):
    # Replay rejects conflicting measurements at one timestamp within a source.
    if producer:
        values = {r['producer_latest_timestamp_ns']: r['memory_quantity'] for r in records}
    else:
        values = {timestamp(r['timestamp']): r['memory_quantity'] for r in records}
    return _mean(metric_quantity(value) for value in values.values())


def _producer_series(run):
    free = {'baseline': [], 'loaded': []}
    worker = {phase: [] for phase in free}
    pods = {uid: [] for uid in run['pod_uids'].values()}
    for row in run['producer_replay']['operands']:
        if row['kind'] == 'linux-worker':
            free[row['phase']].append(row['free_bytes']['free'])
        elif row['kind'] == 'kubernetes-worker':
            worker[row['phase']].append(row)
        else:
            require(row['kind'] == 'kubernetes-pod-container', 'Unexpected R12 operand')
            pods[row['pod_uid']].append(row)
    return free, worker, pods


def measurements(run):
    """Use joint attempts only. Return exact signed MiB per application container."""
    producer = 'producer_replay' in run
    if producer:
        free, worker, pods = _producer_series(run)
    else:
        phases = {name: phase['joint'] for name, phase in run['phases'].items()}
        free = {name: [r['free_bytes']['free'] for r in rows] for name, rows in phases.items()}
        worker = {name: [r['node'] for r in rows] for name, rows in phases.items()}
        pods = {name: [r['pods'][name] for r in phases['loaded']] for name in run['pod_uids']}
    idle, busy = (_metrics(worker[name], producer=producer) for name in ('baseline', 'loaded'))
    containers = _mean(_metrics(rows, producer=producer) for rows in pods.values())
    scale = run['pods']*1024**2
    return {'linux': (_mean(free['baseline'])-_mean(free['loaded']))/scale,
            'kubernetes': (busy-idle)/scale, 'pod_metrics': containers/1024**2}


def analyze(directories):
    """Compare the preselected development observations. Preserve the missing cell."""
    paths = tuple(directories)
    require(len(paths) == 26, 'Expected one R12 stock result for each of the 26 available cases')
    rows = [read_case(path) for path in paths]
    report = results.cohort(rows)
    by_arm = {arm: [] for arm in results.analysis.ARMS}
    contracts = {}
    for run in rows:
        for name, phase in run['phases'].items():
            key = run['pods'], name
            contract = phase['requested_duration_seconds'], phase['max_attempts']
            require(contracts.setdefault(key, contract) == contract,
                    f"R12 {name} acquisition differs at {run['pods']} Pods")
        values = measurements(run)
        by_arm[run['arm']].append(values)
        run['measurements'] = {key: float(value) for key, value in values.items()}
    means = {arm: {key: float(_mean(row[key] for row in values))
                   for key in ('linux', 'kubernetes')} if len(values) == 3 else None
             for arm, values in by_arm.items()}
    return {**report, 'density_means': means, 'unit': 'MiB per container',
            'scope': 'Discrete stock readings. One observation per available case.',
            'producer_clock_qualified': False}
