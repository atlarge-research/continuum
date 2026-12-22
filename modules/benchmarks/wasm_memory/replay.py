"""Authenticate R12 inputs and replay captured commands without contacting owners or guests."""

# Reuse the bounded reader and original workload validators.
# pylint: disable=protected-access
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace
from uuid import UUID

from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration.image_requirements import verified_image_ref
from input.configuration.resolved_lock import replay_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis, result_bundle
from modules.benchmarks.analysis import integer, require
from modules.benchmarks.empty import clock
from modules.benchmarks.wasm_memory import (
    memory_clock, memory_membership, metrics_producer, runtime, startup_clock,
)
from modules.software.kube_kata import metrics
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr

_PRODUCER_FILE = re.compile(r'producer-command-([0-9]{4})\.(?:stdin|stdout|stderr)\Z')
_PRODUCER_METADATA = frozenset((*metrics_producer.ROLES, metrics_producer.DENSE_ROLE))
_MAX_ARTIFACTS = 2048
_MAX_400_ARTIFACTS = 6144
_TOTAL_CAP = runtime.DENSE_MEMORY_BYTE_LIMIT+metrics_producer.DENSE_BYTE_LIMIT+8*1024*1024
_PORTABLE_PATHS = {'experiment.lock': 'experiment_lock.json',
                   'infrastructure.invocation': 'invocation.json',
                   'infrastructure.guest_known_hosts': 'guest_known_hosts'}


class Inputs:
    """Verify an exact portable manifest, then rehash each consumed bounded input."""

    def __init__(self, directory, *, allow_400=True, allow_private_400=False):
        self.directory = Path(directory).absolute()
        fd = result_bundle._open_root(self.directory)
        try:
            declared = result_bundle._read_manifest(fd, self.directory, max_bytes=2*1024*1024
                                                     if allow_400 else 1024*1024)
            self.count = analysis.integer(declared['resolved_inputs'].get('pods'))
            self.dense_400 = self.count == 400
            self.private_400 = self.dense_400 and allow_private_400
            analysis.require(allow_400 or not self.dense_400,
                             'R12 private replay is limited to 100 Pods')
            if not self.dense_400 and allow_400:
                declared = result_bundle._read_manifest(fd, self.directory, max_bytes=1024*1024)
            artifacts = declared['artifacts']
            sizes = {role: analysis.integer(row['size']) for role, row in artifacts.items()}
            role_limit = _MAX_400_ARTIFACTS if self.dense_400 else _MAX_ARTIFACTS
            stream_limit = (runtime.DENSE_400_LIST_LIMIT if self.dense_400 else
                            metrics_producer.DENSE_PREFIX_LIMIT+4097)
            total_cap = runtime.DENSE_400_PORTABLE_LIMIT if self.dense_400 else _TOTAL_CAP
            producer = {role: size for role, size in sizes.items() if self.private_400
                        and (role in _PRODUCER_METADATA or _PRODUCER_FILE.fullmatch(role))}
            analysis.require(0 < len(sizes) <= role_limit
                             and all(0 <= size <= stream_limit for role, size in sizes.items()
                                     if role not in producer)
                             and sum(sizes.values())-sum(producer.values()) <= total_cap,
                             'R12 dense portable artifact bound differs')
            if producer:
                private_cap = metrics_producer.DENSE_400_BYTE_LIMIT
                analysis.require(sum(producer.values()) <= private_cap and all(
                    0 <= size <= (metrics_producer.DENSE_400_PREFIX_LIMIT+4097
                                   if role.endswith('.stdout') else runtime.NATIVE_STREAM_LIMIT)
                    for role, size in producer.items()),
                    'R12 400-Pod producer artifact bound differs')
                total_cap += private_cap
            self.result = declared
            self.remaining = total_cap
            self.cache = {}
            self.private_scope = _resolve(self, memory_pass=True) if self.private_400 else None
            self.wide_producer_roles = (_private_400_wide_roles(
                self, producer, 2) if self.private_400 else set())
            result_bundle._validate_receipt(fd, declared)
        finally:
            os.close(fd)

    def read(self, role, cap=runtime.NATIVE_STREAM_LIMIT):
        """Read only an explicitly bound portable role under the selected local cap."""
        pin = self.result['artifacts'][role]
        path = _PORTABLE_PATHS.get(role, 'benchmark/'+role)
        analysis.require(pin['path'] == path and pin['size'] <= cap,
                         'R12 dense artifact path or bound differs')
        if role not in self.cache:
            self.cache[role] = analysis.read_input(self.directory, {'path': path,
                'bytes': pin['size'], 'sha256': pin['sha256'][7:]}, self.remaining, cap)
            self.remaining -= len(self.cache[role])
        return self.cache[role]

    def document(self, role, cap=runtime.NATIVE_STREAM_LIMIT):
        """Decode one authenticated structured artifact."""
        return analysis.decode(self.read(role, cap))

    def native(self, ledger, label, guest, argv, *, payload=None, cap=runtime.NATIVE_STREAM_LIMIT):
        """Verify the exact command route, status, and original request/response."""
        row = ledger[label]
        analysis.require(row['argv'] == list(argv) and analysis.integer(row['vm_id']) == guest.vm_id
                         and analysis.integer(row['returncode']) == 0,
                         'R12 dense native command differs')
        error = self.read(label+'.stderr')
        analysis.require(not error or (argv[0] == memory_clock.KUBE[0] and
                         accept_kubectl_trace_stderr(error)), 'R12 dense native stderr differs')
        if payload is not None:
            analysis.require(self.read(label+'.stdin') == payload, 'R12 dense native input differs')
        return self.read(label+'.stdout', cap)


def producer_ledger(inputs):
    """Read the bounded, sequential command records for a private capture."""
    lines = inputs.read('producer-commands.jsonl').splitlines()
    require(0 < len(lines) <= metrics_producer.COMMAND_LIMIT,
            'R12 producer command count differs')
    ledger = {}
    for number, line in enumerate(lines, 1):
        key = f'producer-command-{number:04d}'
        row = analysis.decode(line)
        require(row['receipt'] == key, 'R12 producer command ledger differs')
        ledger[key] = row
    return ledger


def _producer_roles(inputs, worker_id):
    """Separate producer artifacts without requiring a held capture to have both reads."""
    artifacts = inputs.result['artifacts']
    summary = inputs.document(metrics_producer.DENSE_ROLE, metrics_producer.DENSE_RESERVE)
    if inputs.count != 10 and summary['capture_status'] == 'held':
        # The producer may fail before its first ledger entry or between stream writes.
        prefix = (metrics_producer.DENSE_400_PREFIX_LIMIT if inputs.dense_400
                  else metrics_producer.DENSE_PREFIX_LIMIT)
        require(summary['kind'] == 'R12DenseMetricsProducerSelectionV1'
                and summary['prefix_limit'] == prefix
                and isinstance(summary['errors'], list) and summary['errors']
                and all(summary[field] is False for field in ('http_attribution_qualified',
                        'producer_clock_qualified', 'scientific_qualified')),
                'R12 invalid dense producer hold')
        roles = {role for role in artifacts if role in _PRODUCER_METADATA
                 or ((match := _PRODUCER_FILE.fullmatch(role))
                     and 1 <= int(match[1]) <= metrics_producer.COMMAND_LIMIT)}
    else:
        if inputs.count == 10:
            require(summary['kind'] == 'R12MetricsProducerSelectionV1',
                    'R12 ten-Pod producer capture differs')
        else:
            require(summary['capture_status'] == 'captured', 'R12 producer capture status differs')
        roles = set(metrics_producer.ROLES)
        mounted = 0
        for label, row in producer_ledger(inputs).items():
            roles.update((label+'.stdout', label+'.stderr'))
            if row['argv'] == list(metrics_producer.PREFIX_COMMAND):
                require(integer(row['vm_id']) == worker_id, 'R12 private prefix outside worker')
                roles.add(label+'.stdin')
                mounted += 1
        require(mounted == 2, 'R12 producer prefix count differs')
    limit = {10: metrics_producer.BYTE_LIMIT, 100: metrics_producer.DENSE_BYTE_LIMIT,
             400: metrics_producer.DENSE_400_BYTE_LIMIT}[inputs.count]
    require(all(artifacts[k]['path'] == 'benchmark/'+k for k in roles)
            and sum(artifacts[k]['size'] for k in roles) <= limit,
            'R12 producer role differs')
    return roles


def _private_400_wide_roles(inputs, producer, worker_id):
    """Bind the wider streams to the sealed lock and mounted worker command before hashing."""
    paths = inputs.result['artifacts']
    analysis.require(all(paths[role]['path'] == 'benchmark/'+role for role in producer),
                     '400-Pod producer artifact path differs')
    wide = {role for role, size in producer.items() if size > runtime.NATIVE_STREAM_LIMIT}
    if wide:
        mounted = {key+'.stdout' for key, row in producer_ledger(inputs).items()
                   if row['argv'] == list(metrics_producer.PREFIX_COMMAND)
                   and integer(row['vm_id']) == worker_id}
        require(len(wide) <= 2 and wide <= mounted,
                '400-Pod large producer artifact is outside the scoped prefix roles')
    return wide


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
    options = experiment.benchmark.config
    selected = {name: options[name] for name in runtime.OPTIONS}
    require(integer(selected['pods']) == inputs.count
            and selected['pass'] == ('memory' if memory_pass else 'startup')
            and canonical_json(selected) == canonical_json(inputs.result['resolved_inputs']),
            'R12 options differ')
    option = software.config['resource_metrics']
    producer = metrics.capture_path(option) is not None
    if not producer:
        require(option == {'kubelet_insecure_tls': True}, 'R12 stock metrics differ')
    require(inputs.private_400 == (producer and inputs.count == 400)
            and (inputs.count == 10 or software.config['pod_capacity'] ==
                 {'max_pods': 500, 'node_cidr_prefix': 22}), 'R12 capacity/metrics differ')
    addon = next(('software.module:'+row.id for row in experiment.software
                  if row.descriptor.name == 'wasm_runtime'), None)
    phase, = (row for row in plan.phases if row.phase == 'software')
    image = declarations['worker']
    return provider, phase.images, owner, image, addon, producer


def _result(inputs, memory_pass, producer):
    """Require the original control counts, full role set and both successful cleanups."""
    result = inputs.result
    count = inputs.count
    counts = {'applications.requested': count, 'applications.completed': count,
              'runtime.bound_sandboxes': count}
    if memory_pass:
        roles = runtime.MEMORY_ROLES_BY_COUNT[count]
        if producer:
            extra = metrics_producer.ROLES if count == 10 else (metrics_producer.DENSE_ROLE,)
            roles = (*roles, *extra)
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
            and canonical_json(result['deployment_teardown']) == canonical_json(
                {**succeeded, 'requested': True})
            and canonical_json(result['counts']) == canonical_json(counts)
            and result['metrics'] == {'runtime.bound_sandboxes': float(count)},
            'R12 results or cleanup differ')
    identifier = UUID(result['run_id'])
    require(str(identifier) == result['run_id'], 'R12 invocation ID differs')
    return identifier.hex


def _workload(inputs, memory_pass=False, *, ten_producer=False):
    """Reconstruct the owner request, guest names and pinned image from authenticated inputs."""
    provider, software, owner, image, addon, producer = (
        inputs.private_scope or _resolve(inputs, memory_pass))
    require(ten_producer == (inputs.count == 10 and producer),
            'R12 ten-Pod private producer scope differs')
    token = _result(inputs, memory_pass, producer)
    invocation = inputs.document('infrastructure.invocation', 16*1024)
    port = provider.get('registry_port', 5000)
    namespace = provider.get('registry_namespace')
    trust = inputs.read('infrastructure.guest_known_hosts', 16*1024)
    controller_ip, worker_ip = analysis.local_cloud_ips(provider, invocation, trust, 2)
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
            'dense_producer': producer and inputs.count != 10,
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

    def __init__(self, inputs, *, memory_pass=False, ten_producer=False):
        scope = _workload(inputs, memory_pass, ten_producer=ten_producer)
        super().__init__(**scope, memory=memory_pass)
        self.producer = ten_producer or self.dense_producer
        if self.dense_400:
            self.deadline = time.monotonic()+runtime.DENSE_400_EXECUTION_SECONDS
        self.inputs = inputs
        self.writes = []
        self.running_peak = 0
        self.submission = None if self.memory else inputs.document('submission.json')
        if self.memory and not self.dense_memory:
            self.membership = _Membership(self)
        self.last_phase_end = 0
        self.warmup_wait = 0
        self.readiness_wait = 0
        self.cleanup_wait = 0
        # Earlier WAMR and runc controls lack both the warmup and the cleanup inventory.
        # Replaying the entire ledger and cleanup.json must corroborate both choices.
        self.legacy_hundred = (self.dense_memory and self.count == 100
                               and self.arm in runtime.DENSE_ARMS
                               and 'native_absence' not in inputs.document('cleanup.json'))
        self.stamps = [] if self.memory else _owner_stamps(inputs, self.arm)
        self.ledger = inputs.read('commands.jsonl', runtime.DENSE_400_LEDGER_LIMIT
                                  if self.dense_400 else runtime.NATIVE_STREAM_LIMIT)
        self.offset = 0

    def _pause(self, seconds):
        """Check mandatory waits without sleeping during replay."""
        if self.worker_metrics_warmup and not self.last_phase_end:
            # A clipped wait can only be the last one before a timeout.
            self.warmup_wait += runtime.WORKER_METRICS_POLL_SECONDS
            require(self.warmup_wait < runtime.WORKER_METRICS_WARMUP_SECONDS,
                    'R12 worker metrics warmup waits exhaust the deadline')
        if self.dense_memory and self.writes == ['create']:
            self.readiness_wait += seconds

    @property
    def worker_metrics_warmup(self):
        return not self.legacy_hundred and super().worker_metrics_warmup

    @property
    def paced_dense_cleanup(self):
        return not self.legacy_hundred and super().paced_dense_cleanup

    def _wait_cleanup(self, delay):
        """A clipped last wait cannot precede another successful poll."""
        if self.paced_dense_cleanup or self.legacy_hundred:
            self.cleanup_wait += delay
            limit = (runtime.ADDON_400_CLEANUP_SECONDS if self.dense_400
                     else runtime.CLEANUP_SECONDS)
            require(self.cleanup_wait < limit, 'R12 cleanup waits exhaust the deadline')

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

    def memory_sample_contract(self, phase):
        """Retain the original stock windows and the first private runc/Python pilot."""
        if phase == 'loaded' and self.legacy_hundred and not self.dense_producer:
            return memory_clock.STANDARD_LOADED
        prior_stock = (self.dense_memory and not self.dense_producer
                       and (self.count == 400 or self.dense_with_warmup))
        prior_runc = self.legacy_hundred and self.arm == 'runc-python'
        if self.memory and phase == 'loaded' and (self.count == 10 or prior_stock or prior_runc):
            data = self.memory_phase(phase)
            contract = (integer(data['requested_duration_seconds']), integer(data['max_attempts']))
            if contract == memory_clock.STANDARD_LOADED:
                return memory_clock.STANDARD_LOADED
        return super().memory_sample_contract(phase)

    def memory_input(self, role):
        """Read only the dense list roles at their larger live caps."""
        if role == 'commands.jsonl':
            return self.ledger
        if self.dense_400 and role in ('loaded.json', 'running.json'):
            return self.inputs.read(role, runtime.DENSE_400_LIST_LIMIT)
        return self.inputs.read(role)

    def memory_phase(self, phase):
        """Read only the two phase summaries."""
        return analysis.decode(self.memory_input(phase+'.json'))

    def check_phase_order(self, phase, data, start):
        """Check owner identity and time between the end of idle and the loaded phase."""
        require(start > self.last_phase_end, 'R12 memory phase order differs')
        if phase != 'loaded':
            return
        baseline = self.inputs.document('baseline.json')
        raw_gap = (integer(data['clock_capture']['before_ns'])
                   - integer(baseline['clock_capture']['after_ns']))
        boot = data['capture_bounds']['owner_boot_id']
        require(baseline['capture_bounds']['owner_boot_id'] == boot
                and raw_gap > 0, 'R12 memory owner clock changed')
        if self.dense_memory:
            # The two clocks have independent epochs. Allow one second of rate difference.
            require(self.readiness_wait*10**9 < start-self.last_phase_end
                    and (self.readiness_wait-1)*10**9 <= raw_gap,
                    'R12 readiness waits exceed the owner phase gap')

    def memory_samples(self, phase):
        """Decode every attempt, including early reads without a complete PodMetrics list."""
        self.node_identities()
        previous_limit = self.native_byte_limit
        self.limit_memory_samples()
        if self.membership is not None:
            self.membership.snapshot(phase)
        data = self.memory_phase(phase)
        stop = {}
        worker = self.inputs.result['placements'][0]['runtime_node']
        names = set(self.pod_uids) if phase == 'loaded' else set()
        contract = self.memory_sample_contract(phase)
        last, phase_end = _memory_bounds(data, contract[0])
        self.check_phase_order(phase, data, last)
        self.last_phase_end = phase_end
        # The live deadline starts just before the saved start. Closing can finish later.
        deadline = last+contract[0]*10**9
        pause = memory_clock.SAMPLE_PAUSE_SECONDS[contract]*10**9
        observations, labels = [], {}

        def measure(key, command, *args, **kwargs):
            nonlocal node_wait
            if key == 'node' and key in labels:
                node_wait += runtime.NODE_METRICS_RETRY_SECONDS
            raw = command(*args, **kwargs)
            labels[key] = f'command-{self.serial:04d}'
            return raw

        for attempt in range(1, contract[1]+1):
            end = self.ledger.index(b'\n', self.offset)
            closing = analysis.decode(self.ledger[self.offset:end])['argv'] == (
                memory_clock.KUBE+['get', 'nodes', '-o', 'json'])
            if closing and 'sample_stop_reason' not in data:
                break
            # Even an attempt without complete PodMetrics consumes the wait before the next.
            prior = observations[-1]['attempt'] if observations else 1
            earliest = last+(attempt-prior)*pause
            require(earliest <= deadline-runtime.MEMORY_MIN_REMAINING_SECONDS*10**9,
                    'R12 memory attempt spacing exceeds phase')
            if closing:
                # The collector checks time before it can record a reserve stop.
                reason = self.loaded_reserve()
                require(names and self.dense_memory and self.arm in runtime.DENSE_ARMS
                        and reason and data['sample_stop_reason'] == reason,
                        'R12 unexpected memory reserve stop')
                stop['sample_stop_reason'] = reason
                break
            if names:
                require(self.loaded_reserve() is None, 'R12 memory cleanup reserve exceeded')
                self.memory_sample_checkpoint()
            labels.clear()
            node_wait = 0
            row = self.memory_attempt(names, worker, measure)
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
                require(node_wait < runtime.MEMORY_ATTEMPT_SECONDS
                        and before+node_wait*10**9 < deadline
                        and last-before >= node_wait*10**9,
                        'R12 memory Node retry or read exceeds capture or deadline')
                if names:
                    # One more live checkpoint must start before both deadlines.
                    require(last < min(deadline, before+runtime.MEMORY_ATTEMPT_SECONDS*10**9),
                            'R12 loaded checkpoint exceeds capture deadline')
                row.update(raw_commands=pins, attempt=attempt)
                observations.append(row)
            if names:
                self.memory_sample_checkpoint()
        require(last < phase_end, 'R12 phase diagnostics differ')
        self.check_samples(observations, names, stop)
        role = f'{phase}-clock-node-{self.worker.vm_id}.json'
        observer = self.inputs.document(role)
        require(observer['argv'] == clock.observer_argv(self.deployment, self.worker)
                and observer['stderr_encoding'] == 'base64', 'R12 memory observer command differs')
        self.save(role, self.inputs.read(role))
        self.save_samples(phase, data['capture_bounds'], data['clock_capture'], observations,
                          stop=stop)
        self.native_byte_limit = previous_limit
        self.node_identities()

    def verify(self):
        """Check startup completion or paired memory bindings and the entire cleanup ledger."""
        if self.dense_400:
            self.native_byte_limit = runtime.DENSE_400_NATIVE_LIMIT-runtime.DENSE_400_CLEANUP_BYTES
        elif self.dense_memory:
            self.native_byte_limit = (runtime.DENSE_MEMORY_BYTE_LIMIT
                                      - runtime.DENSE_MEMORY_CLEANUP_RESERVE)
        self.record_protocol(self.inputs.result['resolved_inputs'])
        self.node_identities()
        self.pre_pull()
        if self.dense_memory:
            self.dense_idle_empty = self.dense_memory_empty()
        self.snapshot('baseline')
        self.execute()
        nodes = self.node_identities()
        if self.membership is not None:
            self.membership.snapshot('final')
        self.cleanup(require_delete=True)
        if self.membership is not None:
            self.membership.finish()
        elif not self.memory and self.count in startup_clock.DENSITIES:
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
        producer = _producer_roles(self.inputs, self.worker.vm_id) if self.producer else set()
        require(set(self.inputs.result['artifacts']) == set(self.artifacts) | producer | {
            'experiment.lock', 'infrastructure.invocation', 'infrastructure.guest_known_hosts'},
            'R12 unexpected or missing evidence')
        _worker_stamps(self.inputs, self.startup_400_timings)
        return nodes

    def bounds(self):
        """Only native-verified, exact initial worker frames enter the causal calculation."""
        starts = {uid: self._read(self.artifacts[uid+'.started.application.cri']
                                  if self.count == 10 else self.dense_starts[uid]['file'])
                  for uid in self.cri}
        return startup_clock.bounds(self, self.inputs.document(startup_clock.ROLE),
                                    self.submission, starts)


def startup_inputs(directory):
    """Return checked inputs, the final Node list and the report. Withhold both on any hold."""
    result = {'kind': 'R12StartupReplayV1', 'status': 'held', 'holds': [],
              'continuous_coverage': False, 'scientific_qualified': False,
              'startup_interval_ns': None}
    try:
        inputs = Inputs(directory)
        run = _StoredRun(inputs)
        nodes = run.verify()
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
        return None, None, result
    return inputs, nodes, result


def startup(directory):
    """Recheck a portable startup result and qualify timing independently where collected."""
    return startup_inputs(directory)[2]


def _stock_phases(run, result):
    """Preserve each completed phase and any holds if a later check fails."""
    for phase in memory_clock.PHASES:
        report = memory_clock.phase_report(phase)
        result['phases'][phase] = report
        memory_clock._replay_phase(run.memory_input, run.inputs.result, phase, report,
                                   command_limit=run.native_command_limit)
        result['holds'].extend(report['holds'])


def memory(directory):
    """Verify one stock memory result. Clock reports remain separate and provisional."""
    result = {'kind': 'R12MemoryReplayV1', 'status': 'held', 'holds': [], 'phases': {},
              'continuous_coverage': False, 'scientific_qualified': False}
    try:
        inputs = Inputs(directory)
        arm = inputs.result['resolved_inputs']['arm']
        stock = arm in runtime.WARMUP_MEMORY_ARMS and inputs.count in runtime.memory_densities(arm)
        require(inputs.count == 10 or stock, 'R12 stock memory replay scope differs')
        run = _StoredRun(inputs, memory_pass=True)
        require(not run.dense_producer, 'R12 private producer is outside stock sampling')
        run.verify()
        _stock_phases(run, result)
        result.update(run_id=inputs.result['run_id'], arm=run.arm, started=run.started,
                      native_commands=run.serial)
        if not result['holds']:
            result['status'] = 'discrete_samples_verified'
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            OverflowError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
