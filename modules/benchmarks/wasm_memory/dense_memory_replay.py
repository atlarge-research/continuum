"""Authenticate the exact hundred-Pod R12 native cohort and observed phase fences."""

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
from modules.benchmarks.wasm_memory import memory_clock, metrics_producer, runtime
from modules.software.kube_kata import metrics
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from projects.columbo import analysis

_RECEIPT = re.compile(r'command-[0-9]{4}\Z')
_DENSE_COMMAND = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', runtime.DENSE_NATIVE)
_SCOPE = {'arm': 'runc-python', 'pods': 100, 'pass': 'memory', 'sleep_time': 6000}
_FAILURES = (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError)
_MAX_ARTIFACTS = 2048
_TOTAL_CAP = runtime.DENSE_MEMORY_BYTE_LIMIT+metrics_producer.DENSE_BYTE_LIMIT+8*1024*1024
_PORTABLE_PATHS = {'experiment.lock': 'experiment_lock.json',
                   'infrastructure.invocation': 'invocation.json',
                   'infrastructure.guest_known_hosts': 'guest_known_hosts'}


class Inputs:
    """Verify an exact portable manifest, then rehash each consumed bounded input."""

    def __init__(self, directory):
        self.directory = Path(directory).absolute()
        fd = result_bundle._open_root(self.directory)
        try:
            declared = result_bundle._read_manifest(fd, self.directory, max_bytes=1024*1024)
            artifacts = declared['artifacts']
            sizes = [analysis.integer(row['size']) for row in artifacts.values()]
            analysis.require(0 < len(sizes) <= _MAX_ARTIFACTS
                             and all(0 <= size <= metrics_producer.DENSE_PREFIX_LIMIT+4097
                                     for size in sizes) and sum(sizes) <= _TOTAL_CAP,
                             'R12 dense portable artifact bound differs')
            result_bundle._validate_receipt(fd, declared)
        finally:
            os.close(fd)
        self.result = declared
        self.remaining = _TOTAL_CAP
        self.cache = {}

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
    records = [analysis.decode(line) for line in inputs.read('commands.jsonl').splitlines()]
    order = [row['receipt'] for row in records]
    analysis.require(0 < len(order) <= runtime.NATIVE_COMMAND_LIMIT
                     and all(_RECEIPT.fullmatch(label) for label in order)
                     and order == sorted(set(order)), 'R12 dense native ledger order differs')
    return {row['receipt']: row for row in records}


def _scope(inputs):
    """Bind the selected controls, exact cohort and declared readiness images."""
    result = inputs.result
    require = analysis.require
    require(result['procedure_id'] == 'wasm_memory' and result['resolved_inputs'] == _SCOPE
            and result['counts'] == {'applications.requested': 100, 'applications.started': 100,
                                     'applications.completed': 0, 'runtime.bound_sandboxes': 100}
            and all(result[key]['status'] == 'succeeded'
                    for key in ('outcome', 'workload_cleanup', 'deployment_teardown')),
            'R12 exact dense functional result or cleanup differs')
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
    software, = settings['software']['modules']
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
            and {key: options[key] for key in _SCOPE} == _SCOPE,
            'R12 dense locked software or workload differs')
    option = metrics.resolve_option(config['resource_metrics'])
    pin = config['image_pins']['metrics-server']
    metrics.validate_pin(pin['source_ref'], pin['config_digest'], option)
    require(metrics.capture_path(option) is None
            or option.get(metrics_producer.DENSE_OPTION) is True,
            'R12 dense producer mode differs')
    worker, = (row for row in result['placements'] if row['role'] == 'worker')
    image, = (row for row in result['observed_images'] if row['role'] == 'worker')
    native_pin = options['image_pins']['worker']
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
        'source_ref': native_pin['source_ref'], 'local_name': 'r12-python-control',
        'target_vm_ids': [roles['worker']], 'platform': 'linux/amd64',
        'expected_config_digest': native_pin['config_digest']}],
        'R12 dense planned workload image differs')
    return roles, worker, image, provider['ip'], option.get(metrics_producer.DENSE_OPTION) is True


def _make_runtime(inputs, scope, proof):
    roles, worker, image, addresses, dense_producer = scope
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
        image['config_digest'], count=100, memory=True, uid=proof['job_uid'], nodes=nodes,
        dense_producer=dense_producer)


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
    pod_response = inputs.native(ledger, pod_label, run.controller, _pod_args(run))
    pods = analysis.decode(pod_response)['items']
    if absent:
        analysis.require(not job.strip() and not pods, 'R12 dense absence checkpoint differs')
        return []

    def kube(*args):
        argv = [*memory_clock.KUBE, *args]
        analysis.require(argv in (_job_args(run), _pod_args(run)),
                         'R12 dense replay attempted an unexpected API query')
        return job if argv == _job_args(run) else canonical_json({'items': pods})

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

    def save(role, raw):
        analysis.require(role.startswith(prefix) and inputs.read(role) == raw,
                         'R12 dense replayed native artifact differs')
        run.artifacts[role] = 'benchmark/'+role
        return raw

    run.command, run.save = command, save
    child, recorded = run.dense_binding(rows, prefix, after=after)
    analysis.require(recorded == native and len(calls) == 1,
                     'R12 dense capture invocation differs')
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
    return label, child.cri, created, child.proof


def _batch_processes(proofs):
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
        seen.update(processes)


def _paired_bindings(inputs, ledger, run, *, before, after, checks, profile):
    """Join both original 13-batch native passes to the same 100 initial containers."""
    index = inputs.document('dense-proofs.json')
    current = profile['pods']
    analysis.require(index['kind'] == 'R12DenseMemoryProofIndex'
                     and index['memory_window_qualified'] is False
                     and len(index['batches']) == len(index['repeated']) == 13
                     and len(current) == len({row['container_id'] for row in current.values()})
                     == len({row['sandbox_id'] for row in current.values()}) == 100,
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
        first, bound, first_created, initial_proof = _binding(inputs, ledger, run, left,
            [past[uid] for uid in uids], prefix=f'dense-{ordinal:03d}.', after=False)
        last, rebound, last_created, repeated_proof = _binding(inputs, ledger, run, right,
            [future[uid] for uid in uids], prefix=f'dense-after-{ordinal:03d}.', after=True)
        analysis.require(previous_left < first < checks['before_loaded']['job_receipt']
                         and previous_right < last < checks['final']['job_receipt']
                         and bound == rebound == {uid: current[uid] for uid in uids},
                         'R12 dense before/after native command or identity differs')
        analysis.require(left['proof']['sha256'] == right['proof']['sha256']
                         and initial_proof == repeated_proof,
                         'R12 dense native process proof changed')
        proofs.append(initial_proof)
        previous_left, previous_right = first, last
        for uid in uids:
            first_value, last_value = first_created[uid], last_created[uid]
            analysis.require(first_value['created_ns'] == last_value['created_ns'],
                             'R12 dense CRI creation changed')
            all_created[uid] = {'container_id': first_value['container_id'],
                                'created_ns': first_value['created_ns'],
                                'before_batch': first, 'after_batch': last}
    analysis.require(set(all_created) == set(current), 'R12 dense batch union differs')
    _batch_processes(proofs)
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
    analysis.require(cleanup == {'job_uid': run.uid, 'pod_uids': run.pod_uids,
        'sandbox_ids': sorted(item['sandbox_id'] for item in profile['pods'].values()),
        'absent': True}, 'R12 dense cleanup cohort differs')
    return label


def _cohort(inputs, ledger, run, profile):
    """Rebind the exact create, all six API checkpoints and ordered native batches."""
    require = analysis.require
    require(inputs.document('after.runtime-proof.json') == profile
            and profile['kind'] == 'R12DenseMemoryNativeCohort',
            'R12 dense initial/recheck proof differs')
    window = inputs.document('memory-window.json')
    run.pod_uids = window['pod_uids']
    require(window['job_uid'] == run.uid and len(run.pod_uids) == 100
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
    require(snapshots['initial'] == inputs.document('running.json'),
            'R12 dense original Running receipt differs')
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
    """Bind each retained loaded group to two actual active=100 Job receipts."""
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
            run.memory_job(active=100)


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
    data = inputs.document(phase+'.json')
    worker = run.worker.name.replace('_', '')
    identity = run.nodes[run.worker.vm_id]
    loaded = phase == 'loaded'
    pods = run.pod_uids if loaded else {}
    capture = data['clock_capture']
    require = analysis.require
    contract = tuple(analysis.integer(data[key]) for key in ('requested_duration_seconds',
                                                            'max_attempts'))
    expected = run.memory_sample_contract(phase)
    historical = loaded and run.dense_producer and contract == (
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


def _authenticate(directory):
    inputs = Inputs(directory)
    scope = _scope(inputs)
    ledger = _ledger(inputs)
    proof = inputs.document('runtime-proof.json')
    run = _make_runtime(inputs, scope, proof)
    submission, deletion, checks, created = _cohort(inputs, ledger, run, proof)
    phases = {phase: _phase(inputs, ledger, run, phase, submission=submission, checks=checks)
              for phase in memory_clock.PHASES}
    _nodes(inputs, ledger, run, checks=checks, phases=phases,
           first_rebind=min(row['after_batch'] for row in created.values()), deletion=deletion)
    idle, loaded = phases['baseline'], phases['loaded']
    analysis.require(idle['owner'] == loaded['owner'] and idle['bounds'][1] < loaded['bounds'][0],
                     'R12 dense idle/loaded owner clock differs')
    return inputs, run, ledger, phases, checks, created, submission, deletion


def replay(directory):
    """Authenticate exact native dense identity and nominally paired API/Linux reads."""
    result = {'kind': 'R12DenseNativeReplayV1', 'status': 'held', 'holds': [],
              'continuous_coverage': False, 'scientific_qualified': False}
    try:
        inputs, run, _ledger_rows, phases, checks, created, submission, deletion = _authenticate(
            directory)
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
