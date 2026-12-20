"""Shared execution and teardown of a cached Kubernetes sleep workload."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from input.configuration.descriptor_discovery import ModuleDescriptor
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution, kube_sleep
from modules.benchmarks.analysis import require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.kube_sleep_cache import CachedRun
from modules.benchmarks.mem_usage import admission, bindings, membership


def _process_cleanup(run, proofs, measured):
    """Check all guests, including later guests after a failure or a missing generation."""
    records, failures = {}, []
    per_pod = 3 if run.runtime == 'runc' else 2
    for name, proof in proofs.items():
        try:
            proof.verify_absence()
            count = len(proof.generations)
            require(not measured or count == per_pod*run.size.pods,
                    'Incomplete process coverage during cleanup')
            records[name] = {'boot_id': proof.boot, 'absent': True, 'generations': count}
        except BaseException as error:
            failures.append(f'{name}: {error or type(error).__name__}')
        worker = proof.worker
        if worker.collector_id:
            try:
                worker.collector_id = kata.read_collector(run, proof.guest, worker.collector_id)
            except BaseException as error:
                failures.append(f'{name}: {error or type(error).__name__}')
    require(not failures, ' / '.join(failures))
    if measured:
        pods = run.request['spec']['parallelism']
        require(len(run.pod_names) == len(run.cids) == len(run.sids) == pods,
                'Extra identities during cleanup')
    document = next(iter(records.values())) if len(records) == 1 else {'workers': records}
    run.save('process-cleanup.json', canonical_json(document))


def cleanup(run, proofs):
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
        _process_cleanup(run, proofs, measured)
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
    layout: Callable
    measure: Callable
    summarize: Callable
    after_cleanup: Callable | None = None

    def planned_scope(self, experiment, plan):
        """Require the same VM layout and full experiment for execution and replay."""
        software, = experiment.software
        targets = ('infrastructure', 'software', 'benchmark')
        require(plan.targets == experiment.run.targets == targets
                and software.config.get('kube_deployment') == 'pod'
                and experiment.benchmark is not None,
                'Sleep benchmark requires all phases and Pod deployment')
        arm = experiment.benchmark.config['runtime']
        count, size = self.layout(experiment.benchmark.config)
        result = kube_sleep.planned_scope(experiment, plan, descriptor=self.descriptor,
            runtime=arm, cores=size.cores, memory=(size.memory_gib,)*(count+1))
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
        run.pause, run.options = pause, options
        protocol = {'options': options, 'warmup': run.request, 'measured': run.job(warmup=False),
                    'pause': pause, **self.settings}
        if run.runtime == 'runc':
            require(grouped or len(run.workers) == 1, 'Expected grouped multi-worker runc reads')
            if grouped:
                protocol['runc_tasks_per_read'] = bindings.TASKS_PER_READ
        run.save('protocol.json', canonical_json(protocol))
        admission.headroom(run, pause, 'initial-capacity.json')
        proofs, images = {}, {}
        for name, worker in run.workers.items():
            if run.runtime == 'runc':
                proofs[name] = bindings.RuncBindings(run, worker, pause, grouped=grouped)
            else:
                proofs[name] = bindings.KataBindings(run, worker, pause)
            images[name] = admission.pull(run, worker)
        return proofs, images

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
        controller, workers, (declaration, image) = kube_sleep.local_bindings(
            experiment, plan, deployment, staged, forwards, directory=directory, scope=scope)
        (directory/'benchmark').mkdir(mode=0o700)
        run = self.run_type(directory, deployment, controller, workers[0],
            image.immutable_ref, image.identity.config_digest, hashes, collector, owner,
            runtime=arm, snapshotter=software.config['runtime_filesystem'],
            additional_workers=workers[1:], size=self.layout(experiment.benchmark.config)[1])
        return run, pause, declaration, image

    def run_benchmark(self, experiment, plan, deployment, runner, staged, forwards, directory):
        """Preserve partial measurements and distinguish workload from deployment cleanup."""
        # pylint: disable=too-many-positional-arguments
        del runner
        run, proofs, result, cause, detail = None, None, None, None, None
        images, placements, options = (), (), {}
        status, removal, removal_detail = 'invalid_input', 'not_started', None
        try:
            options = self.options(experiment)
            run, pause, declaration, image = self._worker_run(
                experiment, plan, deployment, staged, forwards=forwards, directory=directory)
            status = 'launch_failed'
            proofs, observed = self.prepare(run, pause, options)
            images = tuple({'role': 'worker', 'vm_id': state.guest.vm_id,
                            'source_ref': declaration.source_ref,
                            'manifest_digest': image.identity.manifest_digest,
                            'config_digest': run.config_digest, 'staged_ref': run.reference,
                            'observed_image_id': observed[name]}
                           for name, state in run.workers.items())
            placements = tuple({'role': 'worker', 'vm_id': state.guest.vm_id,
                                'guest_name': state.guest.name, 'runtime_node': name}
                               for name, state in run.workers.items())
            status = 'execution_failed'
            result = self.measure(run, proofs)
            status = 'succeeded'
        except BaseException as error:
            cause, detail = error, str(error) or type(error).__name__
        finally:
            if proofs is not None:
                removal, removal_detail = cleanup(run, proofs)
        if status == 'succeeded' and removal == 'succeeded' and self.after_cleanup:
            try:
                self.after_cleanup(run, result)
            except BaseException as error:
                status = 'execution_failed'
                cause, detail = error, str(error) or type(error).__name__
        counts, metrics = self.summarize(result)
        evidence = execution.BenchmarkExecution(self.descriptor.name, options, self.roles,
            dict(run.artifacts) if run is not None else {}, images, placements,
            counts, metrics, status, detail, removal, removal_detail)
        if cause is not None or status != 'succeeded' or removal != 'succeeded':
            raise execution.BenchmarkFailure(evidence) from cause
        return evidence
