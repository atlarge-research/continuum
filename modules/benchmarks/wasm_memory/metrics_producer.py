"""Bound acquisition of opted-in Metrics Server selection receipts."""

# Exact native integer fields exclude JSON booleans.
# pylint: disable=unidiomatic-typecheck
from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import time

import yaml

from input.configuration.image_requirements import verified_image_ref
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.empty.clock import owner_boot
from modules.benchmarks.image_classification.runtime import _hostname, _uid
from modules.software.kube_kata import metrics

ROLES = ('producer-commands.jsonl', 'producer-selection.json')
COMMAND_LIMIT = 16
BYTE_LIMIT = 6 * 1024 * 1024
PREFIX_LIMIT = 1900000
DENSE_PREFIX_LIMIT = 4 * 1024 * 1024
DENSE_BYTE_LIMIT = 12 * 1024 * 1024
DENSE_400_PREFIX_LIMIT = 16 * 1024 * 1024
DENSE_400_BYTE_LIMIT = 40 * 1024 * 1024
DENSE_RESERVE = 64 * 1024
DENSE_ROLE = 'producer-selection.json'
DENSE_OPTION = 'r12_dense_selection_capture'
CAPTURE_SECONDS = 20
_MOUNT_PREFIX = '/var/lib/kubelet/pods/'
_MOUNT_SUFFIX = '/volumes/kubernetes.io~empty-dir/tmp-dir'

# Execute a fixed read on the attested producer guest. Frame the original bytes
# after one JSON header so the normal stream receipt contains exactly one copy.
READ_PREFIX = r'''
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time

request = json.load(sys.stdin)
proc = Path('/proc') / str(request['pid'])
boot = Path('/proc/sys/kernel/random/boot_id')
container_tmp = proc / 'root/tmp'
source = Path(request['mount'])

def require(condition, reason):
    if not condition:
        raise ValueError(reason)

def ticks():
    data = (proc / 'stat').read_bytes()
    return int(data[data.rindex(b')')+2:].split()[19])

def identify(info):
    return info.st_dev, info.st_ino

def file_identity(info):
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 1000
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
            'unexpected producer file permissions or type')
    return identify(info)

def writer_fd(identity):
    descriptors = list((proc / 'fd').iterdir())
    require(len(descriptors) <= 1024, 'producer descriptor read bound exceeded')
    writers = []
    for descriptor in descriptors:
        try:
            if identify(descriptor.stat()) != identity:
                continue
            info = (proc / 'fdinfo' / descriptor.name).read_text().splitlines()
            flags, = (int(line.split()[1], 8) for line in info if line.startswith('flags:'))
            if flags & os.O_ACCMODE in (os.O_WRONLY, os.O_RDWR):
                writers.append(int(descriptor.name))
        except FileNotFoundError:
            continue
    require(len(writers) == 1, 'private file has no unique live producer writer')
    return writers[0]

raw_start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
wall_start = time.time_ns()
require(boot.read_text().strip() == request['boot_id'], 'producer guest boot changed')
start = ticks()
directory = os.open(container_tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    mount = identify(os.fstat(directory))
    require(mount == identify(source.lstat()), 'CRI mount and process /tmp differ')
    descriptor = os.open(request['filename'], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                         dir_fd=directory)
    try:
        initial = os.fstat(descriptor)
        identity = file_identity(initial)
        writer = writer_fd(identity)
        size = initial.st_size
        require(0 < size <= request['limit'], 'producer prefix out of bounds')
        body = os.pread(descriptor, size, 0)
        end = os.fstat(descriptor)
        visible = os.stat(request['filename'], dir_fd=directory, follow_symlinks=False)
        require(len(body) == size and body.endswith(b'\n')
                and body == os.pread(descriptor, size, 0)
                and file_identity(end) == file_identity(visible) == identity
                and size <= end.st_size <= request['limit']
                and writer == writer_fd(identity), 'producer prefix or writer changed')
    finally:
        os.close(descriptor)
    require(mount == identify(container_tmp.stat()) == identify(source.lstat())
            and ticks() == start and boot.read_text().strip() == request['boot_id'],
            'producer mount, process or boot changed')
finally:
    os.close(directory)
wall_end = time.time_ns()
raw_end = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
header = {'boot_id': request['boot_id'], 'pid': request['pid'], 'start_ticks': start,
          'writer_fd': writer, 'device': identity[0], 'inode': identity[1],
          'prefix_bytes': size, 'size_after': end.st_size,
          'sha256': hashlib.sha256(body).hexdigest(), 'raw_ns': [raw_start, raw_end],
          'realtime_ns': [wall_start, wall_end]}
sys.stdout.buffer.write(json.dumps(header, sort_keys=True).encode('ascii') + b'\n' + body)
'''
PREFIX_COMMAND = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', READ_PREFIX)


def _require(condition, reason):
    if not condition:
        raise ValueError('Metrics producer: ' + reason)


@dataclass(frozen=True)
class Snapshot:
    """Verified live identity and referenced raw prefix."""

    identity: dict
    evidence: dict
    body: bytes


def decode_prefix(raw, boot, pid, *, limit=PREFIX_LIMIT):
    """Verify framing, exact bytes and the live guest clock/PID envelope."""
    header, delimiter, body = raw.partition(b'\n')
    _require(delimiter and 0 < len(header) <= 4096 and 0 < len(body) <= limit
             and body.endswith(b'\n'), 'incomplete producer prefix')
    frame = json.loads(header)
    _require(isinstance(frame, dict) and frame.get('boot_id') == boot and frame.get('pid') == pid
             and frame.get('prefix_bytes') == len(body)
             and frame.get('sha256') == hashlib.sha256(body).hexdigest()
             and all(type(frame.get(key)) is int and frame[key] > 0 for key in (
                 'pid', 'start_ticks', 'writer_fd', 'inode', 'device', 'size_after'))
             and len(body) <= frame['size_after'] <= limit, 'producer frame differs')
    for key in ('raw_ns', 'realtime_ns'):
        values = frame.get(key)
        _require(isinstance(values, list) and len(values) == 2
                 and all(type(value) is int and value > 0 for value in values),
                 'producer clock frame differs')
    _require(frame['raw_ns'][0] <= frame['raw_ns'][1], 'producer RAW clock regressed')
    return frame, body


def bind_image(experiment, plan, staged, forwards, *, capture_option='r12_selection_capture'):
    """Resolve the exact ordinary software registry mapping from the fresh execution."""
    software, = (row for row in experiment.software if row.descriptor.name == 'kube_kata')
    option = software.config['resource_metrics']
    if not option.get(capture_option):
        return None
    owner = 'software.module:' + software.id
    phase, = (row for row in plan.phases if row.phase == 'software')
    declaration, = (row for row in phase.images if row.owner == owner
                    and row.role == 'metrics-server')
    metrics.validate_pin(declaration.source_ref, declaration.expected_config_digest, option)
    image, = (row for row in staged if (owner, 'metrics-server') in row.bindings)
    reference = verified_image_ref(
        phase.images, {image.local_name: image.immutable_ref}, forwards.registry.guest_authority,
        owner, 'metrics-server', mapped_repository=forwards.registry.destination(declaration))
    _require((image.identity.manifest_digest, image.identity.config_digest, image.identity.platform)
             == (*metrics.image_identity(option, reference), 'linux/amd64'),
             'staged private image differs')
    return reference, option


def _private_mount(pod, inspected):
    container, = pod['spec']['containers']
    status, = pod['status']['containerStatuses']
    mount, = (row for row in container['volumeMounts'] if row['mountPath'] == '/tmp')
    volume, = (row for row in pod['spec']['volumes'] if row['name'] == 'tmp-dir')
    _require(not any(container.get(key) for key in ('command', 'envFrom'))
             and not any(pod['spec'].get(key) for key in ('initContainers', 'ephemeralContainers'))
             and mount == {'name': 'tmp-dir', 'mountPath': '/tmp'}
             and volume == {'name': 'tmp-dir', 'emptyDir': {}}
             and type(status['restartCount']) is int and status['restartCount'] == 0
             and 'running' in status['state'], 'private live Pod settings differ')
    uid = pod['metadata']['uid']
    _require(_uid(uid), 'invalid producer Pod UID')
    source = _MOUNT_PREFIX+uid+_MOUNT_SUFFIX
    native, = (row for row in inspected['status']['mounts'] if row['containerPath'] == '/tmp')
    _require(native['hostPath'] == source and native['readonly'] is False,
             'private CRI mount differs')
    return source


def inspect_producer(call, controller, worker, reference, option):
    """Bind the current producer through the shared Kubernetes and CRI readbacks."""
    def document(*arguments):
        return json.loads(call(controller, ('/usr/bin/kubectl', '--request-timeout=5s',
                                            *arguments)))

    deployment = document('-n', 'kube-system', 'get', 'deployment', 'metrics-server', '-o', 'json')
    capture_targets = {'capture_node': _hostname(worker)}
    if option.get('r04_selection_capture'):
        capture_targets.update(capture_node=_hostname(controller),
                               capture_second_node=_hostname(worker))
    path = metrics.capture_path(option)
    _leaf, config = metrics.image_identity(option, reference)
    expected = next(row for row in yaml.safe_load_all(metrics.render_manifest(
        metrics.MANIFEST.read_bytes(), reference, option, **capture_targets))
                    if row['kind'] == 'Deployment')
    metadata, spec = deployment['metadata'], deployment['spec']
    uid = metadata['uid']
    expected_pod = expected['spec']['template']['spec']
    # pylint: disable-next=protected-access
    matches = metrics._contains(spec['template']['spec'], expected_pod)
    _require(_uid(uid) and metadata['name'] == 'metrics-server'
             and metadata['namespace'] == 'kube-system' and spec.get('replicas', 1) == 1
             and matches,
             'private Deployment identity or spec differs')
    names = {_hostname(guest): guest for guest in (controller, worker)}
    observed = metrics.producer(
        document, lambda guest, argv: call(guest, argv).decode().splitlines(), names,
        uid=uid, pod_spec=expected_pod, reference=reference, config=config)
    _require(observed is not None, 'private producer Pod unavailable')
    pod, guest, inspected, replica = observed
    _require(_uid(replica), 'invalid producer ReplicaSet UID')
    source = _private_mount(pod, inspected)
    pid = inspected['info']['pid']
    _require(type(pid) is int and pid > 1, 'invalid live producer PID')
    return guest, {'deployment_uid': uid, 'replicaset_uid': replica,
                   'pod_uid': pod['metadata']['uid'], 'pod_name': pod['metadata']['name'],
                   'container_id': inspected['status']['id'], 'reference': reference,
                   'config_digest': config, 'vm_id': guest.vm_id,
                   'node': _hostname(guest), 'mount': source, 'path': path,
                   'pid': pid}


def read_mounted_prefix(call, guest, identity, node, *, limit=PREFIX_LIMIT):
    """Keep one owner- and guest-clock-bracketed read of the current writer inode."""
    pid = identity['pid']
    request = canonical_json({'boot_id': node['boot_id'], 'pid': pid, 'mount': identity['mount'],
                              'filename': PurePosixPath(identity['path']).name,
                              'limit': limit})
    owner = owner_boot()
    start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    raw = call(guest, PREFIX_COMMAND, payload=request)
    end = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    _require(owner_boot() == owner and end >= start, 'producer acquisition owner clock changed')
    frame, body = decode_prefix(raw, node['boot_id'], pid, limit=limit)
    native_keys = ('start_ticks', 'writer_fd', 'device', 'inode')
    bound = {**identity, **node, **{key: frame[key] for key in native_keys}}
    return Snapshot(bound, {'owner_boot_id': owner, 'owner_raw_ns': [start, end], **frame}, body)


def capture(run, reference, option, *, prefix_limit=PREFIX_LIMIT):
    """Capture one read-only prefix on the guest actually running Metrics Server."""
    deadline = min(run.deadline, time.monotonic()+CAPTURE_SECONDS)

    def call(guest, arguments, *, payload=None):
        remaining = deadline-time.monotonic()
        _require(remaining > 0, 'producer acquisition deadline expired')
        return run.command(guest, arguments, payload=payload, timeout=min(7, remaining),
                           producer=True)

    guest, identity = inspect_producer(call, run.controller, run.worker, reference, option)
    if option.get(metrics.R12_DENSE_400_OPTION):
        _require(guest == run.worker, 'private 400-Pod producer not assigned to the worker')
    snapshot = read_mounted_prefix(
        call, guest, identity, run.nodes[guest.vm_id], limit=prefix_limit)
    return Snapshot(snapshot.identity, {'command': f'producer-command-{run.producer_serial:04d}',
                                       **snapshot.evidence}, snapshot.body)


def verify_prefix_growth(before, after):
    """Prove growth across the two phases without interpreting storage selections."""
    _require(before.identity == after.identity, 'private producer identity changed')
    _require(len(after.body) > len(before.body) and after.body.startswith(before.body),
             'producer output did not preserve a growing prefix')


def reconcile(before, after):
    """Record the R12 capture result with the existing native schema."""
    verify_prefix_growth(before, after)
    return {'kind': 'R12MetricsProducerSelectionV1', 'producer': after.identity,
            'before': before.evidence, 'after': after.evidence,
            'http_attribution_qualified': False, 'producer_clock_qualified': False,
            'scientific_qualified': False}


class DenseCapture:
    """Keep dense producer acquisition separate from functional status."""

    def __init__(self, run, reference, option):
        self.run = run
        self.reference = reference
        self.option = option
        self.prefix_limit = (DENSE_400_PREFIX_LIMIT if option.get(metrics.R12_DENSE_400_OPTION)
                             else DENSE_PREFIX_LIMIT)
        self.snapshots = {}
        self.errors = []

    def _hold(self, stage, error):
        return {'stage': stage, 'type': type(error).__name__, 'detail': str(error)[:512],
                'commands_issued': self.run.producer_serial}

    def observe(self, stage):
        """Retain a read-only snapshot or a stage-specific hold."""
        try:
            self.snapshots[stage] = capture(self.run, self.reference, self.option,
                                            prefix_limit=self.prefix_limit)
        except Exception as error:  # Diagnostic failures must still leave guarded cleanup.
            self.errors.append(self._hold(stage, error))

    def receipt(self):
        """Emit a bounded status receipt even after producer stream exhaustion."""
        before, after = (self.snapshots.get(stage) for stage in ('before', 'after'))
        status = 'held'
        errors = list(self.errors)
        if before is not None and after is not None:
            try:
                verify_prefix_growth(before, after)
                _require(before.evidence['owner_boot_id'] == after.evidence['owner_boot_id']
                         and before.evidence['owner_raw_ns'][1]
                            <= after.evidence['owner_raw_ns'][0]
                         and before.evidence['raw_ns'][1] <= after.evidence['raw_ns'][0],
                         'dense producer acquisition clocks regressed')
                status = 'captured'
            except ValueError as error:
                errors.append(self._hold('reconcile', error))
        return {'kind': 'R12DenseMetricsProducerSelectionV1', 'capture_status': status,
                'snapshots': {name: {'producer': row.identity, 'frame': row.evidence}
                              for name, row in self.snapshots.items()}, 'errors': errors,
                'prefix_limit': self.prefix_limit,
                'http_attribution_qualified': False, 'producer_clock_qualified': False,
                'scientific_qualified': False}
