"""Run the retained equal cloud-worker groups through the existing owned worker executor."""
# The sibling executor shares this module's internal workload contract.
# pylint: disable=protected-access

from pathlib import Path
import re
import time

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.image_classification import runtime


_DERIVED = {'samples.csv', 'measurement.json', 'metrics.json'}


def _scopes(experiment, plan, deployment, staged, forwards):
    owner, controller, groups, declarations, options = runtime._planned_groups(experiment, plan)
    if len(groups) < 2:
        raise ValueError('Grouped classification requires multiple workers')
    guests, images = runtime._bound_images(experiment, plan, deployment, staged, forwards,
                                           owner, declarations)
    kernel = experiment.provider.config.get('guest_release', '20.04') == '22.04'
    return tuple(runtime._Scope(owner, guests[controller], guests[worker],
        tuple(guests[vm_id] for vm_id in publishers), options, images, kernel)
        for worker, publishers in groups)


def _required(scopes):
    return ('groups.json', 'samples.csv', 'measurement.json', 'metrics.json', *(
        f'worker.{scope.worker.vm_id}.{role}' for scope in scopes
        for role in runtime._expected_roles(scope.endpoints) if role not in _DERIVED))


def _save(directory, artifacts, role, data):
    relative = 'benchmark/' + role
    with (directory / relative).open('xb') as stream:
        stream.write(data)
    artifacts[role] = relative


def _measurements(runs, directory, artifacts):
    options = runs[0].scope.options
    count = options['duration'] * options['frequency']
    expected, components = {}, []
    for run in runs:
        expected[f'subscriber.{run.scope.worker.vm_id}'] = count * len(run.scope.endpoints)
        expected.update({f'publisher.{guest.vm_id}': count for guest in run.scope.endpoints})
        components.extend(run.measurement_components())
    samples, metadata, optional = runtime.extract_measurements(components, expected,
        configured_demand={'frequency_hz_per_publisher': options['frequency'],
            'duration_seconds': options['duration'],
            'publisher_count': sum(len(run.scope.endpoints) for run in runs),
            'kind': 'configured_nominal_demand_not_observed_offer_rate'})
    _save(directory, artifacts, 'samples.csv', samples)
    _save(directory, artifacts, 'measurement.json', canonical_json(metadata) + b'\n')
    return optional


def _metrics(runs, directory):
    counts, metrics = {}, {}
    total = 0
    for run in runs:
        expected = set(runtime._expected_roles(run.scope.endpoints)) - _DERIVED
        if set(run.artifacts) != expected:
            raise ValueError(f'Missing required classification artifacts for {run.artifact_prefix}')
        raw = (directory / run.artifacts['subscriber.cri']).read_bytes()
        _, worker = runtime._cri_streams(raw)
        publishers = {guest.vm_id: (directory / run.artifacts[f'publisher.{guest.vm_id}.stdout'])
                      .read_text(encoding='utf-8').splitlines() for guest in run.scope.endpoints}
        measured, values = runtime._metrics(worker, publishers,
            run.scope.options['duration'] * run.scope.options['frequency'])
        total += measured['subscriber.processed']
        for source, target in ((measured, counts), (values, metrics)):
            for key, value in source.items():
                name = (f'subscriber.{run.scope.worker.vm_id}.' + key.partition('.')[2]
                        if key.startswith('subscriber.') else key)
                if name in target:
                    raise ValueError('Duplicate native classification metric identity')
                target[name] = value
    counts['subscriber.processed'] = total
    return counts, metrics


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    # pylint: disable=too-many-positional-arguments
    """Prepare every broker before starting publishers; always collect and clean every group."""
    del runner
    directory = Path(directory)
    runs, artifacts, scopes = [], {}, ()
    expected = ('groups.json', 'samples.csv', 'measurement.json', 'metrics.json')
    status, detail, cause = 'invalid_input', None, None
    counts, metrics, cleanup_errors = {}, {}, []
    try:
        if not re.fullmatch(r'[0-9a-f]{32}', directory.name):
            raise ValueError('Expected a fresh pilot invocation token')
        scopes = _scopes(experiment, plan, deployment, staged, forwards)
        expected = _required(scopes)
        (directory / 'benchmark').mkdir(mode=0o700)
        for scope in scopes:
            prefix = f'worker.{scope.worker.vm_id}'
            (directory / 'benchmark' / prefix).mkdir(mode=0o700)
            run = runtime._Run(directory, scope, deployment, forwards, directory.name,
                               artifact_prefix=prefix)
            run.publishers = tuple(runtime._Publisher(guest,
                f'classification-{directory.name}-{guest.vm_id}') for guest in scope.endpoints)
            runs.append(run)
        _save(directory, artifacts, 'groups.json', canonical_json({
            'schema_version': 1,
            'groups': [{'worker_vm_id': scope.worker.vm_id,
                        'publisher_vm_ids': [guest.vm_id for guest in scope.endpoints]}
                       for scope in scopes],
            'start_policy': 'all brokers ready, then sequential publisher starts before any wait',
            'limits': 'Configured nominal demand; starts are not simultaneous or sustained '
                      'offer evidence',
        }) + b'\n')
        status = 'launch_failed'
        for run in runs:
            run.save('resources.requested.json', canonical_json(
                runtime.resource_policy.requested_record(run.scope.options)) + b'\n')
            run.prepare()
            run.create_publishers()
        status = 'readiness_timeout'
        for run in runs:
            run.ready()
        status = 'execution_failed'
        deadline = time.monotonic() + scopes[0].options['duration'] + 180
        for run in runs:
            run.start_publishers()
        for run in runs:
            run.wait_complete(deadline)
        status = 'missing_required_data'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
        if status == 'readiness_timeout' and not isinstance(error, TimeoutError):
            status = 'execution_failed'
    finally:
        collection_errors = []
        for run in runs:
            try:
                collection_errors.extend(f'{run.artifact_prefix}: {error}'
                                         for error in run.collect())
            except BaseException as error:
                collection_errors.append(f'{run.artifact_prefix}: {error}')
            artifacts.update({run.artifact_prefix + '.' + role: path
                              for role, path in run.artifacts.items()})
        if cause is not None:
            for error in collection_errors:
                cause.add_note('Grouped collection: ' + error)
        try:
            if runs:
                optional = _measurements(runs, directory, artifacts)
                if cause is None:
                    if collection_errors:
                        raise RuntimeError('; '.join(collection_errors))
                    counts, metrics = _metrics(runs, directory)
                    metrics.update(optional)
                    _save(directory, artifacts, 'metrics.json', canonical_json({
                        'counts': counts, 'metrics': metrics}) + b'\n')
                    if set(artifacts) != set(expected):
                        raise ValueError('Missing required grouped classification artifacts')
                    status = 'succeeded'
        except BaseException as error:
            if cause is None:
                cause, detail = error, str(error) or type(error).__name__
        finally:
            for run in runs:
                try:
                    cleanup_errors.extend(f'{run.artifact_prefix}: {error}'
                                          for error in run.cleanup())
                except BaseException as error:
                    cleanup_errors.append(f'{run.artifact_prefix}: {error}')
    evidence = runtime.BenchmarkExecution(
        'image_classification', scopes[0].options if scopes else {},
        expected, artifacts, tuple(image for run in runs for image in run.images),
        tuple(row for run in runs for row in run.placements), counts, metrics, status, detail,
        'failed' if cleanup_errors else ('succeeded' if runs else 'not_started'),
        '; '.join(cleanup_errors) or None)
    if cause is not None or cleanup_errors:
        raise runtime.BenchmarkFailure(evidence) from cause
    return evidence
