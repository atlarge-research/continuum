"""Build scheduler-managed parallel Jobs and check their completion across polls."""

from uuid import UUID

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


def complete(record, count):
    """Distinguish a count awaiting confirmation from a completed, failed or deleted Job."""
    require(record is not None and not record['metadata'].get('deletionTimestamp'),
            'Job disappeared or is terminating')
    status = record.get('status', {})
    active, succeeded, failed, ready = (
        status.get(key, 0) for key in ('active', 'succeeded', 'failed', 'ready'))
    require(all(isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= count
                for value in (active, succeeded, failed, ready)), 'invalid Job counts')
    uncounted = status.get('uncountedTerminatedPods', {})
    pending = uncounted.get('succeeded', [])
    require(isinstance(pending, list)
            and all(isinstance(uid, str) and str(UUID(uid)) == uid for uid in pending)
            and len(set(pending)) == len(pending) and uncounted.get('failed', []) == []
            and ready <= active and active+succeeded+len(pending) <= count,
            'failed or inconsistent Job accounting')
    conditions = status.get('conditions', [])
    require(isinstance(conditions, list)
            and len({row['type'] for row in conditions}) == len(conditions)
            and all(row['status'] in ('True', 'False', 'Unknown') for row in conditions),
            'invalid Job conditions')
    positive = [row['type'] for row in conditions if row['status'] == 'True']
    require(not failed and positive in ([], ['Complete']), 'Job failed or inconsistent')
    if not positive:
        return False
    require(succeeded == count, 'Job completion counts differ')
    return True


def successes(record, completed, prior=None):
    """The Pod read can be ahead of the Job, but it must cover its known successes."""
    previous, pending, retired, history = prior or (0, set(), set(), [])
    status = record.get('status', {})
    count = status.get('succeeded', 0)
    current = set(status.get('uncountedTerminatedPods', {}).get('succeeded', []))
    transferred = pending-current
    # The Job has no UIDs for counted successes. A newly uncounted Pod cannot
    # explain any earlier tally. These candidate sets are nested as Pods finish.
    history = [(n, candidates-current) for n, candidates in history]
    if count > previous:
        history.append((count, completed-current))
    require(count >= previous+len(transferred) and not retired.intersection(current)
            and current <= completed and all(n <= len(candidates) for n, candidates in history),
            'Job and Pod success accounting differs')
    return count, current, retired | transferred, history
