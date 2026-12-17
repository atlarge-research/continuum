"""Reproduce dense private R12 Metrics values from the exact decoder inputs."""

# Share the authenticated dense-native path and the original exact Go value projection.
# pylint: disable=protected-access
from collections import defaultdict
from pathlib import PurePosixPath

from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration.image_requirements import ImageDeclaration
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.wasm_memory import (
    dense_memory_replay, memory_clock, memory_operands, metrics_producer, producer_replay,
)
from modules.software.kube_kata import metrics
from modules.benchmarks import analysis

_MAX_SCRAPES = 64
_MAX_SELECTIONS = 2048
_MAX_400_SELECTIONS = 8192
_MAX_400_BODY = 512 * 1024
_SCRAPE_HOLDS = {
    'transport_error', 'response_status', 'body_read_error', 'body_limit',
    'compression_error', 'unbound_target', 'redirect_or_route_mismatch',
}
_SELECTION_STATES = {
    'recorded_pair', 'synthetic_previous', 'previous_unbound', 'point_scope_differs',
    'query_uid_differs',
}
_FAILURES = (*dense_memory_replay._FAILURES, EOFError, OverflowError, StopIteration)


def _scope(inputs, run):
    """Reconstruct the exact selected software image and normal registry mapping."""
    analysis.require(metrics.r12_capture_supported(run.arm, run.count),
                     'R12 dense private producer arm or density differs')
    lock = inputs.document('experiment.lock')['payload']
    settings, plan = lock['settings'], lock['plan']
    software, = (entry for entry in settings['software']['modules'] if entry['type'] == 'kube_kata')
    config = software['config']
    option = metrics.resolve_option(config['resource_metrics'])
    require = analysis.require
    require(metrics.r12_capture_pods(option) == run.count, 'R12 dense private producer absent')
    pin = config['image_pins']['metrics-server']
    metrics.validate_pin(pin['source_ref'], pin['config_digest'], option)
    phase, = (row for row in plan['phases'] if row['phase'] == 'software')
    declarations = tuple(ImageDeclaration(**{**row, 'target_vm_ids': tuple(row['target_vm_ids'])})
                         for row in phase['images'])
    declaration, = (row for row in declarations if row.role == 'metrics-server'
                    and row.owner == 'software.module:'+software['id'])
    require((declaration.source_ref, declaration.expected_config_digest, declaration.platform,
             set(declaration.target_vm_ids), declaration.local_name)
            == (pin['source_ref'], pin['config_digest'], 'linux/amd64', set(run.nodes),
                'metrics-server:v0.7.2'), 'R12 dense private declaration differs')
    provider = settings['provider']['config']
    port = analysis.integer(provider['registry_port'])
    namespace = provider.get('registry_namespace')
    invocation = inputs.document('infrastructure.invocation', 16*1024)
    require(invocation['kind'] == 'ContinuumInvocation' and 0 < port < 65536
            and invocation['registry_port'] == port
            and invocation['workspace'] == provider['base_path']
            and invocation.get('registry_namespace') == namespace,
            'R12 dense registry authority differs')
    trust = inputs.read('infrastructure.guest_known_hosts', 16*1024).decode('ascii').splitlines()
    ips = {run.controller.ip, run.worker.ip}
    require(len(trust) == 2 and {line.split()[0] for line in trust} == ips
            and ips <= set(invocation['reserved_ips']), 'R12 dense guest SSH pins differ')
    authority = f'127.0.0.1:{port}'
    destination = (SharedRegistry(authority, namespace, declarations).destination(declaration)
                   if namespace else declaration.local_name)
    leaf, _config = metrics.image_identity(option)
    reference = f"{authority}/{destination.rsplit(':', 1)[0]}@{leaf}"
    return reference, option


def _endpoint(inputs, ledger, run):
    """Require every authenticated Node list to retain the same worker endpoint."""
    args = [*memory_clock.KUBE, 'get', 'nodes', '-o', 'json']
    worker_name = run.worker.name.replace('_', '')
    ports = set()
    for label, row in ledger.items():
        if row['argv'] != args:
            continue
        rows = analysis.decode(inputs.native(ledger, label, run.controller, args))['items']
        worker, = (row for row in rows if row['metadata']['name'] == worker_name)
        ports.add(analysis.integer(worker['status']['daemonEndpoints']['kubeletEndpoint']['Port']))
    analysis.require(len(ports) == 1, 'R12 dense worker kubelet port changed')
    port = next(iter(ports))
    analysis.require(0 < port < 65536, 'R12 dense worker kubelet port differs')
    return f'https://{run.worker.ip}:{port}/metrics/resource'


def _snapshot(call, run, reference, option, snapshot):
    """Authenticate one process-mounted reader and its exact original command."""
    source, observed = metrics_producer.inspect_producer(
        call, run.controller, run.worker, reference, option)
    require = analysis.require
    require(source == run.worker, 'R12 dense private producer is outside the worker')
    identity = {**observed, **run.nodes[source.vm_id]}
    limit = call.prefix_limit
    request = canonical_json({'boot_id': identity['boot_id'], 'pid': identity['pid'],
        'mount': identity['mount'], 'filename': PurePosixPath(identity['path']).name,
        'limit': limit})
    raw = call(source, metrics_producer.PREFIX_COMMAND, payload=request)
    native, body = metrics_producer.decode_prefix(
        raw, identity['boot_id'], identity['pid'], limit=limit)
    frame = snapshot['frame']
    start, stop = (analysis.integer(value) for value in frame['owner_raw_ns'])
    merged = {**identity, **{key: native[key] for key in ('start_ticks', 'writer_fd',
                                                         'device', 'inode')}}
    require(0 < start <= stop and frame['owner_boot_id']
            and frame == {**native, 'command': call.last, 'owner_boot_id': frame['owner_boot_id'],
                          'owner_raw_ns': [start, stop]}
            and snapshot['producer'] == merged, 'R12 dense producer snapshot differs')
    return metrics_producer.Snapshot(merged, frame, body)


class _ProducerCommands:
    """Consume the private command ledger in native execution order."""

    def __init__(self, inputs, prefix_limit):
        self.inputs = inputs
        self.prefix_limit = prefix_limit
        records = [analysis.decode(line) for line in inputs.read('producer-commands.jsonl')
                   .splitlines()]
        labels = [f'producer-command-{number:04d}' for number in range(1, len(records)+1)]
        analysis.require(0 < len(records) <= metrics_producer.COMMAND_LIMIT
                         and [row['receipt'] for row in records] == labels,
                         'R12 dense producer command ledger differs')
        self.ledger = dict(zip(labels, records, strict=True))
        self.remaining = iter(labels)
        self.last = None

    def __call__(self, guest, args, *, payload=None):
        self.last = next(self.remaining)
        analysis.require(set(self.ledger[self.last]) == {'receipt', 'vm_id', 'argv', 'returncode'},
                         'R12 dense producer command reported a capture failure')
        if payload is None:
            return self.inputs.native(self.ledger, self.last, guest, args)
        analysis.require(tuple(args) == metrics_producer.PREFIX_COMMAND,
                         'R12 dense larger stream used outside its mounted read')
        return self.inputs.native(self.ledger, self.last, guest, args, payload=payload,
                                  cap=self.prefix_limit+4097)

    def verify_consumed(self):
        """Require the whole captured command ledger to have been replayed."""
        analysis.require(next(self.remaining, None) is None,
                         'R12 dense producer command ledger has unconsumed rows')


def _prefixes(inputs, run, phases, capture, *, reference, option):
    """Verify the two native windows enclose the same growing worker ledger."""
    require = analysis.require
    limit = (metrics_producer.DENSE_400_PREFIX_LIMIT if run.dense_400
             else metrics_producer.DENSE_PREFIX_LIMIT)
    require(capture['kind'] == 'R12DenseMetricsProducerSelectionV1'
            and capture['prefix_limit'] == limit
            and capture['capture_status'] == 'captured' and capture['errors'] == []
            and all(capture[key] is False for key in ('http_attribution_qualified',
                     'producer_clock_qualified', 'scientific_qualified'))
            and set(capture['snapshots']) == {'before', 'after'},
            'R12 dense private producer capture is held')
    command = _ProducerCommands(inputs, limit)
    before, after = (_snapshot(command, run, reference, option, capture['snapshots'][stage])
                     for stage in ('before', 'after'))
    command.verify_consumed()
    metrics_producer.verify_prefix_growth(before, after)
    idle, loaded = phases['baseline'], phases['loaded']
    require(before.evidence['owner_boot_id'] == idle['owner'] == loaded['owner']
            == after.evidence['owner_boot_id']
            and before.evidence['owner_raw_ns'][1] <= idle['bounds'][0]
            < loaded['bounds'][1] <= after.evidence['owner_raw_ns'][0]
            and before.evidence['raw_ns'][1] <= after.evidence['raw_ns'][0],
            'R12 dense producer clocks do not bracket both phases')
    return before, after


def _scrape(row, identity, endpoint, ordinal, *, dense_400=False):
    """Verify phase-independent scrape custody and retain observed failures."""
    require = analysis.require
    status = row['status']
    start, end = (analysis.integer(row[key]) for key in ('request_time_ns', 'observed_time_ns'))
    marker = ordinal == _MAX_SCRAPES+1
    bound_uid = row['node_uid'] == identity['node_uid']
    unbound_uid = row['node_uid'] == '' and status in ('unbound_target', 'record_limit')
    require(ordinal <= _MAX_SCRAPES+1 and analysis.integer(row['ordinal']) == ordinal
            and row['node'] == identity['node'] and (bound_uid or unbound_uid)
            and 0 < start <= end and (marker == (status == 'record_limit')),
            'R12 dense scrape ledger identity, limit or order differs')
    route = row.get('endpoint')
    if status in ('record_limit', 'unbound_target'):
        require(route is None, 'R12 dense unbound scrape reports an endpoint')
    else:
        require(route == endpoint, 'R12 dense scrape route differs')
    if status == 'decoder_input':
        if dense_400:
            return producer_replay._decode_input(row, endpoint, body_limit=_MAX_400_BODY)
        return producer_replay._decode_input(row, endpoint)
    require((marker or status in _SCRAPE_HOLDS) and row['decoder_input_bytes'] == 0
            and not ({'decoder_input_gzip', 'decoder_input_sha256'} & row.keys()),
            'R12 dense failed scrape shape differs')
    return None


def _selection(row, scrapes, identity):
    """Verify each referenced decoder input predates the selection in the same stream."""
    require = analysis.require
    status = row['status']
    node = row['kind'] == 'NodeMetrics'
    require(status in _SELECTION_STATES and row['kind'] in ('NodeMetrics', 'PodMetrics')
            and (not node or (row['name'] == identity['node'] and not row.get('namespace')
                              and not row.get('container'))),
            'R12 dense storage selection identity differs')
    latest, previous = row['latest']['decoder_input'], row['previous'].get('decoder_input')
    require((status == 'query_uid_differs'
             or (previous is None) == (status == 'previous_unbound'))
            and (status != 'synthetic_previous' or previous == latest),
            'R12 dense storage previous operand differs')
    for ref in (latest, previous):
        if ref is None:
            continue
        source = scrapes.get(analysis.integer(ref['ordinal']))
        require(source is not None and ref['node_uid'] == source['node_uid']
                and ref['sha256'] == source['decoder_input_sha256'],
                'R12 dense storage reference is missing, changed or forward')
    return producer_replay._selection_key(row)


def _decode_ledger(after, endpoint, *, dense_400=False):
    """Decode the independent bounded scrape and selection streams in one writer."""
    identity = after.identity
    normal, selections, gaps = {}, defaultdict(list), []
    scrape_count, selection_count = 0, 0
    maximum_selections = _MAX_400_SELECTIONS if dense_400 else _MAX_SELECTIONS
    selection_marker, file_marker = False, False
    lines = after.body.splitlines()
    for index, line in enumerate(lines, 1):
        row = analysis.decode(line)
        kind = row.get('kind')
        if kind == 'metrics_selection':
            selection_count += 1
            analysis.require(not selection_marker and selection_count <= maximum_selections
                             and analysis.integer(row['selection_ordinal']) == selection_count,
                             'R12 dense storage selection order differs')
            item = row['selection']
            selections[_selection(item, normal, identity)].append((selection_count, item))
            continue
        if kind == 'metrics_selection_limit':
            analysis.require(not selection_marker and selection_count == maximum_selections
                             and set(row) == {'kind'}, 'R12 dense selection limit misplaced')
            selection_marker = True
            continue
        if kind == 'metrics_capture_limit':
            analysis.require(dense_400 and index == len(lines) and set(row) == {'kind'},
                             'R12 dense capture file limit misplaced')
            file_marker = True
            continue
        analysis.require(kind is None, 'R12 dense producer record kind differs')
        scrape_count += 1
        decoded = _scrape(row, identity, endpoint, scrape_count, dense_400=dense_400)
        if decoded is not None:
            normal[scrape_count] = decoded
        else:
            gaps.append(row)
    report = {
        'decoder_inputs': len(normal), 'selections': selection_count,
        'selection_limit': selection_marker, 'scrape_gaps': gaps,
    }
    if dense_400:
        report['file_limit'] = file_marker
    return normal, selections, report


def replay(directory, *, include_operands=False):
    """Reproduce the exact private values, retaining scoped holds and discrete windows."""
    # Keep the raw custody and scientific limitations explicit in this diagnostic.
    report = {'kind': 'R12DenseProducerReplayV1', 'status': 'held', 'holds': [], 'phases': {},
              'continuous_coverage': False, 'http_request_identity_qualified': False,
              'scientific_qualified': False}
    try:
        inputs, run, ledger, phases, _checks, created, _submission, _deletion = (
            dense_memory_replay._authenticate(directory, allow_private_400=True))
        report.update(run_id=inputs.result['run_id'], native_bound_pods=len(created))
        reference, option = _scope(inputs, run)
        capture = inputs.document(metrics_producer.DENSE_ROLE, metrics_producer.DENSE_RESERVE)
        report['capture'] = {'status': capture['capture_status'], 'errors': capture['errors']}
        before, after = _prefixes(inputs, run, phases, capture, reference=reference, option=option)
        endpoint = _endpoint(inputs, ledger, run)
        scrapes, selected, ledger_report = _decode_ledger(after, endpoint, dense_400=run.dense_400)
        report.update(producer=after.identity, endpoint=endpoint, ledger=ledger_report,
                      snapshots={'before': before.evidence, 'after': after.evidence})
        worker = {'vm_id': run.worker.vm_id, 'runtime_node': run.worker.name.replace('_', '')}
        for name, phase in phases.items():
            exact = producer_replay._phase(inputs.read, inputs.result, worker, name,
                data=phase['data'], clock_report=phase['provisional'], inputs=scrapes,
                selected=selected, created=created)
            report['phases'][name] = exact
            exact['sample_stop_reason'] = phase['sample_stop_reason']
            if phase['sample_stop_reason'] is not None:
                report['holds'].append(f'R12 dense {name} sampling stopped at its reserve')
            if min(exact['distinct_joint_points'].values()) < 2:
                report['holds'].append(f'R12 dense {name} lacks repeated jointly enclosed points')
        if ledger_report['selection_limit'] or ledger_report['scrape_gaps']:
            report['holds'].append('R12 dense producer ledger retains capture gaps')
        if ledger_report.get('file_limit'):
            report['holds'].append('R12 dense producer capture reached its file limit')
        if not report['holds']:
            if include_operands:
                report['operands'] = memory_operands._rows(inputs.result,
                    {name: phase['data'] for name, phase in phases.items()},
                    report['phases'], run.uid)
            report['status'] = 'discrete_windows_matched'
    except _FAILURES as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    return report
