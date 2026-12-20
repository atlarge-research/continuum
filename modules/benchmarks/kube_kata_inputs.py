"""Bind moved local QEMU results to their kube_kata plan, guests and worker image."""

# Use the common receipt reader with procedure-specific limits before hashing.
# pylint: disable=protected-access
from collections import defaultdict, deque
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
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared
from modules.software.kube_kata import artifact


_ROOT = {'experiment.lock': 'experiment_lock.json',
         'infrastructure.invocation': 'invocation.json',
         'infrastructure.guest_known_hosts': 'guest_known_hosts'}
_FILE = 2*1024**2


def _manifest(directory, procedure, roles, max_bytes, max_artifacts):
    root = result_bundle._open_root(directory)
    try:
        result = result_bundle._read_manifest(root, directory, max_bytes=_FILE)
        artifacts = result['artifacts']
        require(0 < len(artifacts) <= max_artifacts, 'local QEMU artifact count differs')
        phases = (procedure == 'kube_startup'
                  and result['resolved_inputs'].get('phase_capture') is True)
        total = 0
        for role, pin in artifacts.items():
            size = integer(pin['size'])
            if role not in _ROOT:
                total += size
            elif role != 'experiment.lock':
                require(size <= 16*1024, 'local QEMU invocation or guest pins too large')
            large = phases and re.fullmatch(r'command-[0-9]{4}\.stdout', role)
            limit = analysis.TOTAL_CAP if large else _FILE
            require(pin['path'] == _ROOT.get(role, 'benchmark/'+role)
                    and (role == 'commands.jsonl' or size <= limit),
                    'local QEMU artifact path or byte limit differs')
        require(total <= max_bytes, 'local QEMU native byte limit exceeded')
        result_bundle._validate_receipt(root, result)
    finally:
        os.close(root)
    success = {'status': 'succeeded', 'detail': None}
    require(result['procedure_id'] == procedure and not result['acceptance']['missing_evidence']
            and result['expected_artifact_roles'] == sorted([*roles, *_ROOT])
            and result['workload_cleanup'] == success
            and result['deployment_teardown'] == {**success, 'requested': True},
            'procedure, cleanup or required evidence differs')
    return result


def _resolve(raw, result):
    lock = decode(raw)
    require(raw == canonical_json(lock)+b'\n'
            and result['lock_sha256'] == 'sha256:'+analysis.sha(raw), 'local QEMU lock differs')
    # Bound VM expansion and admitted module types before invoking installed descriptors.
    settings = lock['payload']['settings']
    provider = settings['provider']
    infra = settings['infrastructure']
    clusters = infra['clusters']
    require(1 <= len(clusters) <= 5, 'local QEMU cluster count differs')
    counts = [integer(row['resources']['vms']['count']) for row in clusters]
    require(all(counts) and sum(counts) in (2, 3, 5)
            and provider['name'] == 'qemu' and Path(provider['config']['base_path']).is_absolute()
            and not provider['config']['external_physical_machines']
            and infra['network']['emulation'] is False and 'trace_pair' not in infra['network']
            and [m['type'] for m in settings['software']['modules']] == ['kube_kata']
            and settings['benchmark']['type'] == result['procedure_id']
            and settings['run']['targets'] == ['infrastructure', 'software', 'benchmark'],
            'local QEMU lock scope differs')
    return replay_lock(lock, label=result['procedure_id']+' lock')


def _guests(inputs, worker_ids):
    provider = inputs.experiment.provider.config
    invocation = inputs.document('infrastructure.invocation', 16*1024)
    trust = inputs.read('infrastructure.guest_known_hosts', 16*1024)
    ips = analysis.local_cloud_ips(provider, invocation, trust, 1+len(worker_ids))
    placements = inputs.result['placements']
    user = placements[0]['guest_name'].partition('_')[2]
    require(re.fullmatch('[a-z_][a-z0-9_-]*', user), 'local QEMU account name differs')
    controller = SimpleNamespace(vm_id=1, name='cloud_controller_'+user, ip=ips[0])
    workers = tuple(SimpleNamespace(vm_id=i, name=f'cloud{i}_{user}', ip=ip)
                    for i, ip in zip(worker_ids, ips[1:], strict=True))
    require(all(shared._NAME.fullmatch(shared._hostname(g)) for g in (controller, *workers))
            and placements == [{'role': 'worker', 'vm_id': g.vm_id, 'guest_name': g.name,
                                'runtime_node': shared._hostname(g)} for g in workers],
            'local QEMU placement differs')
    return controller, workers


def _image(inputs, declaration):
    authority, mapped = inputs.registry(declaration)
    images = inputs.result['observed_images']
    staged = {declaration.local_name: images[0]['staged_ref']}
    reference = verified_image_ref((declaration,), staged, authority, declaration.owner,
                                   'worker', mapped_repository=mapped)
    require(images == [{'role': 'worker', 'vm_id': worker.vm_id, 'staged_ref': reference,
                        'source_ref': declaration.source_ref,
                        'manifest_digest': declaration.source_manifest_digest,
                        'config_digest': declaration.expected_config_digest,
                        'observed_image_id': declaration.expected_config_digest}
                       for worker in inputs.workers], 'local QEMU image identity differs')
    return reference


class KubeKataInputs:
    """Check common prerequisites. Each procedure verifies its own outcome and native data."""

    def __init__(self, directory, *, procedure, roles, planned_scope, max_bytes, max_artifacts):
        self.directory = Path(directory).absolute()
        self.result = _manifest(self.directory, procedure, roles, max_bytes, max_artifacts)
        self.max_bytes = max_bytes
        self.cache = {}
        identifier = UUID(self.result['run_id'])
        require(identifier.version == 4 and str(identifier) == self.result['run_id'],
                'local QEMU invocation ID differs')
        self.token = identifier.hex
        self.experiment, self.plan = _resolve(self.read('experiment.lock'), self.result)
        _, controller, ids, images = planned_scope(self.experiment, self.plan)
        declaration = images['worker']
        require(controller == 1 and ids == tuple(range(2, len(ids)+2)), 'VM order differs')
        self.controller, self.workers = _guests(self, ids)
        self.reference = _image(self, declaration)
        self.config_digest = declaration.expected_config_digest

    def registry(self, declaration):
        """Resolve the local or namespaced repository in the pinned software cohort."""
        provider = self.experiment.provider.config
        authority = f"127.0.0.1:{provider.get('registry_port', 5000)}"
        namespace = provider.get('registry_namespace')
        phase, = (p for p in self.plan.phases if p.phase == 'software')
        mapped = (SharedRegistry(authority, namespace, phase.images).destination(declaration)
                  if namespace else None)
        return authority, mapped

    def kata_inputs(self):
        """Reconstruct the pinned executables and Jaeger reference without the operator archive."""
        software, = self.experiment.software
        runtime = software.config['runtime']
        if runtime == 'runc':
            return {}, '', ''
        hashes = {kata.QEMU: artifact.QEMU_SHA256, kata.SHIM: artifact.SHIM_SHA256}
        if runtime == 'kata-fc':
            hashes[kata.FC_EXECUTABLE] = kata.FIRECRACKER_SHA256
        phase, = (p for p in self.plan.phases if p.phase == 'software')
        owner = 'software.module:'+software.id
        image, = (d for d in phase.images if d.owner == owner and d.role == 'jaeger')
        require(image.target_vm_ids == tuple(g.vm_id for g in self.workers)
                and image.expected_config_digest == kata.JAEGER_CONFIG
                and image.source_manifest_digest, 'Kata collector declaration differs')
        authority, mapped = self.registry(image)
        repository = (mapped or image.local_name).partition(':')[0]
        return hashes, owner, f'{authority}/{repository}@{image.source_manifest_digest}'

    def read(self, role, cap=None):
        """Recheck the bytes of each input against the declared role before use."""
        if cap is None:
            cap = self.max_bytes
        pin = self.result['artifacts'][role]
        require(pin['size'] <= cap, 'local QEMU input size differs')
        if role not in self.cache:
            self.cache[role] = analysis.read_input(self.directory, {'path': pin['path'],
                'bytes': pin['size'], 'sha256': pin['sha256'][7:]}, cap, cap)
        return self.cache[role]

    def document(self, role, cap=_FILE):
        """Decode a checked JSON artifact without permitting duplicate fields."""
        return decode(self.read(role, cap))


class CommandLedger:
    """Replay reservations in issue order except during independent reads on distinct VMs."""

    def __init__(self, raw, limit):
        require(raw.endswith(b'\n') and 1 <= raw.count(b'\n') <= limit,
                'Command count or framing differs')
        self.rows, self.count, self.batch = [], 0, None
        issued, prior = 0, {}
        for line in raw[:-1].split(b'\n'):
            record = decode(line)
            match = re.fullmatch(r'(?:warmup-)?command-([0-9]{4})', record['receipt'])
            require(match, 'Command name differs')
            number, vm_id = int(match[1]), integer(record['vm_id'])
            # All earlier reservations exist by this completion. A worker cannot
            # have issued its next command until the current one has finished.
            require(number > prior.get(vm_id, 0), 'overlapping commands on one VM')
            issued = max(issued, number)
            prior[vm_id] = issued
            self.rows.append((number, vm_id, line+b'\n'))

    def take(self, guest):
        """Return the original receipt number and the exact line to regenerate."""
        self.count += 1
        require(self.count <= len(self.rows), 'Missing command')
        if self.batch is None:
            number, vm_id, line = self.rows[self.count-1]
            require(number == self.count, 'Sequential command order differs')
        else:
            require(self.batch, 'Missing worker command')
            number, vm_id, line = self.batch.popleft()
        require(vm_id == guest.vm_id, 'Command VM differs')
        return number, line

    def observe_workers(self, pending, observe, guests, controller):
        """Replay each worker serially up to the next controller request."""
        groups, numbers = defaultdict(deque), []
        for row in self.rows[self.count:]:
            number, vm_id, _ = row
            if vm_id == controller.vm_id:
                break
            groups[vm_id].append(row)
            numbers.append(number)
        require(sorted(numbers) == list(range(self.count+1, self.count+len(numbers)+1)),
                'Worker command range differs')
        for node, pods in pending.items():
            self.batch = groups.pop(guests[node].vm_id)
            observe(node, pods)
            require(not self.batch, 'Extra worker commands')
        self.batch = None
        require(not groups, 'Unexpected binding worker')


class StoredCommands(CommandLedger):
    """Match successful native commands to the original input and both streams."""

    def __init__(self, inputs):
        super().__init__(inputs.read('commands.jsonl'), 4096)
        self.inputs = inputs

    def read(self, guest, arguments, payload, stream_limit):
        """Verify the exact command line before consuming any associated streams."""
        number, line = self.take(guest)
        name = f'command-{number:04d}'
        expected = {'receipt': name, 'vm_id': guest.vm_id, 'argv': list(arguments), 'returncode': 0}
        require(line == canonical_json(expected)+b'\n', 'Command differs: '+name)
        read = self.inputs.read
        if payload is not None:
            require(read(name+'.stdin') == payload, 'Command payload differs: '+name)
        cap = _FILE if stream_limit is None else stream_limit
        return read(name+'.stdout', cap), read(name+'.stderr', min(_FILE, cap))

    def finish(self):
        """Refuse extra commands, unrequested stdin and any other unused artifact."""
        require(self.count == len(self.rows)
                and self.inputs.cache.keys() == self.inputs.result['artifacts'].keys(),
                'Unconsumed commands or evidence')
        return self.count
