"""Execute disjoint explicit Mist pairs with the existing owned Docker lifecycle."""
# These siblings share the same internal executor and evidence contract.
# pylint: disable=protected-access,too-many-positional-arguments,too-many-locals

from pathlib import Path
import re
import time

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.execution import BenchmarkExecution, BenchmarkFailure
from modules.benchmarks.image_classification import paired_runtime as paired, resources, runtime
from modules.benchmarks.image_classification.measurements import extract


_DERIVED = {'samples.csv', 'measurement.json', 'metrics.json'}
START_POLICY = 'all brokers ready, then sequential publisher starts before any wait'


def expected_roles(groups):
    """Describe obligations before execution, including failures with no created containers."""
    return ('groups.json', 'samples.csv', 'measurement.json', 'metrics.json', *(
        f'pair.{worker}.{role}' for worker, publisher in groups
        for role in paired.expected_roles(publisher) if role not in _DERIVED))


def group_record(groups):
    """Preserve the explicit mapping separately from cloud contiguous grouping."""
    return {'schema_version': 1, 'backend': 'paired_endpoint_docker',
            'groups': [{'worker_vm_id': worker, 'publisher_vm_ids': [publisher]}
                       for worker, publisher in groups],
            'start_policy': START_POLICY,
            'limits': 'Configured nominal demand; starts are not simultaneous or sustained '
                      'offer evidence'}


def _save(directory, artifacts, role, data):
    path = 'benchmark/' + role
    with (directory / path).open('xb') as stream:
        stream.write(data)
    artifacts[role] = path


def _measurements(runs, options, directory, artifacts):
    count = options['frequency'] * options['duration']
    components, expected = [], {}
    for run in runs:
        subscriber, publisher = run.containers
        components.extend(run.measurement_components())
        expected[f'subscriber.{subscriber.guest.vm_id}'] = count
        expected[f'publisher.{publisher.guest.vm_id}'] = count
    samples, metadata, optional = extract(components, expected, configured_demand={
        'frequency_hz_per_publisher': options['frequency'], 'duration_seconds': options['duration'],
        'publisher_count': len(runs), 'kind': 'configured_nominal_demand_not_observed_offer_rate'})
    _save(directory, artifacts, 'samples.csv', samples)
    _save(directory, artifacts, 'measurement.json', canonical_json(metadata))
    return optional


def _metrics(runs, directory, count):
    counts, metrics = {}, {}
    total = 0
    for run in runs:
        subscriber, publisher = run.containers
        if set(run.artifacts) != set(paired.expected_roles(publisher.guest.vm_id)) - _DERIVED:
            raise ValueError(f'Missing required artifacts for {run.artifact_prefix}')
        logs = {container.role: (directory / run.artifacts[f'{container.prefix}.stdout'])
                .read_text(encoding='utf-8').splitlines() for container in run.containers}
        measured, values = runtime._metrics(logs['subscriber'],
                                            {publisher.guest.vm_id: logs['publisher']}, count)
        total += measured['subscriber.processed']
        for source, target in ((measured, counts), (values, metrics)):
            for key, value in source.items():
                name = (f'subscriber.{subscriber.guest.vm_id}.' + key.partition('.')[2]
                        if key.startswith('subscriber.') else key)
                if name in target:
                    raise ValueError('Duplicate paired metric identity')
                target[name] = value
    counts['subscriber.processed'] = total
    return counts, metrics


def _check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError('Grouped pair completion timed out')


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Start all finite pairs before waiting, and collect/clean every instantiated pair."""
    del runner
    directory = Path(directory)
    runs, artifacts, groups, options = [], {}, (), {}
    expected = expected_roles(())
    status, detail, cause = 'invalid_input', None, None
    counts, metrics, cleanup_errors = {}, {}, []
    try:
        if not re.fullmatch(r'[0-9a-f]{32}', directory.name):
            raise ValueError('Expected a fresh pilot invocation token')
        owner, groups, declarations, options = paired.planned_pairs(experiment, plan)
        expected = expected_roles(groups)
        guests, images = runtime._bound_images(experiment, plan, deployment, staged, forwards,
                                               owner, declarations)
        (directory / 'benchmark').mkdir(mode=0o700)
        for worker, publisher in groups:
            prefix = f'pair.{worker}'
            (directory / 'benchmark' / prefix).mkdir(mode=0o700)
            containers = (
                paired._Container('subscriber', guests[worker],
                    f'classification-{directory.name}-subscriber-{worker}',
                    {'MQTT_LOCAL_IP': guests[worker].ip, 'MQTT_LOGS': 'True',
                     'CPU_THREADS': max(1, int(options['application_worker_cpu'])),
                     'ENDPOINT_CONNECTED': 1}),
                paired._Container('publisher', guests[publisher],
                    f'classification-{directory.name}-{publisher}',
                    {'MQTT_LOCAL_IP': guests[publisher].ip, 'MQTT_REMOTE_IP': guests[worker].ip,
                     'MQTT_LOGS': 'True', 'FREQUENCY': options['frequency'],
                     'DURATION': options['duration']}))
            runs.append(paired._Run(directory, deployment, forwards, images, options, containers,
                                    artifact_prefix=prefix))
        _save(directory, artifacts, 'groups.json', canonical_json(group_record(groups)))
        status = 'launch_failed'
        for run in runs:
            run.save('resources.requested.json',
                     canonical_json(resources.requested_record(options)))
            run.prepare()
        status = 'execution_failed'
        deadline = time.monotonic() + options['duration'] + 180
        for run in runs:
            _check_deadline(deadline)
            run.start(run.containers[1])
        for run in runs:
            for container in run.containers:
                _check_deadline(deadline)
                run.sample_kernel(container)
        for run in runs:
            run.wait_complete(deadline)
        status = 'missing_required_data'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
        if status == 'launch_failed' and runs:
            status = run.status
            if status == 'readiness_timeout' and not isinstance(error, TimeoutError):
                status = 'execution_failed'
    finally:
        errors = []
        for run in runs:
            try:
                errors.extend(f'{run.artifact_prefix}: {error}' for error in run.collect())
            except BaseException as error:
                errors.append(f'{run.artifact_prefix}: {error}')
            artifacts.update({f'{run.artifact_prefix}.{role}': path
                              for role, path in run.artifacts.items()})
        if cause is not None:
            for error in errors:
                cause.add_note('Paired collection: ' + error)
        try:
            if runs:
                optional = _measurements(runs, options, directory, artifacts)
                if cause is None:
                    if errors:
                        raise RuntimeError('; '.join(errors))
                    counts, metrics = _metrics(runs, directory,
                                               options['frequency'] * options['duration'])
                    metrics.update(optional)
                    _save(directory, artifacts, 'metrics.json', canonical_json(
                        {'counts': counts, 'metrics': metrics}))
                    if set(artifacts) != set(expected):
                        raise ValueError('Missing required grouped pair artifacts')
                    status = 'succeeded'
        except BaseException as error:
            if cause is None:
                cause, detail = error, str(error) or type(error).__name__
            else:
                cause.add_note('Paired measurements: ' + str(error))
        finally:
            for run in runs:
                try:
                    cleanup_errors.extend(f'{run.artifact_prefix}: {error}'
                                          for error in run.cleanup())
                except BaseException as error:
                    cleanup_errors.append(f'{run.artifact_prefix}: {error}')
    evidence = BenchmarkExecution('image_classification', options, expected, artifacts,
        tuple(image for run in runs for image in run.observed_images),
        tuple(row for run in runs for row in run.placements), counts, metrics, status, detail,
        'failed' if cleanup_errors else ('succeeded' if runs else 'not_started'),
        '; '.join(cleanup_errors) or None)
    if cause is not None or cleanup_errors:
        raise BenchmarkFailure(evidence) from cause
    return evidence
