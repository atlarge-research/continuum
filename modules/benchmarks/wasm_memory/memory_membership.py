"""Bounded API list-and-watch evidence for the R12 ten-Pod memory pilot."""

import os
from pathlib import Path
import re
import time
from urllib.parse import urlencode

from input.configuration import resolved_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import result_bundle
from modules.benchmarks.empty.clock import owner_boot
from modules.benchmarks.image_classification.runtime import _uid
from modules.benchmarks.wasm_memory import memory_clock
from modules.benchmarks.wasm_memory.descriptor import (
    SHIM_ARMS, WARMUP_MEMORY_ARMS, addon_keys, memory_densities,
)
from modules.software.kube_kata import metrics
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.software.wasm_runtime import check_runtime, runtime as wasm_runtime
from modules.benchmarks import analysis
from modules.benchmarks.analysis import require

ROLE = 'memory-membership.json'
LIST_TIMEOUT = 5
WATCH_TIMEOUT = 8
CURRENT_KIND = 'R12MemoryMembershipV2'
RESOURCES = {'jobs': ('/apis/batch/v1/namespaces/default/jobs', 'batch/v1', 'Job'),
             'pods': ('/api/v1/namespaces/default/pods', 'v1', 'Pod')}


def route(run_id, resource, version=None):
    """Scope every list and watch to the invocation's fixed labels."""
    query = {'labelSelector': 'io.continuum.procedure=wasm-memory,io.continuum.run='+run_id}
    if version is not None:
        query.update(watch='true', resourceVersion=version, timeoutSeconds='3')
    return RESOURCES[resource][0]+'?'+urlencode(query)


def binding_matches(arm, before, after, *, runtime_owner=None, expected_count=10):
    """Compare independently bound snapshots, tolerating only verified volatile fields."""
    if arm == 'runc-python':
        return canonical_json(before) == canonical_json(after)

    key = arm.removeprefix('crun-')
    label = {'wamr': 'WAMR', 'wasmedge': 'WasmEdge'}.get(key, key.capitalize())
    require(isinstance(runtime_owner, str) and runtime_owner.startswith('software.module:')
            and bool(runtime_owner.removeprefix('software.module:').strip()),
            label+' RuntimeClass owner unavailable')
    require(type(expected_count) is int and (
        expected_count == 10 or (100 in memory_densities(arm) and 1 <= expected_count <= 8)),
        label+' native process batch size differs')
    expected = wasm_runtime.runtime_class(runtime_owner, arm=arm)

    def stable(proof):
        runtime_class = proof['runtime_class']
        metadata = runtime_class['metadata']
        require(_uid(metadata['uid'])
                and metadata['name'] == expected['metadata']['name']
                and metadata['annotations'] == expected['metadata']['annotations']
                and all(runtime_class[field] == expected[field]
                        for field in ('apiVersion', 'kind', 'handler'))
                and not runtime_class.get('overhead') and not runtime_class.get('scheduling'),
                label+' RuntimeClass ownership unavailable')
        containers = {row['container_id'] for row in proof['pods'].values()}
        require(len(proof['pods']) == len(containers) == expected_count
                and set(proof['application_processes']) == containers,
                label+' application process set differs')
        if arm in SHIM_ARMS:
            runtime = proof['runtime']
            census = runtime['shim_census']
            candidates = sorted(census['candidates'], key=lambda row: row['pid'])
            return {**proof, 'runtime': {**runtime, 'shim_census': {**census,
                                                                    'candidates': candidates}}}
        selected = check_runtime.crun_spec(arm)
        if arm == 'crun-python':
            native = proof['native_crun']
            closure = native['closure']
            check_runtime.private_yajl(closure, Path(selected['prefix'])/'lib/libyajl.so.2')
            # ldd uses fresh load addresses for each invocation. Keep all library paths.
            stable_closure = re.sub(r' \(0x[0-9a-f]+\)$', '', closure, flags=re.MULTILINE)
            return {**proof, 'native_crun': {**native, 'closure': stable_closure}}
        apps = {}
        for cid, process in proof['application_processes'].items():
            engine = dict(process[key])
            maps = engine.pop('maps')
            require(isinstance(maps, str) and 0 < len(maps) <= 1024*1024,
                    label+' raw process maps unavailable')
            require(engine['pid'] == process['host_pid']
                    and engine['start_ticks'] == process['start_ticks']
                    and engine['library_sha256'] == selected['library_sha256']
                    and engine['library_path'] == selected['prefix']+'/lib/'+selected['library']
                    and type(engine['mapped_inode']) is int and engine['mapped_inode'] > 0
                    and type(engine['mapped_device']) is int and engine['mapped_device'] >= 0,
                    label+' mapped library/process identity differs')
            if arm == 'crun-wasmedge':
                require(process.get('plugin_environment_absent') is True,
                        'WasmEdge current process plugin override differs')
            check_mapped_library(maps, engine, selected['library'], label)
            apps[cid] = {**process, key: engine}
        return {**proof, 'application_processes': apps}

    return canonical_json(stable(before)) == canonical_json(stable(after))


def check_mapped_library(maps, engine, library, label):
    """Bind every selected engine /proc/maps row to the retained device and inode."""
    rows = [line.split(maxsplit=5) for line in maps.splitlines() if library in line]
    require(rows and all(len(row) == 6 and row[5] == engine['library_path']
                and re.fullmatch(r'[a-f0-9]+-[a-f0-9]+', row[0])
                and re.fullmatch(r'[a-f0-9]+:[a-f0-9]+', row[3])
                and re.fullmatch(r'[0-9]+', row[4]) for row in rows),
            label+' mapping path/framing differs')
    device = engine['mapped_device']
    require(device < 2**64 and all(tuple(int(part, 16) for part in row[3].split(':')) ==
                (os.major(device), os.minor(device))
                and int(row[4]) == engine['mapped_inode'] for row in rows),
            label+' mapping device/inode differs')


def _listed(raw, resource):
    document = analysis.decode(raw)
    _, api, kind = RESOURCES[resource]
    require(document['kind'] == kind+'List' and document['apiVersion'] == api
            and not document['metadata'].get('continue'), 'R12 membership list scope differs')
    version = document['metadata']['resourceVersion']
    # Versions are opaque and must be passed back unmodified.
    require(isinstance(version, str) and 0 < len(version) <= 128 and version != '0',
            'R12 membership list version unavailable')
    return version, document['items']


class Capture:
    """Retain optional native evidence independently of the workload verdict."""

    def __init__(self, run):
        self.run = run
        self.lists, self.watches, self.commands, self.errors = {}, {}, {}, []

    def _stamp(self):
        try:
            return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        except OSError as error:
            self.errors.append(str(error)[:240])
            return None

    def command(self, destination, key, *args, **kwargs):
        """Bind the exact original scoped command and owner acquisition bracket."""
        before, serial = self._stamp(), self.run.serial
        raw = self.run.kube(*args, **kwargs)
        after = self._stamp()
        if self.run.serial == serial+1 and before is not None and after is not None:
            destination[key] = {'before_ns': before, 'after_ns': after,
                                'receipt': f'command-{self.run.serial:04d}'}
        return raw

    def snapshot(self, phase, *, reserve=0):
        """Keep successful list versions from one exact scope before or after the phase."""
        rows = self.lists[phase] = {}
        if self.run.deadline-time.monotonic() <= reserve+LIST_TIMEOUT*len(RESOURCES):
            self.errors.append(phase+': insufficient deadline for optional lists')
            return
        try:
            for resource in RESOURCES:
                raw = self.command(rows, resource, 'get', '--raw',
                                   route(self.run.directory.name, resource), timeout=LIST_TIMEOUT)
                if resource in rows:
                    rows[resource]['version'], _ = _listed(raw, resource)
        except Exception as error:
            self.errors.append(phase+': '+str(error)[:240])

    def watch(self, phase, *, reserve=0):
        """Read exact historical versions with bounded EOF and independent stream receipts."""
        rows = self.watches[phase] = {}
        if self.run.deadline-time.monotonic() <= reserve+WATCH_TIMEOUT*len(RESOURCES):
            self.errors.append(phase+': insufficient deadline for optional watches')
            return
        for resource in RESOURCES:
            try:
                version = self.lists[phase][resource]['version']
                self.command(rows, resource, 'get', '--raw',
                             route(self.run.directory.name, resource, version),
                             timeout=WATCH_TIMEOUT)
            except Exception as error:
                self.errors.append(f'{phase} {resource} watch: '+str(error)[:240])

    def finish(self):
        """Read the loaded deletion tails after cleanup and retain both phase receipts."""
        self.watch('loaded')
        try:
            self.run.save(ROLE, canonical_json({'kind': CURRENT_KIND,
                'owner_boot': owner_boot(), 'lists': self.lists, 'watches': self.watches,
                'commands': self.commands, 'errors': self.errors}))
        except Exception:
            # Missing optional receipt leaves portable membership held.
            pass


def _identity(obj, resource, name, job_uid, pods):
    metadata = obj['metadata']
    require(metadata['namespace'] == 'default' and isinstance(metadata['resourceVersion'], str)
            and metadata['resourceVersion'], 'R12 membership metadata differs')
    if resource == 'jobs':
        require((metadata['name'], metadata['uid']) == (name, job_uid),
                'R12 membership Job differs')
    else:
        references = [ref for ref in metadata['ownerReferences'] if ref.get('controller') is True]
        ref, = references
        require(metadata['uid'] in pods and pods[metadata['uid']][0] == metadata['name']
                and (ref['kind'], ref['name'], ref['uid']) == ('Job', name, job_uid),
                'R12 membership Pod differs')
    return metadata


def _live(obj, resource, pods, worker):
    metadata, status = obj['metadata'], obj.get('status', {})
    require(not metadata.get('deletionTimestamp'), 'R12 workload deletion preceded final snapshot')
    if resource == 'jobs':
        require(not status.get('failed') and not status.get('succeeded')
                and not obj.get('spec', {}).get('suspend')
                and not any(row['type'] in ('Failed', 'Complete') and row['status'] == 'True'
                            for row in status.get('conditions', ())), 'R12 watched Job stopped')
    else:
        require(obj['spec']['nodeName'] == worker
                and memory_clock.live_application(obj, pods[metadata['uid']][1]),
                'R12 watched Pod stopped or changed native container')


def _frames(raw, resource):
    _, api, kind = RESOURCES[resource]
    require(raw.endswith(b'\n'), 'R12 watch stream empty or truncated')
    lines = raw.splitlines()
    require(len(lines) <= 192, 'R12 watch event limit exceeded')
    for line in lines:
        event = analysis.decode(line)
        obj = event['object']
        if event['type'] == 'ERROR' and obj.get('kind') == 'Status':
            code = analysis.integer(obj['code'])
            reason = obj['reason']
            require(isinstance(reason, str) and re.fullmatch(r'[A-Za-z]{1,64}', reason),
                    'R12 watch API error status is malformed')
            raise ValueError(f'R12 watch API {code} {reason}')
        require(event['type'] in ('ADDED', 'MODIFIED', 'DELETED')
                and obj['kind'] == kind and obj['apiVersion'] == api,
                'R12 watch error or event kind differs')
        yield event['type'], obj


def verify_watch(raw, resource, initial, final, name, job_uid, pods, worker,
                 *, created_version=None):
    """Verify an idle ADD fence or a live population through all deletion tails."""
    # These are the explicit scoped objects used to verify a single API stream.
    # pylint: disable=too-many-positional-arguments,too-many-locals
    frames = list(_frames(raw, resource))
    if final is None:
        require(not initial and frames[0][0] == 'ADDED', 'R12 idle watch lacks an ADD fence')
        boundary = _identity(frames[0][1], resource, name, job_uid, pods)
        require(not created_version or boundary['resourceVersion'] == created_version,
                'R12 idle watch does not reach the owned create version')
        return

    expected = {job_uid} if resource == 'jobs' else set(pods)
    revisions = []
    for items in (initial, final):
        versions = {}
        for obj in items:
            metadata = _identity(obj, resource, name, job_uid, pods)
            _live(obj, resource, pods, worker)
            versions[metadata['uid']] = metadata['resourceVersion']
        require(len(items) == len(versions) and set(versions) == expected,
                'R12 loaded list population differs')
        revisions.append(versions)
    _verify_transitions(frames, revisions, (resource, name, job_uid, pods, worker))


def _verify_transitions(frames, revisions, context):
    resource, name, job_uid, pods, worker = context
    start, final = revisions
    observed = {uid: {version} for uid, version in start.items()}
    deleting, gone = set(), set()
    for event, obj in frames:
        metadata = _identity(obj, resource, name, job_uid, pods)
        uid, version = metadata['uid'], metadata['resourceVersion']
        require(event != 'ADDED' and uid not in gone,
                'R12 membership replacement or duplicate tail')
        if event == 'DELETED' or metadata.get('deletionTimestamp'):
            require(final[uid] in observed[uid],
                    'R12 watch did not reach the final live version')
            deleting.add(uid)
            if event == 'DELETED':
                gone.add(uid)
        else:
            require(uid not in deleting and version not in observed[uid],
                    'R12 watch repeated or reverted an object state')
            _live(obj, resource, pods, worker)
            observed[uid].add(version)
    require(gone == set(final), 'R12 membership watch lacks an exact deletion tail')


def _native(read, log, controller, binding, arguments):
    label = binding['receipt']
    command = log[label]
    before, after = (analysis.integer(binding[key]) for key in ('before_ns', 'after_ns'))
    require(re.fullmatch(r'command-[0-9]{4}', label) and 0 < before < after
            and analysis.integer(command['vm_id']) == controller
            and command['argv'] == memory_clock.KUBE+arguments
            and analysis.integer(command['returncode']) == 0,
            'R12 membership command identity or bracket differs')
    stderr = read(label+'.stderr')
    require(not stderr or accept_kubectl_trace_stderr(stderr), 'R12 membership command stderr')
    return read(label+'.stdout'), (label, before, after)


def _before(first, second):
    """Order both the native serial and complete raw-time brackets."""
    require(first[0] < second[0] and first[2] <= second[1],
            'R12 membership command order or time fence differs')


def _phase_fence(data, phase, boot):
    clock = data['clock_capture']
    begin, end = (analysis.integer(clock[key]) for key in ('before_ns', 'after_ns'))
    require(data['phase'] == phase and 0 < begin < end
            and clock['reference'] == memory_clock.RAW_CLOCK
            and data['capture_bounds']['owner_boot_id'] == boot,
            'R12 membership phase fence differs')
    return begin, end


def _locked_owner(read, result):
    raw = read('experiment.lock')
    lock = analysis.decode(raw)
    payload = lock['payload']
    # pylint: disable=protected-access
    require(result['lock_sha256'] == 'sha256:'+analysis.sha(raw)
            and lock['kind'] == resolved_lock._KIND
            and analysis.integer(lock['schema_version']) == resolved_lock._VERSION
            and lock['payload_sha256'] == analysis.sha(canonical_json(payload)),
            'R12 portable lock differs')
    settings = payload['settings']
    scope = result['resolved_inputs']
    require(settings['benchmark']['type'] == 'wasm_memory'
            and all(canonical_json(settings['benchmark']['config'][key]) == canonical_json(value)
                    for key, value in scope.items()), 'R12 locked workload differs')
    modules = settings['software']['modules']
    addon, = (row for row in modules if row['type'] == 'wasm_runtime')
    software, = (row for row in modules if row['type'] == 'kube_kata')
    require(len(modules) == 2 and set(addon['config']) == addon_keys(scope['arm']),
            'R12 locked runtime addon differs')
    if scope['arm'] in WARMUP_MEMORY_ARMS:
        config = software['config']
        option = config['resource_metrics']
        expected = {'kubelet_insecure_tls': True}
        if 'r12_selection_capture' in option:
            require(scope['pods'] == 10 and scope['pass'] == 'memory',
                    'R12 locked Metrics Server scope differs')
            expected['r12_selection_capture'] = True
        require(canonical_json(option) == canonical_json(expected),
                'R12 locked Metrics Server differs')
        pin = config['image_pins']['metrics-server']
        metrics.validate_pin(pin['source_ref'], pin['config_digest'], expected)
    return 'software.module:'+addon['id']


def _verify(read, result, receipt):
    # Replay joins original list, watch, create, cleanup and capture roles.
    # pylint: disable=too-many-locals
    require(receipt['kind'] in ('R12MemoryMembershipV1', CURRENT_KIND) and not receipt['errors'],
            'R12 API membership capture failed')
    run_id = result['run_id'].replace('-', '')
    before = analysis.decode(read('runtime-proof.json'))
    arm = result['resolved_inputs']['arm']
    runtime_owner = _locked_owner(read, result) if arm != 'runc-python' else None
    require(binding_matches(arm, before, analysis.decode(read('after.runtime-proof.json')),
                            runtime_owner=runtime_owner),
            'R12 membership native proof changed')
    worker, = [row for row in result['placements'] if row['role'] == 'worker']
    controller, = [int(vm) for vm in before['nodes'] if vm != str(worker['vm_id'])]
    name, uid = 'r12-'+run_id, before['job_uid']
    window = analysis.decode(read('memory-window.json'))
    cleanup = analysis.decode(read('cleanup.json'))
    pod_uids = window['pod_uids']
    require(window['job_uid'] == cleanup['job_uid'] == uid
            and cleanup['pod_uids'] == pod_uids and cleanup['absent'] is True
            and len(pod_uids) == len(set(pod_uids.values())) == len(before['pods']) == 10,
            'R12 membership native UID/cleanup differs')
    pods = {uid_: (pod, 'containerd://'+before['pods'][uid_]['container_id'])
            for pod, uid_ in pod_uids.items()}
    log = {}
    for line in read('commands.jsonl').splitlines():
        command = analysis.decode(line)
        label = command['receipt']
        require(label not in log and len(log) < 512, 'R12 membership command index differs')
        log[label] = command
    commands = receipt['commands']
    created, creation = _native(read, log, controller, commands['create'],
                                ['create', '-f', '-', '-o', 'json'])
    submitted = analysis.decode(created)
    created_version = _identity(submitted, 'jobs', name, uid, pods)['resourceVersion']
    _deleted, deletion = _native(read, log, controller, commands['delete'],
                                 ['delete', '--raw', RESOURCES['jobs'][0]+'/'+name, '-f', '-'])
    require(analysis.decode(read(deletion[0]+'.stdin')) == {'apiVersion': 'v1',
                'kind': 'DeleteOptions', 'propagationPolicy': 'Foreground',
                'preconditions': {'uid': uid}}, 'R12 membership delete precondition differs')
    phase_data = {phase: analysis.decode(read(phase+'.json')) for phase in memory_clock.PHASES}
    baseline, loaded = (_phase_fence(phase_data[phase], phase, receipt['owner_boot'])
                        for phase in memory_clock.PHASES)
    require(baseline[1] <= creation[1] < creation[2] <= loaded[0] < loaded[1] <= deletion[1]
            and not phase_data['baseline']['pod_uids']
            and phase_data['loaded']['pod_uids'] == pod_uids, 'R12 membership lifecycle differs')
    early_watches, loaded_lists = [], []
    for resource in RESOURCES:
        context = (name, uid, pods, worker['runtime_node'])
        lists, brackets, streams = _read_watches(read, log,
            (controller, run_id, resource), receipt)
        baseline_list, loaded_list, final_list = (brackets[key]
                                                  for key in ('baseline', 'loaded', 'final'))
        _before(baseline_list, creation)
        _before(creation, loaded_list)
        _before(final_list, deletion)
        require(baseline_list[2] <= baseline[0] and loaded_list[2] <= loaded[0]
                and loaded[1] <= final_list[1], 'R12 membership list is outside its phase fence')
        idle_stream, idle_watch = streams['baseline']
        loaded_stream, loaded_watch = streams['loaded']
        _before(deletion, loaded_watch)
        if receipt['kind'] == CURRENT_KIND:
            _before(creation, idle_watch)
            early_watches.append(idle_watch)
            loaded_lists.append(loaded_list)
        else:
            _before(deletion, idle_watch)
        verify_watch(idle_stream, resource, lists['baseline'], None, *context,
                     created_version=created_version if resource == 'jobs' else None)
        verify_watch(loaded_stream, resource, lists['loaded'], lists['final'], *context)
    for idle_watch in early_watches:
        for loaded_list in loaded_lists:
            _before(idle_watch, loaded_list)


def _read_watches(read, log, context, receipt):
    controller, run_id, resource = context
    lists, brackets, watches = {}, {}, {}
    for phase in (*memory_clock.PHASES, 'final'):
        binding = receipt['lists'][phase][resource]
        raw, bounds = _native(read, log, controller, binding,
                              ['get', '--raw', route(run_id, resource)])
        version, items = _listed(raw, resource)
        require(version == binding['version'], 'R12 membership copied list version differs')
        lists[phase] = items
        brackets[phase] = bounds
        if phase != 'final':
            watches[phase] = _native(read, log, controller, receipt['watches'][phase][resource],
                                     ['get', '--raw', route(run_id, resource, version)])
    return lists, brackets, watches


def replay(directory):
    """Verify API-observed membership separately from clock and scientific qualification."""
    report = {'status': 'held', 'idle_absence': False, 'loaded_running': None, 'holds': []}
    try:
        directory = Path(directory).absolute()
        result = result_bundle.load_result_bundle(directory)
        arm = result['resolved_inputs']['arm']
        require(10 in memory_densities(arm) and result['procedure_id'] == 'wasm_memory'
                and result['resolved_inputs'] == {
                    'arm': arm, 'pods': 10, 'pass': 'memory', 'sleep_time': 6000}
                and result['outcome']['status'] == 'succeeded'
                and result['workload_cleanup']['status'] == 'succeeded',
                'R12 membership control or cleanup differs')
        read = memory_clock._artifact_reader(directory, result)  # pylint: disable=protected-access
        require(ROLE in result['artifacts'], 'R12 membership receipt unavailable')
        _verify(read, result, analysis.decode(read(ROLE)))
        report.update(status='api_membership_verified', idle_absence=True, loaded_running=10)
    except (IndexError, AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    return report
