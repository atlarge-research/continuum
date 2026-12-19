"""Measure the signed worker MemFree change with 100 scheduler-managed sleep Pods."""

# The normal dispatcher passes the admitted deployment and registry to each benchmark.
# pylint: disable=protected-access
from pathlib import Path

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution, kube_sleep
from modules.benchmarks.analysis import require
from modules.benchmarks.mem_usage import admission, bindings, measurement, membership, workload
from modules.benchmarks.mem_usage.descriptor import DESCRIPTOR, IMAGE_PIN, protocol
from modules.runtime_dispatch import BenchmarkRuntime

ROLES = ('protocol.json', 'initial-capacity.json', 'warmup.json', 'warmup-cleanup.json',
         'worker-capacity.json', 'memory.json', 'cleanup.json', 'process-cleanup.json',
         'commands.jsonl')


def planned_scope(experiment, plan):
    """Require the same full, fresh, two-guest experiment for execution and replay."""
    software, = experiment.software
    require(plan.targets == experiment.run.targets == ('infrastructure', 'software', 'benchmark')
            and software.config.get('kube_deployment') == 'pod'
            and experiment.benchmark is not None,
            'Memory comparison requires all phases and Pod deployment')
    arm = experiment.benchmark.config['runtime']
    result = kube_sleep.planned_scope(experiment, plan, descriptor=DESCRIPTOR,
        runtime=arm, memory=(64, 64), image_pin=IMAGE_PIN)
    require(result[1:3] == (1, 2), 'Expected controller then worker')
    admission.software_image(experiment, plan, 'pause')
    if arm != 'runc':
        admission.software_image(experiment, plan, 'jaeger')
    return result


def preflight(prepared):
    """Reject unsupported shapes before infrastructure effects."""
    planned_scope(prepared.experiment, prepared.plan)


def prepare(run, pause):
    """Retain the original requests and check the worker before submitting either Job."""
    run.pause = pause
    run.save('protocol.json', canonical_json({
        'options': protocol(run.runtime), 'warmup': run.request,
        'measured': workload.request(run, warmup=False),
        'settle_seconds': measurement.SETTLE_SECONDS, 'samples': measurement.SAMPLES,
        'max_delay_ns': measurement.MAX_DELAY_NS, 'pause': pause,
        'scope': 'whole-worker MemFree estimate including runtime and background activity'}))
    admission.headroom(run, pause, 'initial-capacity.json')
    proof = bindings.RuncBindings if run.runtime == 'runc' else bindings.KataBindings
    return proof(run, pause), admission.pull(run)


def measure(run, proof):
    """Keep Kubernetes reads and native binding observations outside the two windows."""
    run.warmup()
    background = {'before_baseline': membership.baseline(run)}
    baseline = run.command(run.worker, measurement.COMMAND)
    before = measurement.window(baseline, run.boot)
    background['after_baseline'] = membership.baseline(run)
    total = admission.headroom(run, proof.pause, 'worker-capacity.json')
    require(before['total_kib'] == total, 'Sample and worker memory differ')

    started = run._now()
    run.create()
    pods = membership.wait_ready(run)
    run.phase_deadline = started+run.request['spec']['activeDeadlineSeconds']
    try:
        pairs, background['before_loaded'] = membership.loaded(run, pods)
        loaded = run.command(run.worker, measurement.COMMAND)
        current, background['after_loaded'] = membership.loaded(run, pods)
        require(current == pairs, 'Memory CRI membership changed across probe')
        result = measurement.footprint(baseline, loaded, boot_id=run.boot, ready_pods=len(pods))
        proof.verify(list(pods.values()), pairs)
        admission.nodes(run)
        final, _ = membership.loaded(run, pods)
        require(final == pairs and run._now() < run.phase_deadline,
                'Memory identities changed or observation ended late')
    finally:
        run.phase_deadline = None
    result.update(worker=run.worker_name, boot_id=run.boot, job_uid=run.job_uid, pairs=pairs,
                  background=background)
    run.save('memory.json', canonical_json(result))
    return result


def cleanup(run, proof):
    """Always check observed processes, even after a rejected binding or failed API deletion."""
    measured = run.cache is not None and run.attempted
    failures = []
    try:
        if run.attempted:
            require(run.cleanup() == 'succeeded', 'Sleep cleanup incomplete')
        elif run.cache:
            membership.check_idle(run)
        elif 'warmup-cleanup.json' in run.artifacts:
            failures.append('Warmup identities changed during cleanup')
        else:
            return 'not_started', None
    except BaseException as error:
        failures.append(str(error) or type(error).__name__)
    try:
        proof.verify_absence()
        if run.collector_id:
            run.collector()
        run.save('process-cleanup.json', canonical_json({
            'boot_id': run.boot, 'absent': True, 'generations': len(proof.generations)}))
    except BaseException as error:
        failures.append(str(error) or type(error).__name__)
    per_pod = 3 if run.runtime == 'runc' else 2
    if measured and (len(run.pod_names) != measurement.PODS
                     or len(run.cids) != measurement.PODS or len(run.sids) != measurement.PODS
                     or len(proof.generations) != per_pod*measurement.PODS):
        failures.append('Incomplete process coverage or extra identities during cleanup')
    return ('failed', ' / '.join(failures)) if failures else ('succeeded', None)


def summarize(result):
    """Keep signed estimates separate from the observed counts."""
    if result is None:
        return {}, {}
    counts = {'pods.ready': result['ready_pods'],
              'samples.baseline': len(result['baseline']['free_kib']),
              'samples.loaded': len(result['loaded']['free_kib'])}
    return counts, {'worker.mib_per_pod': result['mib_per_pod']}


def _worker_run(experiment, plan, deployment, staged, forwards, *, directory):
    """Match the live software installation, local guests and staged image before either Job."""
    directory = Path(directory)
    scope = planned_scope(experiment, plan)
    software, = experiment.software
    arm = software.config['runtime']
    pause = admission.staged_image(admission.software_image(experiment, plan, 'pause'),
                                   staged, forwards.registry)
    hashes, owner, collector = admission.kata_inputs(experiment, plan, staged, forwards.registry)
    controller, worker, (declaration, image) = kube_sleep.local_bindings(
        experiment, plan, deployment, staged, forwards, directory=directory, scope=scope)
    (directory/'benchmark').mkdir(mode=0o700)
    run = workload.MemoryRun(directory, deployment, controller, worker,
        image.immutable_ref, image.identity.config_digest, hashes, collector, owner,
        runtime=arm, snapshotter=software.config['runtime_filesystem'])
    return run, pause, declaration, image


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Preserve partial measurements and distinguish workload from deployment cleanup."""
    # pylint: disable=too-many-positional-arguments
    del runner
    run, proof, result, cause, detail = None, None, None, None, None
    images, placements, options = (), (), {}
    status, removal, removal_detail = 'invalid_input', 'not_started', None
    try:
        options = protocol(experiment.benchmark.config['runtime'])
        run, pause, declaration, image = _worker_run(
            experiment, plan, deployment, staged, forwards, directory=directory)
        worker = run.worker
        status = 'launch_failed'
        proof, observed = prepare(run, pause)
        images = ({'role': 'worker', 'vm_id': worker.vm_id, 'source_ref': declaration.source_ref,
                   'manifest_digest': image.identity.manifest_digest,
                   'config_digest': run.config_digest, 'staged_ref': run.reference,
                   'observed_image_id': observed},)
        placements = ({'role': 'worker', 'vm_id': worker.vm_id, 'guest_name': worker.name,
                       'runtime_node': run.worker_name},)
        status = 'execution_failed'
        result = measure(run, proof)
        status = 'succeeded'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
    finally:
        if proof is not None:
            removal, removal_detail = cleanup(run, proof)
    counts, metrics = summarize(result)
    evidence = execution.BenchmarkExecution('mem_usage', options, ROLES,
        dict(run.artifacts) if run is not None else {}, images, placements,
        counts, metrics, status, detail, removal, removal_detail)
    if cause is not None or status != 'succeeded' or removal != 'succeeded':
        raise execution.BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Seal the portable procedure evidence after deployment teardown."""
    return execution.publish_completion(completion, procedure_id='mem_usage',
        expected_artifact_roles=ROLES, missing_detail='Worker memory observations are missing',
        label='Worker memory comparison')


RUNTIME = BenchmarkRuntime('mem_usage', preflight, run_benchmark, finalize_result)
