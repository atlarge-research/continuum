"""Measure the signed worker MemFree change with 100 scheduler-managed sleep Pods."""

# Keep the worker's own deadline clock.
# pylint: disable=protected-access
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution, kube_headroom
from modules.benchmarks.analysis import require
from modules.benchmarks.kube_sleep_runtime import WorkerProcedure
from modules.benchmarks.mem_usage import admission, bindings, measurement, membership, workload
from modules.benchmarks.mem_usage.descriptor import DESCRIPTOR
from modules.runtime_dispatch import BenchmarkRuntime

ROLES = ('protocol.json', 'initial-capacity.json', 'warmup.json', 'warmup-cleanup.json',
         'worker-capacity.json', 'memory.json', 'cleanup.json', 'process-cleanup.json',
         'commands.jsonl')


def measure(run, proofs):
    """Keep Kubernetes reads and native binding observations outside the two windows."""
    proof, = proofs.values()
    run.warmup()
    background = {'before_baseline': membership.baseline(run)}
    baseline = run.command(proof.guest, measurement.COMMAND)
    before = measurement.window(baseline, proof.boot)
    background['after_baseline'] = membership.baseline(run)
    records = admission.headroom(run, proof.pause, 'worker-capacity.json')
    total = records[run.worker_name]['total_kib']
    require(before['total_kib'] == total, 'Sample and worker memory differ')

    started = run._now()
    run.create()
    pods = membership.wait_ready(run)
    run.phase_deadline = started+run.request['spec']['activeDeadlineSeconds']
    try:
        pairs, background['before_loaded'] = membership.loaded(run, pods)
        loaded = run.command(proof.guest, measurement.COMMAND)
        current, background['after_loaded'] = membership.loaded(run, pods)
        require(current == pairs, 'Memory CRI membership changed across probe')
        result = measurement.footprint(baseline, loaded, boot_id=proof.boot, ready_pods=len(pods))
        bindings.verify(run, proofs, pods, pairs)
        admission.nodes(run)
        final, _ = membership.loaded(run, pods)
        require(final == pairs and run._now() < run.phase_deadline,
                'Memory identities changed or observation ended late')
    finally:
        run.phase_deadline = None
    result.update(worker=run.worker_name, boot_id=proof.boot, job_uid=run.job_uid, pairs=pairs,
                  background=background)
    run.save('memory.json', canonical_json(result))
    return result


def summarize(result):
    """Keep signed estimates separate from the observed counts."""
    if result is None:
        return {}, {}
    counts = {'pods.ready': result['ready_pods'],
              'samples.baseline': len(result['baseline']['free_kib']),
              'samples.loaded': len(result['loaded']['free_kib'])}
    return counts, {'worker.mib_per_pod': result['mib_per_pod']}


def finalize_result(completion):
    """Seal the portable procedure evidence after deployment teardown."""
    return execution.publish_completion(completion, procedure_id='mem_usage',
        expected_artifact_roles=ROLES, missing_detail='Worker memory observations are missing',
        label='Worker memory comparison')


PROCEDURE = WorkerProcedure(
    DESCRIPTOR, workload.MemoryRun, ROLES,
    settings={'settle_seconds': measurement.SETTLE_SECONDS, 'samples': measurement.SAMPLES,
              'max_delay_ns': measurement.MAX_DELAY_NS,
              'scope': 'whole-worker MemFree estimate including runtime and background activity'},
    layout=lambda _: (1, kube_headroom.FULL), measure=measure, summarize=summarize)
planned_scope = PROCEDURE.planned_scope
RUNTIME = BenchmarkRuntime('mem_usage', PROCEDURE.preflight, PROCEDURE.run_benchmark,
                           finalize_result)
