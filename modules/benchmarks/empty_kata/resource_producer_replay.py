"""Authenticate the dual-node Metrics receipt and its measured R04 phase."""

# The R04 readers share an authenticated bundle and independently bounded projections.
# pylint: disable=protected-access
import ipaddress
from pathlib import PurePosixPath
import re
from types import SimpleNamespace

from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration import resolved_lock
from input.configuration.image_requirements import ImageDeclaration
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.empty import clock
from modules.benchmarks.empty_kata import resource_producer, timing_inputs, trace
from modules.benchmarks.empty_kata.descriptor import IMAGE_PIN, OPTIONS
from modules.benchmarks.empty_kata.runtime import _clock_witness_scope
from modules.benchmarks.image_classification.runtime import _delete_options, _uid
from modules.benchmarks.wasm_memory import metrics_producer
from modules.software.kube_kata import artifact, metrics
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.benchmarks import analysis

READ_CAP = 24 * 1024 * 1024
KUBE = ('/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s')
COMMAND_NAME = re.compile(r'command-[0-9]{4}\Z')


def _benchmark_scope(receipt, selection, phases, roles, *, witness_sha256=None):
    """Verify the locked benchmark execution and its sole exact workload image."""
    options = {**OPTIONS, 'applications_per_worker': 100}
    result_options = (options if witness_sha256 is None else
                      {**options, 'clock_witness_sha256': witness_sha256})
    vms = sorted(roles.values())
    trace.require(selection['type'] == 'empty_kata' and selection['resolved_vm_ids'] == vms
                  and selection['config'] == {**options, 'image_pins': {'worker': IMAGE_PIN}}
                  and receipt['resolved_inputs'] == result_options,
                  'R04 locked benchmark inputs differ')
    phase, = (row for row in phases if row['phase'] == 'benchmark')
    trace.require(phase['actions'] == [{
        'kind': 'module_invocation', 'owner_kind': 'benchmark', 'owner_type': 'empty_kata',
        'owner_id': selection['id'], 'participant_capability': None, 'vm_ids': vms}],
        'R04 locked benchmark action differs')
    image, = phase['images']
    trace.require(image == {
        'owner': 'benchmark.stage:'+selection['id'], 'role': 'worker',
        'source_ref': IMAGE_PIN['source_ref'], 'local_name': 'kata-empty-one',
        'target_vm_ids': [roles['worker']], 'platform': 'linux/amd64',
        'expected_config_digest': IMAGE_PIN['config_digest']},
        'R04 locked benchmark image differs')


def _scope(inputs):
    """Recover the exact enabled software and staged destination from the portable lock."""
    receipt = inputs.receipt
    require = trace.require
    require(receipt['procedure_id'] == 'empty_kata'
            and receipt['resolved_inputs']['applications_per_worker'] == 100,
            'Expected the R04 hundred-Pod result')
    document = analysis.decode(inputs.lock())
    lock = document['payload']
    require(document['kind'] == resolved_lock._KIND
            and analysis.integer(document['schema_version']) == resolved_lock._VERSION
            and isinstance(lock, dict)
            and analysis.sha(canonical_json(lock)) == document['payload_sha256'],
            'R04 locked experiment envelope differs')
    settings, plan = lock['settings'], lock['plan']
    software, = settings['software']['modules']
    config = software['config']
    option = metrics.resolve_option(config['resource_metrics'])
    require(software['type'] == 'kube_kata' and option.get('r04_selection_capture') is True
            and (config['runtime'], config['runtime_filesystem']) == ('kata-qemu', 'overlayfs'),
            'R04 private option or Kata runtime differs')
    pin = config['image_pins']['metrics-server']
    metrics.validate_pin(pin['source_ref'], pin['config_digest'], option)
    provider = settings['provider']['config']
    run = settings['run']
    require(settings['provider']['name'] == 'qemu' and provider['cpu_pin'] is True
            and provider['delete_on_exit'] is True and provider['guest_release'] == '22.04'
            and not provider.get('netperf', False)
            and not settings['infrastructure']['network']['emulation']
            and run['required_prior_phase'] is None and run['prepare_for_resume'] is False
            and run['targets'] == plan['targets'] == ['infrastructure', 'software', 'benchmark'],
            'Expected the fresh R04 QEMU route')
    machines = settings['infrastructure']['resources']
    require(len(machines) == 2 and all(row['tier'] == 'cloud'
            and (row['spec']['cores'], row['spec']['memory_gb'], row['spec']['cpu_quota'])
            == (8, 64, 1) for row in machines),
            'R04 private guest cohort differs')
    roles = {row['tags']['role']: analysis.integer(row['vm_id']) for row in machines}
    require(set(roles) == {'controller', 'worker'} and len(set(roles.values())) == 2,
            'R04 private guest roles differ')
    require(software['resolved_vm_ids'] == sorted(roles.values()),
            'R04 locked software assignments differ')
    witness_sha256 = None
    if 'clock_witness' in config:
        witness_sha256 = artifact.resolve_clock_witness(config['clock_witness'])['sha256']
        _clock_witness_scope(config, 100, provider, tuple(run['targets']))
    _benchmark_scope(receipt, settings['benchmark'], plan['phases'], roles,
                     witness_sha256=witness_sha256)
    software_phase, = (phase for phase in plan['phases'] if phase['phase'] == 'software')
    declarations = tuple(ImageDeclaration(**{**item, 'target_vm_ids': tuple(item['target_vm_ids'])})
                         for item in software_phase['images'])
    owner = 'software.module:'+software['id']
    declaration, = (row for row in declarations
                    if row.role == 'metrics-server' and row.owner == owner)
    require((declaration.source_ref, declaration.expected_config_digest, declaration.platform,
             set(declaration.target_vm_ids), declaration.local_name)
            == (pin['source_ref'], pin['config_digest'], 'linux/amd64', set(roles.values()),
                'metrics-server:v0.7.2'), 'R04 private image declaration differs')
    port = analysis.integer(provider['registry_port'])
    require(0 < port < 65536, 'R04 private registry port differs')
    authority = f'127.0.0.1:{port}'
    namespace = provider.get('registry_namespace')
    destination = (SharedRegistry(authority, namespace, declarations).destination(declaration)
                   if namespace else declaration.local_name)
    reference = (f"{authority}/{destination.rsplit(':', 1)[0]}"
                 f"@{declaration.source_manifest_digest}")
    invocation = inputs.document('infrastructure.invocation')
    require(invocation['registry_port'] == port
            and invocation.get('registry_namespace') == namespace,
            'R04 private registry authority differs')
    pins = inputs.read('infrastructure.guest_known_hosts', 16*1024).decode('ascii').splitlines()
    ips = {line.split()[0] for line in pins}
    require(len(pins) == len(ips) == 2 and ips <= set(invocation['reserved_ips']),
            'R04 private guest addresses differ')
    ready = inputs.document('runtime-proof.json')['nodes']
    require(set(ready) == {str(vm_id) for vm_id in roles.values()}, 'R04 native Nodes differ')
    placement, = (row for row in receipt['placements'] if row['role'] == 'worker')
    require(placement['vm_id'] == roles['worker'], 'R04 worker placement differs')
    return roles, ready, placement['runtime_node'], ips, reference, option


def _ledger(inputs):
    lines = inputs.read('commands.jsonl', 5*1024*1024).splitlines()
    trace.require(0 < len(lines) <= 2048, 'R04 producer command count differs')
    commands = [analysis.decode(line) for line in lines]
    labels = [item['receipt'] for item in commands]
    trace.require(all(COMMAND_NAME.fullmatch(label) for label in labels)
                  and labels == sorted(set(labels)), 'R04 producer command order differs')
    return {row['receipt']: row for row in commands}


class SnapshotCommands:
    """Replay each consumed native response using its full command attribution."""

    def __init__(self, inputs, ledger, attempts):
        trace.require(isinstance(attempts, list) and len(attempts) == 8,
                      'R04 producer snapshot command count differs')
        self.inputs = inputs
        self.ledger = ledger
        self.attempts = iter(attempts)
        self.first = attempts[0]['command']
        self.last = attempts[-1]['command']
        labels = [row['command'] for row in attempts]
        trace.require(all(COMMAND_NAME.fullmatch(label) for label in labels)
                      and [int(label[8:]) for label in labels]
                      == list(range(int(self.first[8:]), int(self.last[8:])+1)),
                      'R04 producer snapshot command range differs')

    def call(self, guest, arguments, *, payload=None):
        """Check one real invocation pin and return its authenticated bounded stdout."""
        attempt = next(self.attempts)
        label = attempt['command']
        native = self.ledger[label]
        expected = {'receipt': label, 'vm_id': guest.vm_id, 'argv': list(arguments),
                    'returncode': 0}
        suffixes = ('stdout', 'stderr') if payload is None else ('stdin', 'stdout', 'stderr')
        streams = {suffix: 'benchmark/'+label+'.'+suffix for suffix in suffixes}
        trace.require(canonical_json(native) == canonical_json(expected)
                      and canonical_json(attempt) == canonical_json({
            'command': label, 'vm_id': guest.vm_id, 'argv': list(arguments),
            'command_succeeded': True, 'streams': streams}), 'R04 producer native route differs')
        trace.require(all(self.inputs.artifacts[label+'.'+suffix]['path'] == path
                          for suffix, path in streams.items()), 'R04 producer stream path differs')
        error = self.inputs.read(label+'.stderr', resource_producer.AUX_STREAM_LIMIT)
        trace.require(not error or (arguments[0] == KUBE[0] and
                      accept_kubectl_trace_stderr(error)), 'R04 producer native stderr differs')
        if payload is not None:
            trace.require(self.inputs.read(label+'.stdin', 4096) == payload,
                          'R04 private mounted request differs')
        cap = (resource_producer.AUX_STREAM_LIMIT if payload is None
               else resource_producer.PREFIX_STREAM_LIMIT)
        return self.inputs.read(label+'.stdout', cap)

    def routes(self, roles, identities, worker_name, ips):
        """Rebind both ready Nodes to their scoped address, port, UID and guest boot."""
        controller = SimpleNamespace(vm_id=roles['controller'])
        native = analysis.decode(self.call(controller, (*KUBE, 'get', 'nodes', '-o', 'json')))
        pair = native['items']
        worker, = (row for row in pair if row['metadata']['name'] == worker_name)
        controller_node, = (row for row in pair if row is not worker)
        runtime_class = analysis.decode(self.call(controller, (
            *KUBE, 'get', 'runtimeclass', 'kata-qemu', '-o', 'json')))
        trace.require(runtime_class['handler'] == 'kata-qemu', 'R04 private RuntimeClass differs')
        routes = {}
        for role, row in (('controller', controller_node), ('worker', worker)):
            vm_id = roles[role]
            metadata, status = row['metadata'], row['status']
            name = metadata['name']
            identity = {'node_uid': metadata['uid'], 'boot_id': status['nodeInfo']['bootID']}
            ready = any(row['type'] == 'Ready' and row['status'] == 'True'
                        for row in status['conditions'])
            trace.require(identities[str(vm_id)] == identity and ready
                          and all(_uid(value) for value in identity.values()),
                          'R04 private Ready Node differs')
            address, = (item['address'] for item in status['addresses']
                        if item['type'] == 'InternalIP')
            address = str(ipaddress.IPv4Address(address))
            port = analysis.integer(status['daemonEndpoints']['kubeletEndpoint']['Port'])
            trace.require(address in ips and 0 < port < 65536 and name not in routes,
                          'R04 private kubelet route differs')
            routes[name] = {'role': role, 'vm_id': vm_id, 'address': address, **identity,
                            'endpoint': f'https://{address}:{port}/metrics/resource'}
        trace.require({row['address'] for row in routes.values()} == ips,
                      'R04 private kubelet addresses differ')
        return routes


def _snapshot(commands, routes, reported, reference, option):
    guests = {row['role']: SimpleNamespace(name=name, vm_id=row['vm_id'])
              for name, row in routes.items()}
    guest, identity = metrics_producer.inspect_producer(
        commands.call, guests['controller'], guests['worker'], reference, option)
    node = {key: routes[guest.name][key] for key in ('node_uid', 'boot_id')}
    payload = canonical_json({'boot_id': node['boot_id'], 'pid': identity['pid'],
        'mount': identity['mount'], 'filename': PurePosixPath(metrics.R04_CAPTURE_PATH).name,
        'limit': metrics_producer.PREFIX_LIMIT})
    raw = commands.call(guest, ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                                metrics_producer.READ_PREFIX), payload=payload)
    frame, body = metrics_producer.decode_prefix(raw, node['boot_id'], identity['pid'])
    expanded = {**identity, **node,
                **{key: frame[key] for key in ('start_ticks', 'writer_fd', 'device', 'inode')}}
    evidence = reported['frame']
    start, end = (analysis.integer(value) for value in evidence['owner_raw_ns'])
    trace.require(0 < start <= end and _uid(evidence['owner_boot_id'])
                  and evidence == {**frame, 'owner_boot_id': evidence['owner_boot_id'],
                                   'owner_raw_ns': [start, end]}
                  and reported['producer'] == expanded and reported['command'] == commands.last
                  and next(commands.attempts, None) is None, 'R04 producer stored frame differs')
    return metrics_producer.Snapshot(expanded, evidence, body)


def _prefixes(inputs, ledger, report):
    roles, identities, worker, ips, reference, option = _scope(inputs)
    trace.require(report['kind'] == resource_producer.KIND
                  and report['capture_status'] == 'captured' and report['errors'] == []
                  and set(report['snapshots']) == set(report['attempts']) == {'before', 'after'},
                  'R04 acquisition is absent or held')
    snapshots, bound_routes, ranges = {}, None, {}
    for stage in ('before', 'after'):
        commands = SnapshotCommands(inputs, ledger, report['attempts'][stage])
        routes = commands.routes(roles, identities, worker, ips)
        if bound_routes is not None:
            trace.require(routes == bound_routes, 'R04 private kubelet routes changed')
        bound_routes = routes
        snapshots[stage] = _snapshot(
            commands, routes, report['snapshots'][stage], reference, option)
        ranges[stage] = (commands.first, commands.last)
    before, after = (snapshots[stage] for stage in ('before', 'after'))
    metrics_producer.verify_prefix_growth(before, after)
    trace.require(ranges['before'][1] < ranges['after'][0]
                  and before.evidence['owner_boot_id'] == after.evidence['owner_boot_id']
                  and before.evidence['owner_raw_ns'][1] <= after.evidence['owner_raw_ns'][0]
                  and before.evidence['raw_ns'][1] <= after.evidence['raw_ns'][0],
                  'R04 producer acquisition order or owner boot differs')
    return snapshots, bound_routes, ranges


def _cleanup(inputs, ledger, job, controller):
    """Verify the measured deletion request and response in the controller ledger."""
    name, uid = (job['metadata'][key] for key in ('name', 'uid'))
    argv = [*KUBE, 'delete', '--raw', '/apis/batch/v1/namespaces/default/jobs/'+name, '-f', '-']
    deletion, = (row for row in ledger.values() if row['argv'] == argv)
    label = deletion['receipt']
    error = inputs.read(label+'.stderr', 256*1024)
    response = analysis.decode(inputs.read(label+'.stdout', 64*1024))
    observed_uid = (response['metadata']['uid'] if response['kind'] == 'Job'
                    else response.get('details', {}).get('uid'))
    trace.require(analysis.integer(deletion['vm_id']) == controller
                  and analysis.integer(deletion['returncode']) == 0
                  and (not error or accept_kubectl_trace_stderr(error))
                  and inputs.read(label+'.stdin', 4096) == canonical_json(_delete_options(uid))
                  and observed_uid == uid and (response['kind'] == 'Job'
                       or (response['kind'], response['status']) == ('Status', 'Success'))
                  and inputs.document('measured.cleanup.json')['job_uid'] == uid
                  and inputs.receipt['workload_cleanup']['status'] == 'succeeded',
                  'R04 measured deletion identity or result differs')
    return label


def _outer_clock_fences(inputs, artifact, routes, owner):
    """Recover fences around both closed V3 clocks in the owner RAW domain."""
    trace.require(artifact['kind'] == timing_inputs.RESOURCE_CLOCK_CUTOFF_KIND
                  and artifact['errors'] == []
                  and set(artifact['clock_files']) == {
                      f"node-{route['vm_id']}" for route in routes.values()},
                  'R04 V3 resource closure differs')
    first, last = [], []
    for route in routes.values():
        name = f"node-{route['vm_id']}"
        role = 'resource-clock-'+name+'.json'
        raw = inputs.read(role, clock.CAP)
        sealed = inputs.artifacts[role]
        trace.require(artifact['clock_files'][name] == {'path': sealed['path'],
                      'bytes': len(raw), 'sha256': sealed['sha256'][7:]},
                      'R04 V3 resource clock receipt differs')
        observer = analysis.validate_causal_clock(analysis.decode(raw),
            inputs.receipt['run_id'].replace('-', ''), name, resource=True)
        trace.require(observer['reference']['boot_id'] == owner
                      and all(observer[key] == route[key] for key in ('node_uid', 'boot_id')),
                      'R04 V3 resource clock boot or Node differs')
        first.append(observer['samples'][0]['before_ns'])
        last.append(observer['samples'][-1]['after_ns'])
    return min(first), max(last)


def _phase(inputs, ledger, report, *, snapshots, routes, ranges, coverage):
    """Bind the prefix acquisitions to original resource and Job lifecycle evidence."""
    require = trace.require
    timing = inputs.document('timing-inputs.json')
    require(timing_inputs.successor_source(SimpleNamespace(source=timing['source'])),
            'R04 V3 successor source not authenticated')
    require(inputs.receipt['deployment_teardown']['status'] == 'succeeded',
            'R04 deployment teardown is held')
    resources = coverage['resource_replay']
    owner = resources['owner_boot_id']
    source = resources['clock_window']
    require(source['historical_cutoff']['status'] == 'right_edge_observed'
            and source['measured_completion']['owner_enclosed']
            and all(row['owner_enclosed'] for row in source['samples']),
            'R04 V3 owner fences or historical cutoff are held')
    clock_role = timing_inputs.RESOURCE_CLOCK_ROLE
    require(report['resource_clock'] == inputs.artifacts[clock_role]['path']
            and report['resource_inputs'] == inputs.artifacts['resource-inputs.json']['path'],
            'R04 acquired resource references differ')
    clock_receipt = analysis.decode(inputs.read(clock_role, 32*1024))
    outer_start, outer_end = _outer_clock_fences(inputs, clock_receipt, routes, owner)
    before, after = (snapshots[stage].evidence for stage in ('before', 'after'))
    samples = resources['samples']
    require(samples and before['owner_boot_id'] == after['owner_boot_id'] == owner
            and before['owner_raw_ns'][1] <= min(outer_start, samples[0]['owner_before_ns'])
            and max(outer_end, samples[-1]['owner_after_ns']) <= after['owner_raw_ns'][0],
            'R04 producer acquisitions do not enclose the resource observers and samples')
    controller, = (route['vm_id'] for route in routes.values() if route['role'] == 'controller')
    job = inputs.document('measured.completed.json')['job']
    deletion = _cleanup(inputs, ledger, job, controller)
    creation_line = analysis.integer(coverage['submission']['command']['line'])
    require(0 < creation_line <= len(ledger), 'R04 measured create line differs')
    creation = tuple(ledger)[creation_line-1]
    completion = source['measured_completion']['command']
    labels = [row['receipt'] for sample in samples for row in sample['commands']]
    ordinal_anchors = [creation, completion, *labels]
    recheck = clock_receipt['cutoff']['job_recheck']
    if recheck is not None:
        ordinal_anchors.append(recheck['command'])
    require(all(label in ledger and ranges['before'][1] < label < ranges['after'][0]
                for label in ordinal_anchors) and creation < completion
            and ranges['after'][1] < deletion,
            'R04 producer commands do not surround the measured Job and resource acquisitions')
    return {'status': 'resource_bracketed', 'owner_boot_id': owner,
            'observer_outer_fences_owner_raw_ns': [outer_start, outer_end],
            'create_command': creation, 'completion_command': completion,
            'cutoff_command': (recheck or {}).get('command'),
            'delete_command': deletion, 'sample_count': len(samples)}


def replay(directory):
    """Check exact producer and phase identity without inferring individual requests."""
    result = {'kind': 'R04MetricsProducerReplayV1', 'status': 'held',
              'phase': {'status': 'held'}, 'holds': [],
              'http_attribution_qualified': False, 'scientific_qualified': False}
    failures = (OSError, AssertionError, AttributeError, KeyError, TypeError, ValueError,
                StopIteration, IndexError, RecursionError)
    try:
        source = trace._R04Inputs(directory)
        inputs = source.projection(READ_CAP)
        result['run_id'] = inputs.receipt['run_id']
        report = analysis.decode(inputs.read(resource_producer.ROLE, 128*1024))
        ledger = _ledger(inputs)
        snapshots, routes, ranges = _prefixes(inputs, ledger, report)
        result.update(status='producer_authenticated', producer=snapshots['after'].identity,
                      nodes=routes, snapshots={name: snap.evidence
                                               for name, snap in snapshots.items()})
    except failures as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
        return result
    try:
        coverage = trace._r04_coverage(source)
        result['phase'] = _phase(inputs, ledger, report, snapshots=snapshots, routes=routes,
                                 ranges=ranges, coverage=coverage)
    except failures as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result
