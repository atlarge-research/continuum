"""Measure cached Kubernetes startup and verify the active tasks on every assigned worker."""

# Keep readiness and live checks on the worker run's own deadline clock.
# pylint: disable=protected-access
from contextlib import nullcontext
from functools import partial

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.analysis import require
from modules.benchmarks.kube_sleep_runtime import WorkerProcedure
from modules.benchmarks.kube_startup import phase_capture, timing, workload
from modules.benchmarks.kube_startup.descriptor import DESCRIPTOR, layout
from modules.benchmarks.mem_usage import admission, bindings, membership
from modules.runtime_dispatch import BenchmarkRuntime

READY_SECONDS = 30
VERIFY_SECONDS = 180
ROLES = ('protocol.json', 'initial-capacity.json', 'warmup.json', 'warmup-cleanup.json',
         'worker-capacity.json', 'owner-clock.json', 'startup.json', 'cleanup.json',
         'process-cleanup.json', 'commands.jsonl')


def measure(run, proofs):
    """Stop the timer at Running, then verify the original attempts through the final read."""
    run.warmup()
    membership.baseline(run)
    admission.headroom(run, run.pause, 'worker-capacity.json')
    phases = run.options.get('phase_capture')
    starts = phase_capture.begin(run) if phases else None
    try:
        with run.observe_clocks() if phases else nullcontext() as clocks:
            run.phase_data = clocks
            result = timing.measure(run)
            deadline = run._now()+VERIFY_SECONDS
            confirm = partial(timing.confirm, run, result['pods'])
            pods = membership.wait_ready(run, timeout=READY_SECONDS, confirm=confirm)
            run.phase_deadline = deadline
            pairs, before = membership.loaded(run, pods, confirm=confirm)
            bindings.verify(run, proofs, pods, pairs, observer=run.observe_workers)
        admission.nodes(run)
        if phases:
            phase_capture.clocks(run, clocks, run.intervals[0]['before_ns'])
            phase_capture.collect(run, starts, result['pods'])
            result.update(phase_clocks={'origin': clocks['origin'], 'end_ns': clocks['end_ns']},
                          pod_names=dict(run.pod_names))
        current, after = membership.loaded(run, pods, confirm=confirm)
        require(current == pairs and run._now() < deadline,
                'Startup identities changed or verification ended late')
    finally:
        run.phase_deadline = None
    if len(proofs) == 1:
        result.update(worker=run.worker_name, boot_id=proofs[run.worker_name].boot)
    else:
        result['worker_boot_ids'] = {name: proof.boot for name, proof in proofs.items()}
    result.update(pairs=pairs,
                  background={'before_verification': before, 'after_verification': after})
    run.save('startup.json', canonical_json(result))
    return result


def summarize(result):
    """Expose the owner observation and its uncertainty separately from readiness."""
    if result is None:
        return {}, {}
    counts = {'pods.running': len(result['pods']), 'pods.ready': len(result['pairs']),
              'startup.polls': len(result['polls'])}
    return counts, {'startup.observed_ns': result['observed_ns'],
                    'startup.poll_width_ns': result['poll_width_ns']}


def finalize_result(completion):
    """Seal the clock evidence, workload and deployment outcomes together."""
    return execution.publish_completion(completion, procedure_id='kube_startup',
        expected_artifact_roles=ROLES, missing_detail='Startup observations are missing',
        label='Kubernetes startup')


PROCEDURE = WorkerProcedure(
    DESCRIPTOR, workload.StartupRun, ROLES,
    settings={'settle_seconds': timing.SETTLE_SECONDS, 'max_polls': timing.MAX_POLLS,
              'poll_seconds': timing.POLL_SECONDS, 'deadline_seconds': timing.DEADLINE_SECONDS,
              'ready_seconds': READY_SECONDS, 'verify_seconds': VERIFY_SECONDS,
              'scope': 'owner submission through first full Running observation'},
    layout=layout, measure=measure, summarize=summarize, after_cleanup=phase_capture.traces)
RUNTIME = BenchmarkRuntime('kube_startup', PROCEDURE.preflight, PROCEDURE.run_benchmark,
                           finalize_result)
