"""Build scheduler-managed parallel Jobs for the sleep and CPU benchmarks."""

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import require


def parallel(name, labels, workers, reference, *, runtime, pods, deadline, env):
    """Keep the image command and spread one phase evenly over the assigned workers."""
    require(isinstance(workers, (list, tuple, dict)) and workers
            and all(isinstance(worker, str) and worker for worker in workers)
            and len(set(workers)) == len(workers), 'Expected distinct worker names')
    require(isinstance(pods, int) and not isinstance(pods, bool) and pods > 0
            and pods % len(workers) == 0, 'Expected an equal Pod count per worker')
    terms = [{'matchFields': [{'key': 'metadata.name', 'operator': 'In', 'values': [worker]}]}
             for worker in workers]
    spec = {
        'restartPolicy': 'Never',
        'affinity': {'nodeAffinity': {
            'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': terms}}},
        'containers': [{'name': 'empty', 'image': reference, 'imagePullPolicy': 'Never',
                        'env': env}],
    }
    if runtime != 'runc':
        spec['runtimeClassName'] = runtime
    if len(workers) > 1:
        require(labels, 'Expected phase labels for the topology spread selector')
        spec['topologySpreadConstraints'] = [{
            'maxSkew': 1, 'topologyKey': 'kubernetes.io/hostname',
            'whenUnsatisfiable': 'DoNotSchedule', 'labelSelector': {'matchLabels': labels}}]
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
            'metadata': {'namespace': 'default', 'name': name, 'labels': labels},
            'spec': {'completions': pods, 'parallelism': pods, 'backoffLimit': 0,
                     'activeDeadlineSeconds': deadline,
                     'template': {'metadata': {'labels': labels}, 'spec': spec}}}


def matches_placement(actual, expected):
    """Compare the scheduler constraints independently of the observed Node assignment."""
    spread = 'topologySpreadConstraints'
    return (actual.get('affinity') == expected['affinity']
            and actual.get('nodeSelector', {}) == {}
            and (spread in actual) == (spread in expected)
            and canonical_json(actual.get(spread)) == canonical_json(expected.get(spread)))
