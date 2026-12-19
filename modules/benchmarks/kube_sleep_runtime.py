"""Shared one-worker execution and teardown of a cached Kubernetes sleep workload."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from input.configuration.descriptor_discovery import ModuleDescriptor
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution, kube_headroom, kube_sleep
from modules.benchmarks.analysis import require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.kube_sleep_cache import CachedRun
from modules.benchmarks.mem_usage import admission, bindings, membership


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
        worker = proof.worker
        if worker.collector_id:
            worker.collector_id = kata.read_collector(run, proof.guest, worker.collector_id)
        if measured:
            per_pod = 3 if run.runtime == 'runc' else 2
            pods = run.request['spec']['parallelism']
            require(len(run.pod_names) == len(run.cids) == len(run.sids) == pods
                    and len(proof.generations) == per_pod*pods,
                    'Incomplete process coverage or extra identities during cleanup')
        run.save('process-cleanup.json', canonical_json({
            'boot_id': proof.boot, 'absent': True, 'generations': len(proof.generations)}))
    except BaseException as error:
        failures.append(str(error) or type(error).__name__)
    return ('failed', ' / '.join(failures)) if failures else ('succeeded', None)


@dataclass(frozen=True)
class WorkerProcedure:
    """Bind the concrete workload and its measurements at module registration."""

    descriptor: ModuleDescriptor
    run_type: type[CachedRun]
    roles: tuple[str, ...]
    settings: dict
    measure: Callable
    summarize: Callable

    def planned_scope(self, experiment, plan):
        """Require the same full, fresh, two-guest experiment for execution and replay."""
        software, = experiment.software
        targets = ('infrastructure', 'software', 'benchmark')
        require(plan.targets == experiment.run.targets == targets
                and software.config.get('kube_deployment') == 'pod'
                and experiment.benchmark is not None,
                'Sleep benchmark requires all phases and Pod deployment')
        arm = experiment.benchmark.config['runtime']
        size = kube_headroom.worker_size(experiment.benchmark.config.get('pods'))
        result = kube_sleep.planned_scope(experiment, plan, descriptor=self.descriptor,
            runtime=arm, cores=size.cores, memory=(size.memory_gib, size.memory_gib))
        require(result[1:3] == (1, 2), 'Expected controller then worker')
        admission.software_image(experiment, plan, 'pause')
        if arm != 'runc':
            admission.software_image(experiment, plan, 'jaeger')
        return result

    def preflight(self, prepared):
        """Reject unsupported shapes before infrastructure effects."""
        self.planned_scope(prepared.experiment, prepared.plan)

    def options(self, experiment):
        """Use only the workload fields admitted by this benchmark's descriptor."""
        resolved = self.descriptor.resolve_options(experiment.benchmark.config,
                                                   self.descriptor.name, 'config')
        return {key: value for key, value in resolved.items() if key != 'image_pins'}

    def prepare(self, run, pause, options, *, grouped=True):
        """Use grouped runc reads for new runs and reproduce earlier scalar reads on replay."""
        run.pause = pause
        protocol = {'options': options, 'warmup': run.request, 'measured': run.job(warmup=False),
                    'pause': pause, **self.settings}
        if run.runtime == 'runc' and grouped:
            protocol['runc_tasks_per_read'] = bindings.TASKS_PER_READ
        run.save('protocol.json', canonical_json(protocol))
        admission.headroom(run, pause, 'initial-capacity.json')
        worker, = run.workers.values()
        if run.runtime == 'runc':
            proof = bindings.RuncBindings(run, worker, pause, grouped=grouped)
        else:
            proof = bindings.KataBindings(run, worker, pause)
        return proof, admission.pull(run, worker)

    def _worker_run(self, experiment, plan, deployment, staged, *, forwards, directory):
        """Match the live software installation, local guests and staged image before either Job."""
        directory = Path(directory)
        scope = self.planned_scope(experiment, plan)
        software, = experiment.software
        arm = software.config['runtime']
        pause = admission.staged_image(admission.software_image(experiment, plan, 'pause'),
                                       staged, forwards.registry)
        hashes, owner, collector = admission.kata_inputs(
            experiment, plan, staged, forwards.registry)
        controller, worker, (declaration, image) = kube_sleep.local_bindings(
            experiment, plan, deployment, staged, forwards, directory=directory, scope=scope)
        (directory/'benchmark').mkdir(mode=0o700)
        run = self.run_type(directory, deployment, controller, worker,
            image.immutable_ref, image.identity.config_digest, hashes, collector, owner,
            runtime=arm, snapshotter=software.config['runtime_filesystem'],
            size=kube_headroom.worker_size(experiment.benchmark.config['pods']))
        return run, pause, declaration, image

    def run_benchmark(self, experiment, plan, deployment, runner, staged, forwards, directory):
        """Preserve partial measurements and distinguish workload from deployment cleanup."""
        # pylint: disable=too-many-positional-arguments
        del runner
        run, proof, result, cause, detail = None, None, None, None, None
        images, placements, options = (), (), {}
        status, removal, removal_detail = 'invalid_input', 'not_started', None
        try:
            options = self.options(experiment)
            run, pause, declaration, image = self._worker_run(
                experiment, plan, deployment, staged, forwards=forwards, directory=directory)
            worker = run.worker
            status = 'launch_failed'
            proof, observed = self.prepare(run, pause, options)
            images = ({'role': 'worker', 'vm_id': worker.vm_id,
                       'source_ref': declaration.source_ref,
                       'manifest_digest': image.identity.manifest_digest,
                       'config_digest': run.config_digest, 'staged_ref': run.reference,
                       'observed_image_id': observed},)
            placements = ({'role': 'worker', 'vm_id': worker.vm_id, 'guest_name': worker.name,
                           'runtime_node': run.worker_name},)
            status = 'execution_failed'
            result = self.measure(run, proof)
            status = 'succeeded'
        except BaseException as error:
            cause, detail = error, str(error) or type(error).__name__
        finally:
            if proof is not None:
                removal, removal_detail = cleanup(run, proof)
        counts, metrics = self.summarize(result)
        evidence = execution.BenchmarkExecution(self.descriptor.name, options, self.roles,
            dict(run.artifacts) if run is not None else {}, images, placements,
            counts, metrics, status, detail, removal, removal_detail)
        if cause is not None or status != 'succeeded' or removal != 'succeeded':
            raise execution.BenchmarkFailure(evidence) from cause
        return evidence
