"""One owned endpoint container for the retained in-process combined procedure."""

# Exact admission predicates deliberately remain together for review.
# pylint: disable=too-many-boolean-expressions,protected-access

from dataclasses import dataclass, field
import json
from pathlib import Path
import re

from application.image_classification.src import knative_protocol as fixture_protocol
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from input.configuration.validation_utils import is_int
from modules.benchmarks import kernel_resources
from modules.benchmarks.execution import BenchmarkExecution, BenchmarkFailure
from modules.benchmarks.image_classification import local_measurements, paired_runtime, resources
from modules.benchmarks.image_classification import runtime
from resource_manager.owned_plan import ModuleInvocation


def planned_scope(experiment, plan):
    """Admit only one exact endpoint and the explicit combined image family."""
    benchmark = experiment.benchmark
    guests = experiment.infrastructure.resources
    if (benchmark is None or benchmark.descriptor.name != 'image_classification'
        or plan.targets != experiment.run.targets or 'benchmark' not in plan.targets
        or len(guests) != 1 or guests[0].tier != 'endpoint'
        or benchmark.assigned_vm_ids != (guests[0].vm_id,)
        or experiment.infrastructure.network.endpoint_pairs):
        raise ValueError('Local classification requires exactly one assigned endpoint and no peer')
    vm_id = guests[0].vm_id
    if (len(experiment.software) != 1
        or experiment.software[0].descriptor.name != 'endpoint_runtime'
        or experiment.software[0].assigned_vm_ids != (vm_id,)):
        raise ValueError('Local classification requires exact endpoint runtime ownership')
    software, = (phase for phase in plan.phases if phase.phase == 'software')
    if software.images:
        raise ValueError('Local endpoint software must not declare orchestrator images')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    entry, = phase.actions
    owner = f'benchmark.stage:{benchmark.id}'
    if (entry.owner.kind != ModuleKind.BENCHMARK or entry.owner.id != benchmark.id
        or entry.owner_type != 'image_classification'
        or entry.action != ModuleInvocation((vm_id,), 'capability.endpoint_runtime')):
        raise ValueError('Local invocation differs from the exact endpoint assignment')
    binding, = (binding for binding in experiment.capability_bindings
                if binding.consumer == entry.owner
                and binding.capability == 'capability.endpoint_runtime')
    provider, = binding.providers
    if (provider.kind != ModuleKind.SOFTWARE or provider.id != experiment.software[0].id
        or 'capability.endpoint_runtime' not in experiment.software[0].descriptor.provides):
        raise ValueError('Local endpoint capability binding differs')
    image, = phase.images
    pins = benchmark.config.get('image_pins', {})
    if (set(pins) != {'combined'} or image.role != 'combined' or image.owner != owner
        or image.target_vm_ids != (vm_id,) or image.platform != 'linux/amd64'
        or image.source_ref != pins['combined']['source_ref']
        or image.expected_config_digest != pins['combined']['config_digest']):
        raise ValueError('Local combined image differs from explicit configuration')
    options = {key: value for key, value in benchmark.config.items() if key != 'image_pins'}
    resources.paired_allocations(options)
    if options['applications_per_worker'] != 1 or not 1 <= (
            options['frequency'] * options['duration']) < 2**63:
        raise ValueError('Local classification requires one finite processing component')
    return owner, vm_id, {'combined': image}, options


def expected_roles():
    """Declare required native evidence before any workload operation can fail."""
    return ('commands.jsonl', 'resources.requested.json', 'resources.runtime.json',
            'fixture.manifest.json', 'kernel_resources.json', 'metrics.json',
            'samples.csv', 'measurement.json', *(f'combined.{suffix}' for suffix in (
                'image.json', 'created.json', 'inspect.json', 'stdout', 'stderr',
                'resources.json', 'runtime-version.json')))


@dataclass
class _Run(paired_runtime._Run):  # pylint: disable=protected-access
    kernel_sample: dict = field(default_factory=dict)

    def allocation(self, container):
        if container.role != 'combined':
            raise ValueError('Local runtime requires its one combined component')
        return resources.paired_allocations(self.options)['publisher']

    def inspect(self, container, *, policy=False):
        record = super().inspect(container, policy=policy)
        if policy:
            config = record['Config']
            pairs = [item.partition('=') for item in config['Env']]
            if (config.get('Entrypoint') not in (None, [])
                or config.get('Cmd') != ['python3', '-u', 'combined.py']
                or config.get('WorkingDir') != '/function'
                or len({key for key, _equal, _value in pairs}) != len(pairs)
                or any(not equal for _key, equal, _value in pairs)
                or any(dict((key, value) for key, _equal, value in pairs).get(key) != str(value)
                       for key, value in container.environment.items())):
                if 'combined.execution.failed.json' not in self.artifacts:
                    self.save('combined.execution.failed.json', canonical_json(record))
                raise ValueError('Local baked command or exact environment differs')
        return record

    def sample_kernel(self, container):
        """Bracket one admitted Jammy process with native identity and kernel reads."""
        guest = container.guest
        sample = {'status': 'unobserved', 'vm_id': guest.vm_id, 'guest_uuid': guest.uuid}
        self.kernel_sample = sample
        if getattr(self.deployment, 'guest_release', '20.04') != '22.04':
            sample.update(status='unsupported_cohort', detail='Requires explicit Jammy guest')
            return
        try:
            before = self.inspect(container, policy=True)
            sample['before_raw'] = canonical_json(before).decode()
            if before['State']['OOMKilled'] is not False:
                raise ValueError('Local native OOM state is missing or reports a kill')
            if before['State']['Running'] is not True:
                state = before['State']
                if (state['Status'] != 'exited' or not is_int(state['ExitCode'])
                    or state['ExitCode'] != 0):
                    raise ValueError('Local component exited unsuccessfully before observation')
                sample['detail'] = 'Finite component exited before kernel observation'
                return
            request = {'pid': before['State']['Pid'], 'container_id': container.cid,
                       'runtime': 'docker', 'pod_uid': None}
            sample['request'] = request
            arguments = kernel_resources.arguments(request)
            raw = self.command(guest, arguments)
            sample.update(collector_argv=list(arguments), collector_raw=raw.decode())
            proof = kernel_resources.verify(json.loads(raw), request, self.allocation(container))
            sample['proof'] = proof
            if proof['status'] != 'matches' or proof['usage']['memory_events']['oom_kill'] != 0:
                raise ValueError('Local kernel policy is restricted or reports OOM kills')
            after = self.inspect(container, policy=True)
            sample['after_raw'] = canonical_json(after).decode()
            state = after['State']
            if state['OOMKilled'] is not False or (state['Running'] is False and (
                    not is_int(state['ExitCode']) or state['ExitCode'] != 0)):
                raise ValueError('Local native completion reports OOM or an unsuccessful exit')
            first = runtime._kernel_identity(before, False)
            last = runtime._kernel_identity(after, False)
            if first != last:
                if (first[:-2] == last[:-2] and state['Running'] is False
                    and state['Status'] == 'exited' and is_int(state['Pid']) and state['Pid'] == 0):
                    sample['detail'] = 'Finite component exited before the closing identity read'
                    return
                raise ValueError('Local container identity changed around kernel observation')
            sample['status'] = 'observed'
        except kernel_resources.ProcessDisappeared as error:
            sample.update(status='unobserved', detail=str(error))
        except BaseException as error:
            sample.update(status='failed', detail=str(error) or type(error).__name__)
            raise

    def execute(self):
        container, = self.containers
        self.runtime_versions()
        self.create(container)
        self.status = 'execution_failed'
        self.start(container)
        self.sample_kernel(container)
        self.wait_complete()

    def kernel_summary(self):
        """Report point coverage without upgrading unsupported or incomplete observations."""
        container, = self.containers
        sample = self.kernel_sample or {
            'status': 'unobserved' if getattr(self.deployment, 'guest_release', '20.04') == '22.04'
                      else 'unsupported_cohort',
            'vm_id': container.guest.vm_id, 'guest_uuid': container.guest.uuid,
            'detail': 'No admitted running process sampled'}
        return {'kind': 'ContinuumClassificationKernelSamples', 'schema_version': 1,
                'status': 'complete' if sample.get('status') == 'observed' else 'incomplete',
                'samples': {'combined': sample},
                'limits': 'One guest point; no continuous/peak, physical-host '
                          'or exclusivity claim.'}


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Use the existing owned Docker lifecycle and preserve raw failures before cleanup."""
    # pylint: disable=too-many-positional-arguments,too-many-locals
    del runner
    directory = Path(directory)
    run, cause, detail = None, None, None
    status, cleanup, cleanup_detail = 'invalid_input', 'not_started', None
    options, counts, metrics = {}, {}, {}
    try:
        if not re.fullmatch(r'[a-f0-9]{32}', directory.name):
            raise ValueError('Expected a fresh local invocation token')
        owner, vm_id, declarations, options = planned_scope(experiment, plan)
        guests, images = runtime._bound_images(experiment, plan, deployment, staged, forwards,
                                               owner, declarations)
        (directory / 'benchmark').mkdir(mode=0o700)
        container = paired_runtime._Container('combined', guests[vm_id],
            f'classification-local-{directory.name}-{vm_id}', {
                'CPU_THREADS': max(1, int(options['application_endpoint_cpu'])),
                'FREQUENCY': options['frequency'], 'DURATION': options['duration']})
        run = _Run(directory, deployment, forwards, images, options, (container,),
                   network_mode='none')
        requested = resources.requested_record(options)
        requested['allocations'] = {'combined': run.allocation(container)}
        run.save('resources.requested.json', canonical_json(requested))
        manifest = local_measurements.fixture_path()
        fixture = fixture_protocol.load_fixture(manifest)
        run.save('fixture.manifest.json', manifest.read_bytes())
        status = 'launch_failed'
        run.execute()
        status = 'missing_required_data'
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
        if run is not None and status != 'missing_required_data':
            status = run.status
    finally:
        if run is not None:
            try:
                errors = run.collect()
                run.save('kernel_resources.json', canonical_json(run.kernel_summary()))
                if cause is None:
                    if errors:
                        raise RuntimeError('; '.join(errors))
                    if len(run.observed_images) != 1:
                        raise ValueError('Expected one observed local combined image')
                    image = run.observed_images[0]
                    expected = options['frequency'] * options['duration']
                    samples, metadata, metrics = local_measurements.extract(
                        (directory / run.artifacts['combined.stdout']).read_bytes(), expected,
                        fixture, {'vm_id': vm_id, 'container_id': container.cid, 'image': image,
                                  'artifact': run.artifacts['combined.stdout'], 'format': 'docker'})
                    run.save('samples.csv', samples)
                    run.save('measurement.json', canonical_json(metadata))
                    counts = {'combined.requested': expected, 'combined.processed': expected}
                    run.save('metrics.json', canonical_json({'counts': counts, 'metrics': metrics}))
                    if set(run.artifacts) != set(expected_roles()):
                        raise ValueError('Missing required local classification artifacts')
                    status = 'succeeded'
                elif errors:
                    cause.add_note('Local collection failed: ' + '; '.join(errors))
            except Exception as error:
                if cause is None:
                    cause, detail = error, str(error) or type(error).__name__
                else:
                    cause.add_note(f'Local collection failed: {error}')
            finally:
                errors = run.cleanup()
                cleanup, cleanup_detail = (
                    ('failed', '; '.join(errors)) if errors else ('succeeded', None))
    evidence = BenchmarkExecution('image_classification', options, expected_roles(),
        dict(run.artifacts) if run else {}, tuple(run.observed_images) if run else (),
        tuple(run.placements) if run else (), counts, metrics, status, detail,
        cleanup, cleanup_detail)
    if cause is not None or cleanup != 'succeeded':
        raise BenchmarkFailure(evidence) from cause
    return evidence
