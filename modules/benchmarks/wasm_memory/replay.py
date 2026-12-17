"""Replay one moved R12 startup result without contacting the owner or guests."""

# Invoke the same bounded input checks and workload validators as memory replay.
# pylint: disable=protected-access
from ipaddress import IPv4Address
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import UUID

from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration.image_requirements import verified_image_ref
from input.configuration.resolved_lock import replay_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis
from modules.benchmarks.analysis import integer, require
from modules.benchmarks.wasm_memory import dense_memory_replay, runtime, startup_clock


def _resolve(inputs):
    """Bound expansion and restrict descriptor selection before rechecking a portable lock."""
    raw = inputs.read('experiment.lock')
    document = analysis.decode(raw)
    require(raw == canonical_json(document)+b'\n'
            and inputs.result['lock_sha256'] == 'sha256:'+analysis.sha(raw),
            'R12 startup portable lock identity differs')
    settings = document['payload']['settings']
    infra = settings['infrastructure']
    provider = settings['provider']
    kinds = sorted(module['type'] for module in settings['software']['modules'])
    network = infra['network']
    clusters = infra['clusters']
    require(1 <= len(clusters) <= 2, 'R12 startup cluster count differs')
    counts = [integer(row['resources']['vms']['count']) for row in clusters]
    require(provider['name'] == 'qemu' and Path(provider['config']['base_path']).is_absolute()
            and not provider['config']['external_physical_machines']
            and network['emulation'] is False and 'trace_pair' not in network
            and kinds in (['kube_kata'], ['kube_kata', 'wasm_runtime'])
            and settings['benchmark']['type'] == 'wasm_memory'
            and settings['run']['targets'] == ['infrastructure', 'software', 'benchmark']
            and all(0 < count <= 2 for count in counts) and sum(counts) == 2,
            'R12 startup lock scope differs')
    experiment, plan = replay_lock(document, label='R12 startup lock')
    owner, controller, worker, declarations = runtime.planned_scope(experiment, plan)
    require((controller, worker) == (1, 2), 'R12 startup controller/worker differs')
    provider = experiment.provider.config
    software, = (row for row in experiment.software if row.descriptor.name == 'kube_kata')
    require(software.config['resource_metrics'] == {'kubelet_insecure_tls': True}
            and (inputs.count == 10 or software.config['pod_capacity'] ==
                 {'max_pods': 500, 'node_cidr_prefix': 22}), 'R12 startup capacity/metrics differ')
    options = experiment.benchmark.config
    selected = {name: options[name] for name in runtime.OPTIONS}
    require(integer(selected['pods']) == inputs.count and selected['pass'] == 'startup'
            and canonical_json(selected) == canonical_json(inputs.result['resolved_inputs']),
            'R12 startup options differ')
    addon = next(('software.module:'+row.id for row in experiment.software
                  if row.descriptor.name == 'wasm_runtime'), None)
    phase, = (row for row in plan.phases if row.phase == 'software')
    image = declarations['worker']
    return provider, phase.images, owner, image, addon


def _result(inputs):
    """Require the original control counts, full role set and both successful cleanups."""
    result = inputs.result
    count = inputs.count
    roles = runtime.STARTUP_ROLES_BY_COUNT[count]
    expected = sorted([*roles, 'experiment.lock', 'infrastructure.invocation',
                       'infrastructure.guest_known_hosts'])
    succeeded = {'status': 'succeeded', 'detail': None}
    require(result['expected_artifact_roles'] == expected, 'R12 required evidence roles differ')
    require(result['procedure_id'] == 'wasm_memory'
            and result['acceptance']['passed'] is True
            and result['outcome'] == result['workload_cleanup'] == succeeded
            and result['deployment_teardown'] == {**succeeded, 'requested': True}
            and result['counts'] == {'applications.requested': count,
                                     'applications.completed': count,
                                     'runtime.bound_sandboxes': count}
            and result['metrics'] == {'runtime.bound_sandboxes': float(count)},
            'R12 startup results or cleanup differ')
    identifier = UUID(result['run_id'])
    require(str(identifier) == result['run_id'], 'R12 invocation ID differs')
    return identifier.hex


def _workload(inputs):
    """Reconstruct the owner request, guest names and pinned image from authenticated inputs."""
    token = _result(inputs)
    provider, software, owner, image, addon = _resolve(inputs)
    invocation = inputs.document('infrastructure.invocation', 16*1024)
    port = provider.get('registry_port', 5000)
    namespace = provider.get('registry_namespace')
    addresses = provider['ip']
    prefix = f"{addresses['prefix']}.{addresses['middle']}"
    controller_ip, worker_ip = (str(IPv4Address(f'{prefix}.{host}')) for host in (2, 3))
    base = f"{addresses['prefix']}.{addresses['middle_base']}.2"
    hosts = invocation['owners']
    require(isinstance(hosts, list) and len(hosts) == 1, 'R12 local owner count differs')
    local = hosts[0]
    require(invocation['kind'] == 'ContinuumInvocation'
            and integer(invocation['schema_version']) == 1
            and invocation['workspace'] == provider['base_path']
            and local['owner_id'] == 'local' and local['real_root'] == invocation['workspace']
            and invocation['bridge'] == provider.get('bridge', 'virbr0')
            and invocation['gateway'] == provider.get('gateway', prefix+'.1')
            and integer(invocation['registry_port']) == port
            and invocation.get('registry_namespace') == namespace
            and invocation['reserved_ips'] == sorted([controller_ip, worker_ip, base]),
            'R12 startup invocation scope differs')
    trust = inputs.read('infrastructure.guest_known_hosts', 16*1024).decode('ascii').splitlines()
    require(len(trust) == 2 and all(re.fullmatch(
        r'\S+ ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-P][A-Za-z0-9+/]{42}', row) for row in trust)
        and {row.split()[0] for row in trust} == {controller_ip, worker_ip}
        and len({row.split()[2] for row in trust}) == 2, 'R12 guest host keys differ')
    placement, = inputs.result['placements']
    worker_name = placement['guest_name']
    stem, _, user = worker_name.partition('_')
    require(placement['role'] == 'worker' and integer(placement['vm_id']) == 2
            and placement['runtime_node'] == worker_name.replace('_', '')
            and stem == 'cloud2' and re.fullmatch('[a-z_][a-z0-9_-]*', user),
            'R12 startup placement differs')
    authority = f'127.0.0.1:{port}'
    mapped = (SharedRegistry(authority, namespace, software).destination(image)
              if namespace else None)
    observed, = inputs.result['observed_images']
    reference = verified_image_ref((image,), {image.local_name: observed['staged_ref']},
                                   authority, owner, 'worker', mapped_repository=mapped)
    require(observed['role'] == 'worker' and integer(observed['vm_id']) == 2
            and observed['source_ref'] == image.source_ref
            and observed['manifest_digest'] == image.source_manifest_digest
            and observed['observed_image_id'] == observed['config_digest']
            == image.expected_config_digest, 'R12 startup worker image differs')
    ssh = Path(invocation['workspace'])/'.continuum'/'ssh'
    return {'directory': Path(token), 'reference': reference,
            'deployment': SimpleNamespace(known_hosts=ssh/'known_hosts',
                                          ssh_key=ssh/'id_rsa_continuum'),
            'controller': SimpleNamespace(vm_id=1, name='cloud_controller_'+user, ip=controller_ip),
            'worker': SimpleNamespace(vm_id=2, name=worker_name, ip=worker_ip),
            'config_digest': image.expected_config_digest, 'runtime_owner': addon,
            'arm': inputs.result['resolved_inputs']['arm'], 'count': inputs.count}


def _owner_stamps(inputs, arm):
    """Supply only diagnostic MONOTONIC readings. RAW timing uses a separate window."""
    if inputs.count == 10:
        return []
    snapshots = inputs.document('dense-concurrency.json')['snapshots']
    require(isinstance(snapshots, list) and 1 <= len(snapshots) <= 300,
            'R12 snapshot count differs')
    values = [integer(row['owner_monotonic_ns']) for row in snapshots]
    if inputs.dense_400 and arm == 'runc-python':
        attempts = inputs.document('dense-startup-timings.json')['attempts']
        require(isinstance(attempts, list) and 1 <= len(attempts) <= inputs.count,
                'R12 binding attempt count differs')
        names = ('bind_begin_ns', 'capture_begin_ns', 'capture_end_ns',
                 'post_capture_receipts_end_ns', 'bind_end_ns')
        values.extend(integer(row[name]) for row in attempts for name in names)
    require(min(values) > 0 and len(set(values)) == len(values),
            'R12 owner diagnostic clock differs')
    return sorted(values, reverse=True)


def _worker_stamps(inputs, attempts):
    previous = 0
    for attempt in attempts:
        raw = inputs.document(attempt['receipt']+'.stdout', runtime.DENSE_400_LIST_LIMIT)
        stamps = raw['worker_monotonic_ns']
        waves = [f'{phase}-{index}' for index in range((attempt['pods']+3)//4)
                 for phase in ('native', 'inline')]
        stages = ['entry', 'cri-info', *waves, 'tasks', 'runtime', 'pre-serialize']
        require(len(stamps) == len(stages), 'R12 diagnostic wave count differs')
        for (stage, stamp), expected in zip(stamps, stages, strict=True):
            require(stage == expected and integer(stamp) > previous,
                    'R12 worker diagnostic clock differs')
            previous = stamp


class _StoredRun(runtime._Run):
    """Drive the same validator with bounded saved responses and compare every emitted byte."""

    def __init__(self, inputs):
        super().__init__(**_workload(inputs))
        self.inputs = inputs
        self.writes = []
        self.running_peak = 0
        self.submission = inputs.document('submission.json')
        self.stamps = _owner_stamps(inputs, self.arm)
        self.ledger = inputs.read('commands.jsonl', runtime.DENSE_400_LEDGER_LIMIT
                                  if self.dense_400 else runtime.NATIVE_STREAM_LIMIT)
        self.offset = 0

    @staticmethod
    def _pause(seconds):
        pass

    def _stamp(self):
        require(self.stamps, 'R12 extra owner clock observation')
        return self.stamps.pop()

    def _submission_clock(self, *, closing):
        key = 'owner_after_ns' if closing else 'owner_before_ns'
        boot = self.submission['owner_boot_id']
        tick = integer(self.submission[key])
        # Only the 100-Pod case has no separate calibrated clock check.
        if self.count == 100 and closing:
            require(isinstance(boot, str) and boot.strip()
                    and 0 < integer(self.submission['owner_before_ns']) < tick,
                    'R12 owner submission clock differs')
        return boot, tick

    def _capture(self, guest, arguments, payload, timeout, **transport):
        # The owner regenerates VM, argv, stdin and successful return code. Check the
        # exact ledger line (including types and delimiters) before accepting the response.
        label = f'command-{self.serial:04d}'
        cap = transport.get('stdout_limit', runtime.NATIVE_STREAM_LIMIT)
        return 0, self.inputs.read(label+'.stdout', cap), self.inputs.read(label+'.stderr')

    def _write(self, path, raw, *, append=False):
        if append:
            require(path == 'benchmark/commands.jsonl' and self.ledger.startswith(raw, self.offset),
                    f'R12 command {self.serial} differs')
            self.offset += len(raw)
            return
        require(self._read(path) == raw, f'R12 artifact differs: {path}')

    def _read(self, path):
        role = path.removeprefix('benchmark/')
        require(path == 'benchmark/'+role, 'R12 artifact path differs')
        return self.inputs.read(role, runtime.DENSE_400_LIST_LIMIT if self.dense_400
                                else runtime.NATIVE_STREAM_LIMIT)

    def owned_job_command(self, operation, *args, **kwargs):
        self.writes.append(operation)
        return super().owned_job_command(operation, *args, **kwargs)

    def pods(self, *, deleting=False):
        rows = super().pods(deleting=deleting)
        if not deleting:
            self.running_peak = max(self.running_peak, sum(map(runtime.running_container, rows)))
        return rows

    def verify(self):
        """Require initial ownership, successful completion and the entire cleanup ledger."""
        if self.dense_400:
            self.native_byte_limit = runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES
        self.record_protocol(self.inputs.result['resolved_inputs'])
        self.node_identities()
        self.pre_pull()
        self.snapshot('baseline')
        self.execute()
        self.node_identities()
        self.cleanup(require_delete=True)
        if self.count in startup_clock.DENSITIES:
            self.save(startup_clock.ROLE, canonical_json(self.inputs.document(startup_clock.ROLE)))
        require(self.writes == ['create', 'delete'] and not self.stamps
                and self.offset == len(self.ledger), 'R12 incomplete ledger or clock replay')
        require(self.completed == self.count == len(self.pod_uids) == len(self.cri)
                and set(self.cri) == set(self.startup_logs) == set(self.pod_uids.values()),
                'R12 completed membership differs')
        require(set(self.inputs.result['artifacts']) == set(self.artifacts) | {
            'experiment.lock', 'infrastructure.invocation', 'infrastructure.guest_known_hosts'},
            'R12 unexpected or missing evidence')
        _worker_stamps(self.inputs, self.startup_400_timings)

    def bounds(self):
        """Only native-verified, exact initial worker frames enter the causal calculation."""
        starts = {uid: self._read(self.artifacts[uid+'.started.application.cri']
                                  if self.count == 10 else self.dense_starts[uid]['file'])
                  for uid in self.cri}
        return startup_clock.bounds(self, self.inputs.document(startup_clock.ROLE),
                                    self.submission, starts)


def startup(directory):
    """Recheck a portable startup result and qualify timing independently where collected."""
    result = {'kind': 'R12StartupReplayV1', 'status': 'held', 'holds': [],
              'continuous_coverage': False, 'scientific_qualified': False,
              'startup_interval_ns': None}
    try:
        inputs = dense_memory_replay.Inputs(directory)
        run = _StoredRun(inputs)
        run.verify()
        peak = (run.count if run.count == 10 else
                inputs.document('dense-concurrency.json')['peak_observed_running'])
        result.update(status='startup_verified', run_id=inputs.result['run_id'], arm=run.arm,
                      bound_pods=len(run.cri), completed=run.completed,
                      peak_pod_phase_running=peak, peak_running_containers=run.running_peak,
                      native_commands=run.serial)
        if run.count in startup_clock.DENSITIES:
            result['startup_interval_ns'] = run.bounds()
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            OverflowError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
