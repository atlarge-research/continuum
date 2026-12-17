"""Authenticate the bounded R12 dense native cohort and observed phase fences."""

# Reuse the maintained dispatcher validators with inert, evidence-only callbacks.
# pylint: disable=protected-access
import base64
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
import re
from types import SimpleNamespace

from input.configuration import resolved_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import result_bundle
from modules.benchmarks.image_classification.runtime import _delete_options
from modules.benchmarks.wasm_memory import memory_clock, memory_membership, metrics_producer, runtime
from modules.software.kube_kata import metrics
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.software.wasm_runtime.descriptor import resolve_options as resolve_wamr_options
from modules.benchmarks import analysis

_RECEIPT = re.compile(r'command-[0-9]{4}\Z')
_PRODUCER_FILE = re.compile(r'producer-command-[0-9]{4}\.(?:stdin|stdout|stderr)\Z')
_PRODUCER_METADATA = frozenset((*metrics_producer.ROLES, metrics_producer.DENSE_ROLE))
_DENSE_COMMAND = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', runtime.DENSE_NATIVE)
_SCOPE = {'arm': 'runc-python', 'pods': 100, 'pass': 'memory', 'sleep_time': 6000}
_FAILURES = (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError)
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
                    for role, size in producer.items()), 'R12 400-Pod producer artifact bound differs')
                total_cap += private_cap
            self.result = declared
            self.remaining = total_cap
            self.cache = {}
            self.private_scope = _scope(self) if self.private_400 else None
            self.wide_producer_roles = (_private_400_wide_roles(
                self, producer, self.private_scope[0]['worker']) if self.private_400 else set())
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


def _ledger(inputs):
    cap = runtime.DENSE_400_LEDGER_LIMIT if inputs.dense_400 else runtime.NATIVE_STREAM_LIMIT
    records = [analysis.decode(line) for line in inputs.read('commands.jsonl', cap).splitlines()]
    order = [row['receipt'] for row in records]
    command_limit = runtime.DENSE_400_COMMANDS if inputs.dense_400 else runtime.NATIVE_COMMAND_LIMIT
    analysis.require(0 < len(order) <= command_limit
                     and all(_RECEIPT.fullmatch(label) for label in order)
                     and order == sorted(set(order)), 'R12 dense native ledger order differs')
    return {row['receipt']: row for row in records}


def _check_result(result, scope):
    """Require exact completed counts and both successful cleanups."""
    count = scope['pods']
    counts = {'applications.requested': count, 'applications.started': count,
              'applications.completed': 0, 'runtime.bound_sandboxes': count}
    succeeded = {'status': 'succeeded', 'detail': None}
    analysis.require(result['procedure_id'] == 'wasm_memory'
                     and result['resolved_inputs'] == scope
                     and result['acceptance']['passed'] is True
                     and canonical_json(result['counts']) == canonical_json(counts)
                     and result['outcome'] == result['workload_cleanup'] == succeeded
                     and canonical_json(result['deployment_teardown']) == canonical_json(
                         {**succeeded, 'requested': True}),
                     'R12 exact dense functional result or cleanup differs')


def _scope(inputs):
    """Bind the selected controls, exact cohort and declared readiness images."""
    result = inputs.result
    require = analysis.require
    count = inputs.count
    arm = result['resolved_inputs']['arm']
    wamr = arm == 'crun-wamr'
    scope = {**_SCOPE, 'pods': count, 'arm': arm}
    require(arm in runtime.DENSE_ARMS and count in (100, 400), 'R12 dense arm or count differs')
    _check_result(result, scope)
    raw = inputs.read('experiment.lock')
    lock = analysis.decode(raw)
    payload = lock['payload']
    require(result['lock_sha256'] == 'sha256:'+analysis.sha(raw)
            and lock['kind'] == resolved_lock._KIND
            and analysis.integer(lock['schema_version']) == resolved_lock._VERSION
            and analysis.sha(canonical_json(payload)) == lock['payload_sha256'],
            'R12 dense portable lock differs')
    settings, plan = payload['settings'], payload['plan']
    provider = settings['provider']['config']
    run = settings['run']
    require(settings['provider']['name'] == 'qemu' and provider['guest_release'] == '22.04'
            and provider['cpu_pin'] is True and provider['delete_on_exit'] is True
            and not provider['netperf']
            and run['required_prior_phase'] is None and run['prepare_for_resume'] is False
            and run['targets'] == plan['targets'] == ['infrastructure', 'software', 'benchmark']
            and not settings['infrastructure']['network']['emulation'],
            'R12 dense fresh QEMU lock differs')
    cohort = settings['infrastructure']['resources']
    require(len(cohort) == 2 and all(row['tier'] == 'cloud' and
            (row['spec']['cores'], row['spec']['memory_gb'], row['spec']['cpu_quota'])
            == (8, 100, 1) for row in cohort), 'R12 dense guest cohort differs')
    roles = {row['tags']['role']: analysis.integer(row['vm_id']) for row in cohort}
    require(roles == {'controller': 1, 'worker': 2},
            'R12 dense controller/worker plan differs')
    modules = settings['software']['modules']
    software, = (row for row in modules if row['type'] == 'kube_kata')
    require(len(modules) == (2 if wamr else 1), 'R12 dense software cohort differs')
    runtime_owner = None
    if wamr:
        addon, = (row for row in modules if row['type'] == 'wasm_runtime')
        require(addon['resolved_vm_ids'] == sorted(roles.values())
                and set(addon['config']) == {'crun', 'libiwasm', 'libyajl'},
                'R12 dense WAMR addon scope differs')
        resolve_wamr_options(addon['config'], 'dense portable lock', 'software.config')
        runtime_owner = 'software.module:'+addon['id']
    config = software['config']
    selection = settings['benchmark']
    options = selection['config']
    vm_ids = sorted(roles.values())
    require(software['type'] == 'kube_kata'
            and (config['runtime'], config['runtime_filesystem'], config['kube_deployment'])
            == ('runc', 'overlayfs', 'pod')
            and config['kube_version'] == 'v1.27.0' and config['cache_worker'] is True
            and config['pod_capacity'] == {'max_pods': 500, 'node_cidr_prefix': 22}
            and selection['type'] == 'wasm_memory'
            and selection['resolved_vm_ids'] == software['resolved_vm_ids'] == vm_ids
            and {key: options[key] for key in scope} == scope,
            'R12 dense locked software or workload differs')
    option = metrics.resolve_option(config['resource_metrics'])
    pin = config['image_pins']['metrics-server']
    metrics.validate_pin(pin['source_ref'], pin['config_digest'], option)
    capture_count = metrics.r12_capture_pods(option)
    private = (capture_count == count and metrics.r12_capture_supported(arm, count))
    require((inputs.private_400 and private and count == 400) or
            (not inputs.private_400 and
             (metrics.capture_path(option) is None or (private and count == 100))),
            'R12 dense producer mode differs')
    worker, = (row for row in result['placements'] if row['role'] == 'worker')
    image, = (row for row in result['observed_images'] if row['role'] == 'worker')
    native_pin = options['image_pins']['worker']
    if wamr or count == 400:
        runtime.resolve_options(options, 'dense portable lock', 'benchmark.config')
    leaf = native_pin['source_ref'].partition('@')[2]
    require(worker['vm_id'] == image['vm_id'] == roles['worker']
            and worker['runtime_node'] == worker['guest_name'].replace('_', '')
            and (image['source_ref'], image['manifest_digest'], image['config_digest'])
            == (native_pin['source_ref'], leaf, native_pin['config_digest'])
            and image['staged_ref'].rpartition('@')[2] == leaf,
            'R12 dense worker placement or image differs')
    phase, = (row for row in plan['phases'] if row['phase'] == 'benchmark')
    require(phase['actions'] == [{
        'kind': 'module_invocation', 'owner_kind': 'benchmark', 'owner_type': 'wasm_memory',
        'owner_id': selection['id'], 'participant_capability': None, 'vm_ids': vm_ids}],
        'R12 dense benchmark action differs')
    require(phase['images'] == [{
        'owner': 'benchmark.stage:'+selection['id'], 'role': 'worker',
        'source_ref': native_pin['source_ref'], 'local_name': 'r12-wamr' if wamr else 'r12-python-control',
        'target_vm_ids': [roles['worker']], 'platform': 'wasi/wasm' if wamr else 'linux/amd64',
        'expected_config_digest': native_pin['config_digest']}],
        'R12 dense planned workload image differs')
    return roles, worker, image, provider['ip'], capture_count in (100, 400), runtime_owner


def _make_runtime(inputs, scope, proof):
    roles, worker, image, addresses, dense_producer, runtime_owner = scope
    nodes = {int(vm): identity for vm, identity in proof['nodes'].items()}
    analysis.require(set(nodes) == set(roles.values()), 'R12 dense observed Nodes differ')
    stem, separator, user = worker['guest_name'].partition('_')
    analysis.require(stem == 'cloud2' and separator and user, 'R12 dense QEMU guest name differs')
    prefix = f"{addresses['prefix']}.{analysis.integer(addresses['middle'])}"
    controller_guest = SimpleNamespace(vm_id=roles['controller'], name='cloud_controller_'+user,
                                       ip=str(IPv4Address(prefix+'.2')))
    worker_guest = SimpleNamespace(vm_id=roles['worker'], name=worker['guest_name'],
                                   ip=str(IPv4Address(prefix+'.3')))
    invocation = Path(inputs.result['run_id'].replace('-', ''))
    return runtime._Run(invocation, None, controller_guest, worker_guest, image['staged_ref'],
        image['config_digest'], arm=inputs.result['resolved_inputs']['arm'],
        runtime_owner=runtime_owner, count=inputs.count, memory=True, uid=proof['job_uid'],
        nodes=nodes, dense_producer=dense_producer)


def _job_args(run):
    return [*memory_clock.KUBE, 'get', 'job', run.name, '--ignore-not-found', '-o', 'json']


def _pod_args(run):
    selector = ','.join(key+'='+value for key, value in sorted(run.labels.items()))
    return [*memory_clock.KUBE, 'get', 'pods', '-l', selector, '-o', 'json']


def _checkpoint(inputs, ledger, run, check, *, absent=False):
    """Replay one exact ordered full native scoped Job and Pod readback."""
    pod_label = check if absent else check['pods_receipt']
    job_label = f'command-{int(pod_label[8:])-1:04d}'
    analysis.require(absent or check['job_receipt'] == job_label,
                     'R12 dense checkpoint command adjacency differs')
    job = inputs.native(ledger, job_label, run.controller, _job_args(run))
    cap = runtime.DENSE_400_LIST_LIMIT if inputs.dense_400 else runtime.NATIVE_STREAM_LIMIT
    pod_response = inputs.native(ledger, pod_label, run.controller, _pod_args(run), cap=cap)
    pods = analysis.decode(pod_response)['items']
    if absent:
        analysis.require(not job.strip() and pods == [], 'R12 dense absence checkpoint differs')
        return []

    def kube(*args):
        argv = [*memory_clock.KUBE, *args]
        analysis.require(argv in (_job_args(run), _pod_args(run)),
                         'R12 dense replay attempted an unexpected API query')
        return job if argv == _job_args(run) else canonical_json({'items': pods})

    # Failed live Pods trigger diagnostic captures and writes in the owner.
    analysis.require(all(row['status']['phase'] == 'Running' for row in pods),
                     'R12 dense checkpoint Pod is not Running')

    run.kube = kube
    rows = run.memory_running()
    analysis.require({row['metadata']['name']: row['metadata']['uid'] for row in rows}
                     == run.pod_uids, 'R12 dense current Pod UIDs differ')
    return rows


def _binding(inputs, ledger, run, batch, rows, *, prefix, after):
    """Re-run the normal dense binder with the exact stored stdout and inert writes."""
    native = batch['native']
    label = Path(native['file']).stem
    analysis.require(native['file'] == 'benchmark/'+label+'.stdout'
                     and _RECEIPT.fullmatch(label), 'R12 dense batch command role differs')
    calls = []
    last_label = label

    def command(guest, argv, *, payload=None, **_kwargs):
        analysis.require(not calls and guest == run.worker and tuple(argv) == _DENSE_COMMAND
                         and payload is not None, 'R12 dense batch outer command differs')
        raw = inputs.native(ledger, label, guest, argv, payload=payload)
        analysis.require(analysis.sha(raw) == native['sha256'],
                         'R12 dense batch native pin differs')
        calls.append(analysis.decode(raw))
        run.serial = int(label[8:])
        run.artifacts[label+'.stdout'] = native['file']
        return raw

    def kube(*args):
        nonlocal last_label
        analysis.require(run.arm == 'crun-wamr' and len(calls) == 1 and last_label == label
                         and args == ('get', 'runtimeclass', 'crun-wamr', '-o', 'json'),
                         'R12 dense WAMR controller command differs')
        last_label = f'command-{int(label[8:])+1:04d}'
        return inputs.native(ledger, last_label, run.controller, [*memory_clock.KUBE, *args])

    def save(role, raw):
        analysis.require(role.startswith(prefix) and inputs.read(role) == raw,
                         'R12 dense replayed native artifact differs')
        run.artifacts[role] = 'benchmark/'+role
        return raw

    run.command, run.save, run.kube = command, save, kube
    child, recorded = run.dense_binding(rows, prefix, after=after)
    analysis.require(recorded == native and len(calls) == 1,
                     'R12 dense capture invocation differs')
    analysis.require((last_label != label) == (run.arm == 'crun-wamr'),
                     'R12 dense RuntimeClass command coverage differs')
    proof_role = prefix+('after.' if after else '')+'runtime-proof.json'
    analysis.require(batch['proof'] == {'file': 'benchmark/'+proof_role,
                     'sha256': analysis.sha(inputs.read(proof_role))},
                     'R12 dense inner identity receipt differs')
    created = {}
    for uid, row in child.cri.items():
        container = row['container_id']
        path = ['sudo', '-n', 'crictl', 'inspect', '-o', 'json', container]
        inspection, = (item for item in calls[0]['records'] if item['argv'] == path)
        response = base64.b64decode(inspection['stdout'], validate=True)
        native_status = analysis.decode(response)['status']
        nanoseconds = analysis.timestamp(native_status['createdAt'])
        analysis.require(native_status['id'] == container and nanoseconds > 0,
                         'R12 dense CRI creation identity differs')
        created[uid] = {'container_id': container, 'created_ns': nanoseconds, 'batch': label}
    if not after:
        run.remember_dense_logs(child)
    return label, last_label, child.cri, created, child.proof


def _batch_processes(proofs, arm):
    seen = set()
    first = proofs[0]['runtime']
    for proof in proofs:
        rows = [*proof['application_processes'].values(), *proof['sandbox_processes'].values()]
        processes = {(row['host_pid'], row['start_ticks']) for row in rows} | {
            (row['pid'], row['start_ticks']) for row in proof['runtime']['shims'].values()}
        analysis.require(not (seen & processes)
                         and all(proof['runtime'][key] == first[key]
                                 for key in ('containerd', 'runc')),
                         'R12 dense process identity reused or runtime changed')
        if arm == 'crun-wamr':
            analysis.require(proof['runtime_class'] == proofs[0]['runtime_class']
                and proof['loaded_configuration']['config']['containerd'] ==
                    proofs[0]['loaded_configuration']['config']['containerd'],
                'R12 dense WAMR RuntimeClass or loaded route changed')
        seen.update(processes)


def _paired_bindings(inputs, ledger, run, *, before, after, checks, profile):
    """Join both complete native passes to the same initial containers."""
    index = inputs.document('dense-proofs.json')
    current = profile['pods']
    analysis.require(index['kind'] == 'R12DenseMemoryProofIndex'
                     and index['memory_window_qualified'] is False
                     and len(index['batches']) == len(index['repeated']) == (run.count+7)//8
                     and len(current) == len({row['container_id'] for row in current.values()})
                     == len({row['sandbox_id'] for row in current.values()}) == run.count,
                     'R12 dense bound cohort differs')
    past, future = {row['metadata']['uid']: row for row in before}, {
        row['metadata']['uid']: row for row in after}
    analysis.require(set(past) == set(future) == set(current) == set(index['starts']),
                     'R12 dense input membership differs')
    all_created = {}
    proofs = []
    previous_left = checks['initial']['pods_receipt']
    previous_right = checks['after_loaded']['pods_receipt']
    for ordinal, (left, right) in enumerate(zip(index['batches'], index['repeated'],
                                                strict=True), 1):
        uids = left['pod_uids']
        analysis.require(0 < len(uids) <= 8 and uids == right['pod_uids'] == sorted(set(uids))
                         and not all_created.keys() & set(uids),
                         'R12 dense batch membership differs')
        first, first_end, bound, first_created, initial_proof = _binding(inputs, ledger, run, left,
            [past[uid] for uid in uids], prefix=f'dense-{ordinal:03d}.', after=False)
        last, last_end, rebound, last_created, repeated_proof = _binding(inputs, ledger, run, right,
            [future[uid] for uid in uids], prefix=f'dense-after-{ordinal:03d}.', after=True)
        analysis.require(previous_left < first <= first_end < checks['before_loaded']['job_receipt']
                         and previous_right < last <= last_end < checks['final']['job_receipt']
                         and bound == rebound == {uid: current[uid] for uid in uids},
                         'R12 dense before/after native command or identity differs')
        matches = (memory_membership.binding_matches(run.arm, initial_proof, repeated_proof,
                        runtime_owner=run.runtime_owner, expected_count=len(uids))
                   if run.arm == 'crun-wamr' else left['proof']['sha256'] == right['proof']['sha256']
                   and initial_proof == repeated_proof)
        analysis.require(matches, 'R12 dense native process proof changed')
        proofs.append(initial_proof)
        previous_left, previous_right = first_end, last_end
        for uid in uids:
            first_value, last_value = first_created[uid], last_created[uid]
            analysis.require(first_value['created_ns'] == last_value['created_ns'],
                             'R12 dense CRI creation changed')
            all_created[uid] = {'container_id': first_value['container_id'],
                                'created_ns': first_value['created_ns'],
                                'before_batch': first, 'after_batch': last}
    analysis.require(set(all_created) == set(current), 'R12 dense batch union differs')
    _batch_processes(proofs, run.arm)
    return all_created


def _cleanup(inputs, ledger, run, checks, profile):
    """Verify the exact measured UID precondition after the final native recheck."""
    uri = '/apis/batch/v1/namespaces/default/jobs/'+run.name
    args = [*memory_clock.KUBE, 'delete', '--raw', uri, '-f', '-']
    label, = (name for name, row in ledger.items() if row['argv'] == args)
    raw = inputs.native(ledger, label, run.controller, args,
                        payload=canonical_json(_delete_options(run.uid)))
    response = analysis.decode(raw)
    observed = (response['metadata']['uid'] if response['kind'] == 'Job'
                else response.get('details', {}).get('uid'))
    analysis.require(label > checks['final']['pods_receipt'] and observed == run.uid
                     and (response['kind'] == 'Job'
                          or (response['kind'], response['status']) == ('Status', 'Success')),
                     'R12 dense cleanup response or order differs')
    cleanup = inputs.document('cleanup.json')
    if inputs.dense_400:
        _400_absence(inputs, ledger, run, label, cleanup.pop('native_absence'), profile)
    analysis.require(cleanup == {'job_uid': run.uid, 'pod_uids': run.pod_uids,
        'sandbox_ids': sorted(item['sandbox_id'] for item in profile['pods'].values()),
        'absent': True}, 'R12 dense cleanup cohort differs')
    return label


def _400_absence(inputs, ledger, run, deletion, absence, profile):
    """Recheck the bounded scoped API, CRI and process absence after deletion."""
    require = analysis.require
    members = inputs.document('dense-proofs.json')['batches']
    primary_roles = ('job', 'pods', 'sandboxes')
    if run.arm == 'crun-wamr':
        primary_roles += ('containers',)
    require(set(absence) == {*primary_roles, 'processes'}
            and _RECEIPT.fullmatch(absence['job']), '400-Pod cleanup absence scope differs')
    labels = [absence[key] for key in primary_roles] + absence['processes']
    start = int(labels[0][8:])
    require(deletion < labels[0] and len(absence['processes']) == len(members)
            and labels == [f'command-{number:04d}' for number in range(start, start+len(labels))],
            '400-Pod cleanup absence sequence differs')
    job_raw = inputs.native(ledger, labels[0], run.controller, _job_args(run))
    pods_raw = inputs.native(ledger, labels[1], run.controller, _pod_args(run),
                             cap=runtime.DENSE_400_LIST_LIMIT)
    require(not job_raw.strip() and not analysis.decode(pods_raw)['items'],
            '400-Pod cleanup API workload is still present')
    args = ('sudo', '-n', 'crictl', 'pods', '-o', 'json')
    items = analysis.decode(inputs.native(ledger, labels[2], run.worker, args))['items']
    old_sandboxes = {row['sandbox_id'] for row in profile['pods'].values()}
    require(not any(row['id'] in old_sandboxes or row.get('metadata', {}).get('uid') in
                    run.pod_uids.values() or (row.get('metadata', {}).get('namespace') == 'default'
                        and row['metadata'].get('name', '').startswith(run.name+'-'))
                    for row in items), '400-Pod cleanup CRI still contains a scoped sandbox')
    if run.arm == 'crun-wamr':
        args = ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json')
        containers = analysis.decode(inputs.native(ledger, absence['containers'], run.worker,
                                                    args))['containers']
        old_containers = {row['container_id'] for row in profile['pods'].values()}
        require(not runtime.dense_owned_containers(containers, run.name, set(run.pod_uids.values()),
                                                   old_sandboxes, old_containers),
                '400-Pod WAMR cleanup CRI still contains a scoped container')
    cmd = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', runtime.NATIVE)
    for label, batch in zip(absence['processes'], members, strict=True):
        proof = inputs.document(Path(batch['proof']['file']).name)
        process_result = analysis.decode(inputs.native(ledger, label, run.worker, cmd,
                                         payload=runtime.dense_cleanup_payload(proof)))
        require(process_result == {'boot_id': run.nodes[run.worker.vm_id]['boot_id'],
                                   'absent': True, 'alive': []},
                '400-Pod cleanup process absence differs')


def _400_admission(inputs, ledger, run, job, submission, checks, initial):
    """Replay the stock worker headroom and match its final compact readiness hint."""
    require = analysis.require
    precreate = int(checks['precreate_absent_pods_receipt'][8:])
    labels = iter(f'command-{precreate-offset:04d}' for offset in (5, 4, 3, 2))
    received = []

    def read(guest, argv):
        label = next(labels, None)
        require(label is not None and label < submission, '400-Pod admission sequence differs')
        received.append(label)
        return inputs.native(ledger, label, guest, argv)

    def save(role, raw):
        require(inputs.read(role) == raw, '400-Pod worker admission evidence differs')

    run.kube = lambda *args: read(run.controller, (*memory_clock.KUBE, *args))
    run.command, run.save = read, save
    run.dense_capacity()
    require(len(received) == 4, '400-Pod worker admission inputs are incomplete')
    hint_args = [*memory_clock.KUBE, *run.dense_400_running_args(job)]
    hints = [label for label, row in ledger.items() if row['argv'] == hint_args]
    require(0 < len(hints) <= runtime.DENSE_400_READY_POLLS
            and submission < hints[0] <= hints[-1] < checks['initial']['job_receipt'],
            '400-Pod compact Running query order differs')
    expected_names = {row['metadata']['name'] for row in initial}
    prior = []
    job_args = _job_args(run)
    for label in hints:
        before = f'command-{int(label[8:])-1:04d}'
        require(before > submission, '400-Pod compact Running query lacks its Job read')
        raw = inputs.native(ledger, before, run.controller, job_args)

        def kube(*args, body=raw):
            require([*memory_clock.KUBE, *args] == job_args, '400-Pod readiness Job route differs')
            return body

        run.kube = kube
        run.memory_job()
        prior.append(run.dense_400_running_names(inputs.native(ledger, label, run.controller,
                                                               hint_args)))
    require(prior[-1] == expected_names and all(len(names) < run.count for names in prior[:-1]),
            '400-Pod compact Running query differs from the full cohort')


def _private_400_wide_roles(inputs, producer, worker_id):
    """Bind the wider streams to the sealed lock and mounted worker command before hashing."""
    paths = inputs.result['artifacts']
    analysis.require(all(paths[role]['path'] == 'benchmark/'+role for role in producer),
                     '400-Pod producer artifact path differs')
    wide = {role for role, size in producer.items() if size > runtime.NATIVE_STREAM_LIMIT}
    if wide:
        rows = [analysis.decode(line) for line in inputs.read('producer-commands.jsonl')
                .splitlines()]
        labels = [f'producer-command-{number:04d}' for number in range(1, len(rows)+1)]
        mounted = {row['receipt']+'.stdout' for row in rows
                   if tuple(row['argv']) == metrics_producer.PREFIX_COMMAND
                   and row['vm_id'] == worker_id}
        analysis.require(len(wide) <= 2 and len(rows) <= metrics_producer.COMMAND_LIMIT
                         and [row['receipt'] for row in rows] == labels and wide <= mounted,
                         '400-Pod large producer artifact is outside the scoped prefix roles')
    return wide


def _400_wide_roles(inputs, ledger, run):
    """Admit larger portable artifacts only for explicitly selected report and list roles."""
    for role, pin in inputs.result['artifacts'].items():
        label, _, extension = role.rpartition('.')
        row = ledger.get(label, {})
        if (extension == 'stdout' and row.get('argv') ==
                [*memory_clock.KUBE, 'get', '--raw', memory_clock.METRICS_PODS]):
            analysis.require(pin['size'] <= runtime.DENSE_400_METRICS_LIMIT,
                             '400-Pod Metrics collection is oversized')
        if pin['size'] <= runtime.NATIVE_STREAM_LIMIT or role in ('running.json', 'loaded.json'):
            continue
        if role in inputs.wide_producer_roles:
            continue
        if role == 'commands.jsonl':
            analysis.require(pin['size'] <= runtime.DENSE_400_LEDGER_LIMIT,
                             '400-Pod command ledger is oversized')
            continue
        analysis.require(extension == 'stdout' and row.get('argv') == _pod_args(run)
                         and row.get('vm_id') == run.controller.vm_id,
                         '400-Pod large native artifact is outside the scoped PodList roles')


def _cohort(inputs, ledger, run, profile):
    """Rebind the exact create, all six API checkpoints and ordered native batches."""
    require = analysis.require
    require(inputs.document('after.runtime-proof.json') == profile
            and profile['kind'] == 'R12DenseMemoryNativeCohort',
            'R12 dense initial/recheck proof differs')
    window = inputs.document('memory-window.json')
    run.pod_uids = window['pod_uids']
    require(window['job_uid'] == run.uid and len(run.pod_uids) == run.count
            and set(run.pod_uids.values()) == set(profile['pods'])
            and window['continuous_coverage'] is False and window['scientific_qualified'] is False,
            'R12 dense window identity differs')
    args = [*memory_clock.KUBE, 'create', '-f', '-', '-o', 'json']
    submission, = (name for name, row in ledger.items() if row['argv'] == args)
    created = analysis.decode(inputs.native(ledger, submission, run.controller, args,
                                            payload=canonical_json(run.request)))
    run.check_job(created)
    checks = inputs.document('dense-memory-checkpoints.json')
    require(checks['kind'] == 'R12DenseMemoryCheckpointsV1'
            and checks['continuous_coverage'] is False
            and checks['idle_absent_pods_receipt'] < checks['precreate_absent_pods_receipt']
            < submission < checks['initial']['job_receipt'],
            'R12 dense absence/creation checkpoint order differs')
    for name in ('idle_absent_pods_receipt', 'precreate_absent_pods_receipt'):
        _checkpoint(inputs, ledger, run, checks[name], absent=True)
    snapshots = {phase: _checkpoint(inputs, ledger, run, checks[phase])
                 for phase in ('initial', 'before_loaded', 'after_loaded', 'final')}
    cap = runtime.DENSE_400_LIST_LIMIT if inputs.dense_400 else runtime.NATIVE_STREAM_LIMIT
    require(snapshots['initial'] == inputs.document('running.json', cap),
            'R12 dense original Running receipt differs')
    if inputs.dense_400:
        _400_admission(inputs, ledger, run, created, submission, checks, snapshots['initial'])
    for rows in snapshots.values():
        for pod in rows:
            uid = pod['metadata']['uid']
            state, = pod['status']['containerStatuses']
            require(state['containerID'] == 'containerd://'+profile['pods'][uid]['container_id']
                    and pod['spec']['nodeName'] == run.worker.name.replace('_', ''),
                    'R12 dense checkpoint container or worker differs')
    bound = _paired_bindings(inputs, ledger, run, before=snapshots['initial'],
                            after=snapshots['after_loaded'], checks=checks, profile=profile)
    deletion = _cleanup(inputs, ledger, run, checks, profile)
    return submission, deletion, checks, bound


def _sample_guards(inputs, ledger, run, samples, checks):
    """Bind each retained loaded group to two actual Job active-count receipts."""
    job_args = tuple(_job_args(run))
    for sample in samples:
        source = sample['raw_commands']
        first = int(source['node']['receipt'][8:])
        last = int(source['meminfo']['receipt'][8:])
        labels = [source[role]['receipt'] for role in ('node', 'pods', 'free', 'meminfo')]
        before, after = f'command-{first-1:04d}', f'command-{last+1:04d}'
        analysis.require(last == first+3 and labels == [
            f'command-{number:04d}' for number in range(first, last+1)]
            and checks['before_loaded']['pods_receipt'] < before < after
            < checks['after_loaded']['job_receipt'], 'R12 dense sample guard order differs')
        for label in (before, after):
            raw = inputs.native(ledger, label, run.controller, job_args)

            def kube(*args, body=raw):
                analysis.require((*memory_clock.KUBE, *args) == job_args,
                                 'R12 dense sample Job read route differs')
                return body

            run.kube = kube
            run.memory_job(active=run.count)


def _nodes(inputs, ledger, run, *, checks, phases, first_rebind, deletion):
    """Bind every native Node list at its exact position around the two sample phases."""
    args = [*memory_clock.KUBE, 'get', 'nodes', '-o', 'json']
    labels = [label for label, row in ledger.items() if row['argv'] == args]
    start, idle_before, idle_after, capacity, loaded_before, loaded_after, rebind, finish = labels
    idle, loaded = (phases[phase]['data']['observations'] for phase in ('baseline', 'loaded'))
    require = analysis.require
    require(start < checks['idle_absent_pods_receipt'] < idle_before
            < idle[0]['raw_commands']['node']['receipt']
            <= idle[-1]['raw_commands']['meminfo']['receipt'] < idle_after < capacity
            < checks['precreate_absent_pods_receipt'] < checks['before_loaded']['pods_receipt']
            < loaded_before < loaded[0]['raw_commands']['node']['receipt']
            <= loaded[-1]['raw_commands']['meminfo']['receipt'] < loaded_after
            < checks['after_loaded']['pods_receipt'] < rebind < first_rebind
            < checks['final']['job_receipt']
            < finish < deletion, 'R12 dense native Node list order differs')
    name = run.worker.name.replace('_', '')
    for label in labels:
        raw = inputs.native(ledger, label, run.controller, args)

        def kube(*suffix, body=raw):
            require([*memory_clock.KUBE, *suffix] == args, 'R12 dense Node read route differs')
            return body

        run.kube = kube
        worker, = (node for node in run.node_identities() if node['metadata']['name'] == name)
        spec = worker['spec']
        require(worker['status']['allocatable']['pods'] == '500'
                and IPv4Network(spec['podCIDR']).prefixlen == 22
                and spec['podCIDRs'] == [spec['podCIDR']],
                'R12 dense native worker advertised capacity differs')


def _phase(inputs, ledger, run, phase, *, submission, checks):
    """Replay the same raw Linux and Metric pairs under their actual worker clock."""
    cap = runtime.DENSE_400_LIST_LIMIT if inputs.dense_400 and phase == 'loaded' else (
        runtime.NATIVE_STREAM_LIMIT)
    data = inputs.document(phase+'.json', cap)
    worker = run.worker.name.replace('_', '')
    identity = run.nodes[run.worker.vm_id]
    loaded = phase == 'loaded'
    pods = run.pod_uids if loaded else {}
    capture = data['clock_capture']
    require = analysis.require
    contract = tuple(analysis.integer(data[key]) for key in ('requested_duration_seconds',
                                                            'max_attempts'))
    expected = run.memory_sample_contract(phase)
    historical = loaded and run.dense_producer and run.count == 100 and contract == (
        memory_clock.LOADED_WINDOW_SECONDS, memory_clock.MAX_ATTEMPTS)
    require(data['phase'] == phase and data['node'] == identity and data['pod_uids'] == pods
            and (contract == expected or historical)
            and data['continuous_coverage'] is False
            and capture['reference'] == memory_clock.RAW_CLOCK
            and not capture['errors'], 'R12 dense phase scope or clock differs')
    stop = data.get('sample_stop_reason')
    require(stop is None or (loaded and stop in (memory_clock.LOADED_RESERVE_STOP,
            'dense_memory_sample_byte_reserve')), 'R12 dense sample stop reason differs')
    clock_name = f'node-{run.worker.vm_id}'
    role = f'{phase}-clock-{clock_name}.json'
    raw = inputs.read(role)
    require(capture['clock'] == {'path': 'benchmark/'+role, 'bytes': len(raw),
                                 'sha256': analysis.sha(raw)}, 'R12 dense phase clock pin differs')
    observer = analysis.validate_causal_clock(analysis.decode(raw), run.directory.name, clock_name)
    owner = data['capture_bounds']['owner_boot_id']
    start, end = (analysis.integer(capture[key]) for key in ('before_ns', 'after_ns'))
    require(all(observer[key] == value for key, value in identity.items())
            and observer['reference']['boot_id'] == owner
            and observer['samples'][0]['after_ns'] <= start < end
            <= observer['samples'][-1]['before_ns']
            and end-start >= (contract[0]-1)*10**9,
            'R12 dense owner phase fences differ')
    routes = {'node': (run.controller.vm_id, memory_clock.KUBE+['get', '--raw',
                                                               memory_clock.METRICS_NODE]),
              'pods': (run.controller.vm_id, memory_clock.KUBE+['get', '--raw',
                                                               memory_clock.METRICS_PODS]),
              'free': (run.worker.vm_id, list(memory_clock.FREE)),
              'meminfo': (run.worker.vm_id, list(memory_clock.MEMINFO))}
    observations = data['observations']
    if loaded:
        _sample_guards(inputs, ledger, run, observations, checks)
    else:
        require(all(row['raw_commands']['node']['receipt'] > checks['idle_absent_pods_receipt']
                    and row['raw_commands']['meminfo']['receipt'] <
                    checks['precreate_absent_pods_receipt'] for row in observations),
                'R12 dense idle sample outside the native absence checks')
    report = {'samples': [], 'holds': [], 'joint_attempts': []}
    memory_clock._replay_observations(inputs.read, ledger, observations, routes,
        (start, end, worker, identity['node_uid'], pods, observer),
        report=report, submission=submission, max_attempts=contract[1])
    # The provisional wire-second test is distinct from exact future producer operands.
    return {'data': data, 'observer': observer, 'owner': owner, 'bounds': [start, end],
            'provisional': report, 'sample_stop_reason': stop}


def _authenticate(directory, *, allow_private_400=False):
    inputs = Inputs(directory, allow_private_400=allow_private_400)
    scope = inputs.private_scope or _scope(inputs)
    ledger = _ledger(inputs)
    proof = inputs.document('runtime-proof.json')
    run = _make_runtime(inputs, scope, proof)
    if inputs.dense_400:
        _400_wide_roles(inputs, ledger, run)
    submission, deletion, checks, created = _cohort(inputs, ledger, run, proof)
    phases = {phase: _phase(inputs, ledger, run, phase, submission=submission, checks=checks)
              for phase in memory_clock.PHASES}
    _nodes(inputs, ledger, run, checks=checks, phases=phases,
           first_rebind=min(row['after_batch'] for row in created.values()), deletion=deletion)
    idle, loaded = phases['baseline'], phases['loaded']
    analysis.require(idle['owner'] == loaded['owner'] and idle['bounds'][1] < loaded['bounds'][0],
                     'R12 dense idle/loaded owner clock differs')
    return inputs, run, ledger, phases, checks, created, submission, deletion


def replay(directory, *, allow_private_400=False):
    """Authenticate exact native dense identity and nominally paired API/Linux reads."""
    result = {'kind': 'R12DenseNativeReplayV1', 'status': 'held', 'holds': [],
              'continuous_coverage': False, 'scientific_qualified': False}
    try:
        inputs, run, _ledger_rows, phases, checks, created, submission, deletion = _authenticate(
            directory, allow_private_400=allow_private_400)
        result.update(status='discrete_native_scope_verified', run_id=inputs.result['run_id'],
            worker=run.worker.name.replace('_', ''), create_command=submission,
            delete_command=deletion, checkpoints=checks, bound_pods=len(created),
            created_at=created, phases={name: {'owner_raw_ns': row['bounds'],
                'owner_boot_id': row['owner'], 'sample_stop_reason': row['sample_stop_reason'],
                'verified_samples': len(row['provisional']['samples']),
                'provisional_metrics_enclosures': row['provisional']}
                for name, row in phases.items()})
    except _FAILURES as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
