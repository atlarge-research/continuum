"""Read the matched inputs to an R12 development memory comparison."""

import importlib.util
from pathlib import Path

from modules.benchmarks.analysis import require
from modules.benchmarks.wasm_memory import dense_memory_replay, memory_operands, runtime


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
        'owner_bounds': data['capture_bounds'],
        'owner_raw_ns': [data['clock_capture'][key] for key in ('before_ns', 'after_ns')],
        'samples': report['samples'], 'quarantine': report.get('metrics_quarantine', []),
        'joint': [_observation(row) for row in data['observations'] if row['attempt'] in joint],
    }


def read_case(directory):
    """Return only discrete stock observations from the original held-open workload."""
    inputs, nodes, phases = dense_memory_replay.stock_inputs(directory)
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
        'phases': {name: _phase(*pair) for name, pair in phases.items()},
        'scientific_qualified': False, 'continuous_coverage': False,
        'producer_clock_qualified': False,
    }
