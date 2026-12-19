"""Reconstruct the declared stress inputs from a moved benchmark result."""

# Use the common receipt reader with procedure-specific limits before hashing.
# pylint: disable=protected-access
import os
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import UUID

from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration.image_requirements import verified_image_ref
from input.configuration.resolved_lock import replay_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis, result_bundle
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.cpu import completion_timing


_ROOT = {'experiment.lock': 'experiment_lock.json',
         'infrastructure.invocation': 'invocation.json',
         'infrastructure.guest_known_hosts': 'guest_known_hosts'}
# The two Jobs share 32 MiB. Final cleanup gets another 16 MiB. Individual
# saves have a 2 MiB limit, while commands.jsonl is appended across phases.
_NATIVE = 48*1024**2
_FILE = 2*1024**2


def _manifest(directory):
    root = result_bundle._open_root(directory)
    try:
        result = result_bundle._read_manifest(root, directory, max_bytes=_FILE)
        artifacts = result['artifacts']
        require(0 < len(artifacts) <= 6144, 'stress artifact count differs')
        total = 0
        for role, pin in artifacts.items():
            size = integer(pin['size'])
            if role not in _ROOT:
                total += size
            elif role != 'experiment.lock':
                require(size <= 16*1024, 'stress invocation or guest pins too large')
            require(pin['path'] == _ROOT.get(role, 'benchmark/'+role)
                    and (role == 'commands.jsonl' or size <= _FILE),
                    'stress artifact path or byte limit differs')
        require(total <= _NATIVE, 'stress native byte limit exceeded')
        result_bundle._validate_receipt(root, result)
    finally:
        os.close(root)
    success = {'status': 'succeeded', 'detail': None}
    require(result['procedure_id'] == 'stress' and result['acceptance']['passed']
            and result['expected_artifact_roles'] == sorted([*runtime.ROLES, *_ROOT])
            and result['outcome'] == result['workload_cleanup'] == success
            and result['deployment_teardown'] == {**success, 'requested': True},
            'stress outcome, cleanup or required evidence differs')
    return result


def _resolve(raw, result):
    lock = decode(raw)
    require(raw == canonical_json(lock)+b'\n'
            and result['lock_sha256'] == 'sha256:'+analysis.sha(raw), 'stress lock differs')
    # Bound VM expansion and admitted module types before invoking installed descriptors.
    settings = lock['payload']['settings']
    provider = settings['provider']
    infra = settings['infrastructure']
    clusters = infra['clusters']
    require(1 <= len(clusters) <= 5, 'stress cluster count differs')
    counts = [integer(row['resources']['vms']['count']) for row in clusters]
    require(all(counts) and sum(counts) in (2, 3, 5)
            and provider['name'] == 'qemu' and Path(provider['config']['base_path']).is_absolute()
            and not provider['config']['external_physical_machines']
            and infra['network']['emulation'] is False and 'trace_pair' not in infra['network']
            and [m['type'] for m in settings['software']['modules']] == ['kube_kata']
            and settings['benchmark']['type'] == 'stress'
            and settings['run']['targets'] == ['infrastructure', 'software', 'benchmark'],
            'stress lock scope differs')
    return replay_lock(lock, label='stress lock')


def _guests(inputs, worker_ids):
    provider = inputs.experiment.provider.config
    invocation = inputs.document('infrastructure.invocation', 16*1024)
    trust = inputs.read('infrastructure.guest_known_hosts', 16*1024)
    ips = analysis.local_cloud_ips(provider, invocation, trust, 1+len(worker_ids))
    placements = inputs.result['placements']
    user = placements[0]['guest_name'].partition('_')[2]
    require(re.fullmatch('[a-z_][a-z0-9_-]*', user), 'stress account name differs')
    controller = SimpleNamespace(vm_id=1, name='cloud_controller_'+user, ip=ips[0])
    workers = tuple(SimpleNamespace(vm_id=i, name=f'cloud{i}_{user}', ip=ip)
                    for i, ip in zip(worker_ids, ips[1:], strict=True))
    require(all(shared._NAME.fullmatch(shared._hostname(g)) for g in (controller, *workers))
            and placements == [{'role': 'worker', 'vm_id': g.vm_id, 'guest_name': g.name,
                                'runtime_node': shared._hostname(g)} for g in workers],
            'stress placement differs')
    return controller, workers


def _registry(inputs, declaration):
    provider = inputs.experiment.provider.config
    authority = f"127.0.0.1:{provider.get('registry_port', 5000)}"
    namespace = provider.get('registry_namespace')
    phase, = (p for p in inputs.plan.phases if p.phase == 'software')
    mapped = (SharedRegistry(authority, namespace, phase.images).destination(declaration)
              if namespace else None)
    return authority, mapped


def _image(inputs, declaration):
    authority, mapped = _registry(inputs, declaration)
    images = inputs.result['observed_images']
    staged = {declaration.local_name: images[0]['staged_ref']}
    reference = verified_image_ref((declaration,), staged, authority, declaration.owner,
                                   'worker', mapped_repository=mapped)
    require(images == [{'role': 'worker', 'vm_id': worker.vm_id, 'staged_ref': reference,
                        'source_ref': declaration.source_ref,
                        'manifest_digest': declaration.source_manifest_digest,
                        'config_digest': declaration.expected_config_digest,
                        'observed_image_id': declaration.expected_config_digest}
                       for worker in inputs.workers], 'stress image identity differs')
    return reference


def _measurements(inputs):
    """Match the saved owner readings and metric before replaying native acquisitions."""
    raw = inputs.read('cpu-samples.json')
    samples = decode(raw)['samples']
    require(isinstance(samples, list) and 3 <= len(samples) <= 1024
            and raw == canonical_json(runtime.cpu_series(samples)), 'stress sample series differs')
    roles = {role for role in inputs.result['artifacts'] if role.startswith('cpu-')}
    expected = {f'cpu-{i}.json' for i in range(1, len(samples)+1)}
    require(roles == expected | {'cpu-samples.json'}
            and all(inputs.read(f'cpu-{i}.json') == canonical_json(row)
                    for i, row in enumerate(samples, 1)), 'stress sample receipts differ')
    timing = inputs.document('completed.json')['timing']
    verified = completion_timing(samples, tuple(map(shared._hostname, inputs.workers)),
        submission_before_ns=timing['submission_before_ns'],
        last_incomplete_before_ns=timing['last_incomplete_before_ns'],
        terminal_before_ns=timing['terminal_before_ns'],
        terminal_after_ns=timing['terminal_after_ns'])
    elapsed = verified['observed_elapsed_ns']/1e9
    metric = {'stress.submission_to_observed_completion_seconds': elapsed}
    require(canonical_json(verified) == canonical_json(timing)
            and canonical_json(inputs.result['metrics']) == canonical_json(metric),
            'stress timing or reported metric differs')
    return samples, timing


class Inputs:
    """Bind the plan and reported summary. Native Job and CPU checks are separate."""

    def __init__(self, directory):
        self.directory = Path(directory).absolute()
        self.result = _manifest(self.directory)
        self.cache = {}
        identifier = UUID(self.result['run_id'])
        require(identifier.version == 4 and str(identifier) == self.result['run_id'],
                'stress invocation ID differs')
        self.token = identifier.hex
        self.experiment, self.plan = _resolve(self.read('experiment.lock'), self.result)
        _, controller, ids, images = runtime.planned_scope(self.experiment, self.plan)
        require(controller == 1 and ids == tuple(range(2, len(ids)+2)), 'stress VM order differs')
        self.controller, self.workers = _guests(self, ids)
        self.reference = _image(self, images['worker'])
        self.config_digest = images['worker'].expected_config_digest
        config = self.experiment.benchmark.config
        options = {k: config[k] for k in ('runtime', 'pods', 'stress_app_timeout')}
        count = options['pods']
        require(self.read('protocol.json') == canonical_json(runtime.protocol(options, len(ids)))
                and canonical_json(self.result['resolved_inputs']) == canonical_json(options)
                and self.result['counts'] == {'applications.requested': count,
                                              'applications.completed': count},
                'stress procedure or counts differ')
        self.samples, self.timing = _measurements(self)

    def collector(self):
        """Derive Jaeger's immutable guest reference from the complete software cohort."""
        software, = self.experiment.software
        phase, = (p for p in self.plan.phases if p.phase == 'software')
        owner = 'software.module:'+software.id
        image, = (d for d in phase.images if d.owner == owner and d.role == 'jaeger')
        require(image.target_vm_ids == tuple(g.vm_id for g in self.workers)
                and image.expected_config_digest == runtime.kata.JAEGER_CONFIG
                and image.source_manifest_digest, 'stress collector declaration differs')
        authority, mapped = _registry(self, image)
        repository = (mapped or image.local_name).partition(':')[0]
        return owner, f'{authority}/{repository}@{image.source_manifest_digest}'

    def read(self, role, cap=_NATIVE):
        """Recheck the bytes of each input against the declared role before use."""
        pin = self.result['artifacts'][role]
        require(pin['size'] <= cap, 'stress input size differs')
        if role not in self.cache:
            self.cache[role] = analysis.read_input(self.directory, {'path': pin['path'],
                'bytes': pin['size'], 'sha256': pin['sha256'][7:]}, cap, cap)
        return self.cache[role]

    def document(self, role, cap=_FILE):
        """Decode a checked JSON artifact without permitting duplicate fields."""
        return decode(self.read(role, cap))
