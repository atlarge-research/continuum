"""Replay a moved R12 startup or stock memory result without contacting owner or guests."""

# Reuse the bounded reader and original workload validators.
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
from modules.benchmarks.empty import clock
from modules.benchmarks.wasm_memory import (
    dense_memory_replay, memory_clock, memory_membership, runtime, startup_clock,
)


def _resolve(inputs, memory_pass=False):
    """Bound expansion and restrict descriptor selection before rechecking a portable lock."""
    raw = inputs.read('experiment.lock')
    document = analysis.decode(raw)
    require(raw == canonical_json(document)+b'\n'
            and inputs.result['lock_sha256'] == 'sha256:'+analysis.sha(raw),
            'R12 portable lock identity differs')
    settings = document['payload']['settings']
    infra = settings['infrastructure']
    provider = settings['provider']
    kinds = sorted(module['type'] for module in settings['software']['modules'])
    network = infra['network']
    clusters = infra['clusters']
    require(1 <= len(clusters) <= 2, 'R12 cluster count differs')
    counts = [integer(row['resources']['vms']['count']) for row in clusters]
    require(provider['name'] == 'qemu' and Path(provider['config']['base_path']).is_absolute()
            and not provider['config']['external_physical_machines']
            and network['emulation'] is False and 'trace_pair' not in network
            and kinds in (['kube_kata'], ['kube_kata', 'wasm_runtime'])
            and settings['benchmark']['type'] == 'wasm_memory'
            and settings['run']['targets'] == ['infrastructure', 'software', 'benchmark']
            and all(0 < count <= 2 for count in counts) and sum(counts) == 2,
            'R12 lock scope differs')
    experiment, plan = replay_lock(document, label='R12 lock')
    owner, controller, worker, declarations = runtime.planned_scope(experiment, plan)
    require((controller, worker) == (1, 2), 'R12 controller/worker differs')
    provider = experiment.provider.config
    software, = (row for row in experiment.software if row.descriptor.name == 'kube_kata')
    require(software.config['resource_metrics'] == {'kubelet_insecure_tls': True}
            and (inputs.count == 10 or software.config['pod_capacity'] ==
                 {'max_pods': 500, 'node_cidr_prefix': 22}), 'R12 capacity/metrics differ')
    options = experiment.benchmark.config
    selected = {name: options[name] for name in runtime.OPTIONS}
    require(integer(selected['pods']) == inputs.count
            and selected['pass'] == ('memory' if memory_pass else 'startup')
            and canonical_json(selected) == canonical_json(inputs.result['resolved_inputs']),
            'R12 options differ')
    addon = next(('software.module:'+row.id for row in experiment.software
                  if row.descriptor.name == 'wasm_runtime'), None)
    phase, = (row for row in plan.phases if row.phase == 'software')
    image = declarations['worker']
    return provider, phase.images, owner, image, addon


def _result(inputs, memory_pass):
    """Require the original control counts, full role set and both successful cleanups."""
    result = inputs.result
    count = inputs.count
    counts = {'applications.requested': count, 'applications.completed': count,
              'runtime.bound_sandboxes': count}
    if memory_pass:
        require(count == 10, 'R12 stock memory replay requires ten Pods')
        roles = runtime.MEMORY_ROLES
        counts.update({'applications.started': count, 'applications.completed': 0})
    else:
        roles = runtime.STARTUP_ROLES_BY_COUNT[count]
    expected = sorted([*roles, 'experiment.lock', 'infrastructure.invocation',
                       'infrastructure.guest_known_hosts'])
    succeeded = {'status': 'succeeded', 'detail': None}
    require(result['expected_artifact_roles'] == expected, 'R12 required evidence roles differ')
    require(result['procedure_id'] == 'wasm_memory'
            and result['acceptance']['passed'] is True
            and result['outcome'] == result['workload_cleanup'] == succeeded
            and result['deployment_teardown'] == {**succeeded, 'requested': True}
            and canonical_json(result['counts']) == canonical_json(counts)
            and result['metrics'] == {'runtime.bound_sandboxes': float(count)},
            'R12 results or cleanup differ')
    identifier = UUID(result['run_id'])
    require(str(identifier) == result['run_id'], 'R12 invocation ID differs')
    return identifier.hex


def _workload(inputs, memory_pass=False):
    """Reconstruct the owner request, guest names and pinned image from authenticated inputs."""
    token = _result(inputs, memory_pass)
    provider, software, owner, image, addon = _resolve(inputs, memory_pass)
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
            'R12 invocation scope differs')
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
            'R12 placement differs')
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
            == image.expected_config_digest, 'R12 worker image differs')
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


def _memory_bounds(data, duration):
    """Check elapsed time on both owner clocks without comparing their absolute readings."""
    bounds, capture = data['capture_bounds'], data['clock_capture']
    start, end = (integer(bounds['monotonic_'+key+'_ns']) for key in ('start', 'end'))
    before, after = (integer(capture[key]) for key in ('before_ns', 'after_ns'))
    require(start > 0 and before > 0 and integer(bounds['wall_start_ns']) > 0
            and integer(bounds['wall_end_ns']) > 0,
            'R12 capture bounds differ')
    # Match the one-second allowance for phase setup and MONOTONIC vs RAW clock rate.
    require(min(end-start, after-before) >= (duration-1)*10**9, 'R12 memory duration differs')
    return start, end


class _Membership:
    """Consume each list and watch in order and tie its owner stamps to that exact command."""

    def __init__(self, run):
        self.run = run
        self.receipt = run.inputs.document(memory_membership.ROLE)
        require(self.receipt['kind'] == memory_membership.CURRENT_KIND
                and self.receipt['errors'] == [], 'R12 current API membership required')
        self.commands = self.receipt['commands']
        self.end = 0

    def command(self, rows, key, *args, **kwargs):
        """Match a membership command to its ordinal and ordered owner timestamps."""
        raw = self.run.kube(*args, **kwargs)
        pin = rows[key]
        require(pin['receipt'] == f'command-{self.run.serial:04d}'
                and self.end <= integer(pin['before_ns']) < integer(pin['after_ns']),
                'R12 API membership sequence differs')
        self.end = pin['after_ns']
        return raw

    def snapshot(self, phase):
        """Check both list routes before consuming their resource versions."""
        rows = self.receipt['lists'][phase]
        for resource in memory_membership.RESOURCES:
            self.command(rows, resource, 'get', '--raw',
                         memory_membership.route(self.run.directory.name, resource))

    def watch(self, phase, *, reserve=0):
        """Read the exact historical watch from each preceding list version."""
        del reserve  # Only the live collector needs to reserve execution time.
        rows = self.receipt['watches'][phase]
        for resource in memory_membership.RESOURCES:
            version = self.receipt['lists'][phase][resource]['version']
            self.command(rows, resource, 'get', '--raw',
                         memory_membership.route(self.run.directory.name, resource, version))

    def finish(self):
        """Verify membership through deletion, including both loaded watches."""
        self.watch('loaded')
        self.run.save(memory_membership.ROLE, canonical_json(self.receipt))
        memory_membership._verify(self.run.inputs.read, self.run.inputs.result, self.receipt)

class _StoredRun(runtime._Run):
    """Drive the same validator with bounded saved responses and compare every emitted byte."""

    def __init__(self, inputs, *, memory_pass=False):
        super().__init__(**_workload(inputs, memory_pass), memory=memory_pass)
        self.inputs = inputs
        self.writes = []
        self.running_peak = 0
        self.submission = None if self.memory else inputs.document('submission.json')
        if self.memory:
            self.membership = _Membership(self)
            self.last_phase_end = 0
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

    def memory_samples(self, phase):
        """Decode every attempt, including early reads without a complete PodMetrics list."""
        self.node_identities()
        self.membership.snapshot(phase)
        data = self.inputs.document(phase+'.json')
        worker = self.inputs.result['placements'][0]['runtime_node']
        names = set(self.pod_uids) if phase == 'loaded' else set()
        bounds = data['capture_bounds']
        duration, max_attempts = self.memory_sample_contract(phase)
        last, phase_end = _memory_bounds(data, duration)
        require(last > self.last_phase_end, 'R12 memory phase order differs')
        self.last_phase_end = phase_end
        pause = memory_clock.SAMPLE_PAUSE_SECONDS[phase]*10**9
        observations, labels = [], {}

        def measure(key, command, *args, **kwargs):
            nonlocal retries
            if key == 'node' and key in labels:
                retries += 1
            raw = command(*args, **kwargs)
            labels[key] = f'command-{self.serial:04d}'
            return raw

        for attempt in range(1, max_attempts+1):
            end = self.ledger.index(b'\n', self.offset)
            if analysis.decode(self.ledger[self.offset:end])['argv'] == (
                    memory_clock.KUBE+['get', 'nodes', '-o', 'json']):
                break
            if names:
                require(self.serial+runtime.LOADED_ATTEMPT_COMMANDS <=
                        self.native_command_limit-runtime.LOADED_COMMAND_RESERVE,
                        'R12 memory cleanup reserve exceeded')
                self.memory_sample_checkpoint()
            labels.clear()
            retries = 0
            row = self.memory_attempt(names, worker, measure)
            # Even an attempt without complete PodMetrics consumes the wait before the next.
            prior = observations[-1]['attempt'] if observations else 1
            earliest = last+(attempt-prior)*pause
            require(earliest < phase_end, 'R12 memory attempt spacing exceeds phase')
            if row is not None:
                saved = data['observations'][len(observations)]
                before = integer(saved['capture_before']['monotonic_ns'])
                require(before >= earliest, 'R12 memory attempt spacing differs')
                pins = saved['raw_commands']
                require({k: v['receipt'] for k, v in pins.items()} == labels,
                        'R12 sample source ordinal differs')
                for fence in ('capture_before', 'capture_after'):
                    stamp = saved[fence]
                    require(integer(stamp['wall_ns']) > 0 and integer(stamp['monotonic_ns']) > last,
                            'R12 sample diagnostics differ')
                    last = stamp['monotonic_ns']
                    row[fence] = stamp
                require(last-before >= retries*runtime.NODE_METRICS_RETRY_SECONDS*10**9,
                        'R12 memory Node retry exceeds capture')
                row.update(raw_commands=pins, attempt=attempt)
                observations.append(row)
            if names:
                self.memory_sample_checkpoint()
        require(last < phase_end, 'R12 phase diagnostics differ')
        stop = {}
        self.check_samples(observations, names, stop)
        role = f'{phase}-clock-node-{self.worker.vm_id}.json'
        observer = self.inputs.document(role)
        require(observer['argv'] == clock.observer_argv(self.deployment, self.worker)
                and observer['stderr_encoding'] == 'base64', 'R12 memory observer command differs')
        self.save(role, self.inputs.read(role))
        self.save_samples(phase, bounds, data['clock_capture'], observations, stop=stop)
        self.node_identities()

    def verify(self):
        """Check startup completion or paired memory bindings and the entire cleanup ledger."""
        if self.dense_400:
            self.native_byte_limit = runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES
        self.record_protocol(self.inputs.result['resolved_inputs'])
        self.node_identities()
        self.pre_pull()
        self.snapshot('baseline')
        self.execute()
        self.node_identities()
        if self.memory:
            self.membership.snapshot('final')
        self.cleanup(require_delete=True)
        if self.memory:
            self.membership.finish()
        elif self.count in startup_clock.DENSITIES:
            self.save(startup_clock.ROLE, canonical_json(self.inputs.document(startup_clock.ROLE)))
        require(self.writes == ['create', 'delete'] and not self.stamps
                and self.offset == len(self.ledger), 'R12 incomplete ledger or clock replay')
        require(self.count == len(self.pod_uids) == len(self.cri)
                and set(self.cri) == set(self.pod_uids.values()), 'R12 membership differs')
        if self.memory:
            require(self.started == self.count and not self.completed,
                    'R12 application hold differs')
        else:
            require(self.completed == self.count and set(self.cri) == set(self.startup_logs),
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


def memory(directory):
    """Verify one stock ten-Pod result. Clock reports remain separate and provisional."""
    result = {'kind': 'R12MemoryReplayV1', 'status': 'held', 'holds': [], 'phases': {},
              'continuous_coverage': False, 'scientific_qualified': False}
    try:
        inputs = dense_memory_replay.Inputs(directory)
        run = _StoredRun(inputs, memory_pass=True)
        run.verify()
        for phase in memory_clock.PHASES:
            report = memory_clock.phase_report(phase)
            result['phases'][phase] = report
            memory_clock._replay_phase(inputs.read, inputs.result, phase, report)
            result['holds'].extend(report['holds'])
        result.update(run_id=inputs.result['run_id'], arm=run.arm, started=run.started,
                      native_commands=run.serial)
        if not result['holds']:
            result['status'] = 'discrete_samples_verified'
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            OverflowError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
