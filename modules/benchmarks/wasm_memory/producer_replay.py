"""Verify private R12 producer captures and replay ten-Pod memory results."""

# The other Wasm readers provide the same bounded artifact/command primitives.
# pylint: disable=protected-access,unidiomatic-typecheck
import base64
from collections import defaultdict
from fractions import Fraction
import gzip
from io import BytesIO
import math
from pathlib import PurePosixPath
import re
import zlib

from infrastructure.pinned_image_registry import SharedRegistry
from input.configuration.image_requirements import ImageDeclaration
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.kubernetes_metrics import positive_quantity
from modules.benchmarks.wasm_memory import (
    memory_clock, memory_operands, metrics_producer, replay as native_replay,
)
from modules.benchmarks.wasm_memory.descriptor import private_memory_supported
from modules.software.kube_kata import metrics
from modules.benchmarks import analysis

_FAILURES = (AttributeError, EOFError, IndexError, KeyError, OSError, OverflowError, TypeError,
             ValueError, RecursionError, StopIteration, zlib.error)
_MAX_SELECTIONS = {10: 1024, 100: 2048, 400: 8192}
_MAX_SCRAPES = 64
_MAX_400_BODY = 512 * 1024
_SCRAPE_HOLDS = {
    'transport_error', 'response_status', 'body_read_error', 'body_limit',
    'compression_error', 'unbound_target', 'redirect_or_route_mismatch',
}
_SECOND = 10**9
_MILLISECOND = 10**6
_BODY_LIMIT = 128*1024
_SELECTION_FIELDS = {'kind', 'selection_ordinal', 'selection'}
_SELECTION_STATES = {
    'recorded_pair', 'synthetic_previous', 'previous_unbound', 'point_scope_differs',
    'query_uid_differs',
}
_CPU = 'cpu_usage_seconds_total'
_MEMORY = 'memory_working_set_bytes'
_START = 'container_start_time_seconds'
_NATIVE_ROUTE = ('sudo', '-n', 'crictl', 'inspect', '-o', 'json')
_SELECTED_METRICS = {'node_'+_CPU, 'node_'+_MEMORY, 'container_'+_CPU,
                     'container_'+_MEMORY, _START}
_LABELS = re.compile(r'(container|namespace|pod)="([a-z0-9.-]+)"')


def _series(body, request_ns):
    """Retain the selected Prometheus operands, timestamp path and native order."""
    series = {}
    for index, line in enumerate(body.decode('ascii').splitlines(), 1):
        if not line or line.startswith('#'):
            continue
        token, *fields = line.split()
        name, _, labels = token.partition('{')
        if name not in _SELECTED_METRICS:
            continue
        identity = ('', '', '')
        if name.startswith('node_'):
            analysis.require(not labels, 'R12 decoder Node series contains labels')
        else:
            matches = _LABELS.findall(labels)
            values = dict(matches)
            analysis.require(labels.endswith('}') and len(matches) == len(values) == 3
                and ','.join(f'{key}="{value}"' for key, value in matches) == labels[:-1],
                'R12 decoder source labels differ')
            identity = tuple(values[key] for key in ('namespace', 'pod', 'container'))
        analysis.require(len(fields) in (1, 2)
                         and (len(fields) == 1 or fields[1].isdecimal()),
                         'R12 decoder source timestamp shape differs')
        measured = float(fields[0])
        analysis.require(math.isfinite(measured) and measured >= 0,
                         'R12 decoder source value is invalid')
        timestamp = analysis.integer(int(fields[1])*_MILLISECOND) if len(fields) == 2 else None
        analysis.require(timestamp is None or timestamp > 0, 'R12 decoder source timestamp differs')
        key = (name, *identity)
        analysis.require(key not in series, 'R12 duplicate decoder source series')
        fallback = request_ns//_MILLISECOND*_MILLISECOND
        series[key] = (measured, timestamp, fallback if timestamp is None else timestamp, index)
    return series


def _decoder_point(series, namespace, pod, container):
    identity = (namespace, pod, container)
    scope = 'container_' if namespace else 'node_'
    cpu, memory = (series[(scope+name, *identity)] for name in (_CPU, _MEMORY))
    start = int(series[(_START, *identity)][0]*_SECOND) if namespace else 0
    # Both decoder handlers assign Timestamp. The later native line wins.
    final = max(cpu, memory, key=lambda row: row[3])
    return ({'start_time_ns': start, 'timestamp_ns': final[2],
             'cumulative_cpu': int(cpu[0]*_SECOND), 'memory_bytes': int(memory[0])},
            (cpu[1], memory[1]))


def _api_key(record, uid):
    metadata = record['metadata']
    namespace = metadata.get('namespace', '')
    if namespace:
        selected, = record['containers']
        container, usage = selected['name'], selected['usage']
        kind = 'PodMetrics'
    else:
        kind, container, usage = 'NodeMetrics', '', record['usage']
    stamp = analysis.timestamp(record['timestamp'])
    created = analysis.timestamp(metadata['creationTimestamp'])
    start, _end = analysis.metrics_interval(record)
    analysis.require(stamp % _SECOND == created % _SECOND == 0,
                     'R12 API timestamp precision differs')
    return (kind, namespace, metadata['name'], uid, container, stamp, created, stamp-start,
            usage['cpu'], usage['memory'])


def _selection_key(row):
    rounded = tuple(analysis.integer(row[key])//_SECOND*_SECOND
                    for key in ('storage_timestamp_ns', 'storage_created_ns'))
    return (row['kind'], row.get('namespace', ''), row['name'], row['query_uid'],
            row.get('container', ''), *rounded, row['output_window_ns'], row['cpu'], row['memory'])


def _equivalent_matches(candidates):
    analysis.require(candidates, 'R12 matching storage value unavailable')
    _, first = candidates[0]
    keys = ('latest', 'previous', 'status', 'storage_timestamp_ns')
    analysis.require(all(all(row[key] == first[key] for key in keys)
                         for _ordinal, row in candidates), 'R12 ambiguous storage operands')
    return candidates


def _quantity_value(text):
    return Fraction(0) if text == '0' else positive_quantity(text)


def _selected_points(row, scrapes):
    """Reconstruct both operands from the actual decoder inputs."""
    analysis.require(row['status'] in ('recorded_pair', 'synthetic_previous'),
                     'R12 selected storage pair is held')
    identity = tuple(row.get(key, '') for key in ('namespace', 'name', 'container'))
    if row['kind'] == 'NodeMetrics':
        identity = ('', '', '')
    observed = {}
    for name in ('latest', 'previous'):
        point = row[name]
        ref = point['decoder_input']
        source = scrapes[ref['ordinal']]
        analysis.require((ref['sha256'], ref['node_uid']) == (
            source['decoder_input_sha256'], source['node_uid']), 'R12 decoder point pin differs')
        decoded, timestamps = _decoder_point(source['series'], *identity)
        synthetic = name == 'previous' and row['status'] == 'synthetic_previous'
        if synthetic:
            decoded.update(timestamp_ns=decoded['start_time_ns'], cumulative_cpu=0)
        analysis.require(type(point['synthetic_container_start']) is bool
                         and point['synthetic_container_start'] == synthetic
                         and all(type(point[key]) is int and point[key] == value
                                 for key, value in decoded.items()), 'R12 decoded operand differs')
        observed[name] = {'record': point, 'timestamps': timestamps,
                          'request_ns': source['request_time_ns'],
                          'observed_ns': source['observed_time_ns']}
    latest, previous = (row[key] for key in ('latest', 'previous'))
    duration = latest['timestamp_ns']-previous['timestamp_ns']
    delta = latest['cumulative_cpu']-previous['cumulative_cpu']
    analysis.require(duration > 0 and delta >= 0 and duration == row['output_window_ns']
                     and latest['timestamp_ns'] == row['storage_timestamp_ns'],
                     'R12 selected CPU window differs')
    whole, remainder = divmod(duration, _SECOND)
    # Match Go time.Duration.Seconds, including its floating division and addition order.
    cpu = int(float(delta)/(float(whole)+float(remainder)/_SECOND))
    analysis.require(Fraction(cpu, _SECOND) == _quantity_value(row['cpu'])
                     and latest['memory_bytes'] == _quantity_value(row['memory']),
                     'R12 calculated resource quantities differ')
    return observed


def _scope(inputs, run):
    """Reconstruct the exact selected software image and normal registry mapping."""
    analysis.require(private_memory_supported(run.arm, run.count),
                     'R12 private producer arm or density differs')
    lock = inputs.document('experiment.lock')['payload']
    settings, plan = lock['settings'], lock['plan']
    software, = (entry for entry in settings['software']['modules'] if entry['type'] == 'kube_kata')
    config = software['config']
    option = metrics.resolve_option(config['resource_metrics'])
    require = analysis.require
    require(metrics.r12_capture_pods(option) == run.count, 'R12 private producer absent')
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
                'metrics-server:v0.7.2'), 'R12 private declaration differs')
    provider = settings['provider']['config']
    port = analysis.integer(provider.get('registry_port', 5000))
    namespace = provider.get('registry_namespace')
    invocation = inputs.document('infrastructure.invocation', 16*1024)
    require(invocation['kind'] == 'ContinuumInvocation' and 0 < port < 65536
            and invocation['registry_port'] == port
            and invocation['workspace'] == provider['base_path']
            and invocation.get('registry_namespace') == namespace,
            'R12 registry authority differs')
    trust = inputs.read('infrastructure.guest_known_hosts', 16*1024).decode('ascii').splitlines()
    ips = {run.controller.ip, run.worker.ip}
    require(len(trust) == 2 and {line.split()[0] for line in trust} == ips
            and ips <= set(invocation['reserved_ips']), 'R12 guest SSH pins differ')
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
    analysis.require(len(ports) == 1, 'R12 worker kubelet port changed')
    port = next(iter(ports))
    analysis.require(0 < port < 65536, 'R12 worker kubelet port differs')
    return f'https://{run.worker.ip}:{port}/metrics/resource'


def _snapshot(call, run, reference, option, snapshot):
    """Authenticate one process-mounted reader and its exact original command."""
    source, observed = metrics_producer.inspect_producer(
        call, run.controller, run.worker, reference, option)
    require = analysis.require
    require(source == run.worker, 'R12 private producer is outside the worker')
    identity = {**observed, **run.nodes[source.vm_id]}
    limit = call.prefix_limit
    request = canonical_json({'boot_id': identity['boot_id'], 'pid': identity['pid'],
        'mount': identity['mount'], 'filename': PurePosixPath(identity['path']).name,
        'limit': limit})
    raw = call(source, metrics_producer.PREFIX_COMMAND, payload=request)
    header, body = metrics_producer.decode_prefix(
        raw, identity['boot_id'], identity['pid'], limit=limit)
    frame = snapshot['frame']
    start, stop = (analysis.integer(value) for value in frame['owner_raw_ns'])
    merged = {**identity, **{key: header[key] for key in ('start_ticks', 'writer_fd',
                                                         'device', 'inode')}}
    expected = {**header, 'command': call.last, 'owner_boot_id': frame['owner_boot_id'],
                'owner_raw_ns': [start, stop]}
    require(0 < start <= stop and frame['owner_boot_id']
            and canonical_json(frame) == canonical_json(expected)
            and canonical_json(snapshot['producer']) == canonical_json(merged),
            'R12 producer snapshot differs')
    return metrics_producer.Snapshot(merged, frame, body)


class _ProducerCommands:
    """Consume the private command ledger in native execution order."""

    def __init__(self, inputs, prefix_limit):
        self.inputs = inputs
        self.prefix_limit = prefix_limit
        self.ledger = native_replay.producer_ledger(inputs)
        self.remaining = iter(self.ledger)
        self.last = None

    def __call__(self, guest, args, *, payload=None):
        self.last = next(self.remaining)
        analysis.require(set(self.ledger[self.last]) == {'receipt', 'vm_id', 'argv', 'returncode'},
                         'R12 producer command reported a capture failure')
        if payload is None:
            return self.inputs.native(self.ledger, self.last, guest, args)
        analysis.require(tuple(args) == metrics_producer.PREFIX_COMMAND,
                         'R12 larger stream used outside its mounted read')
        return self.inputs.native(self.ledger, self.last, guest, args, payload=payload,
                                  cap=self.prefix_limit+4097)

    def verify_consumed(self):
        """Require the whole captured command ledger to have been replayed."""
        analysis.require(next(self.remaining, None) is None,
                         'R12 producer command ledger has unconsumed rows')


def _snapshots(inputs, run, snapshots, *, limit, reference, option):
    """Match both live producer inspections and the full command ledger."""
    command = _ProducerCommands(inputs, limit)
    before, after = (_snapshot(command, run, reference, option, snapshots[stage])
                     for stage in ('before', 'after'))
    command.verify_consumed()
    # The writer may have appended between the first pread and its closing fstat.
    analysis.require(before.evidence['size_after'] <= len(after.body),
                     'R12 producer shrank between reads')
    return before, after


def _producer_prefixes(inputs, run, data):
    """Enclose both ten-Pod phases and finish each read before the next API list."""
    capture = inputs.document(metrics_producer.DENSE_ROLE, metrics_producer.DENSE_RESERVE)
    reference, option = _scope(inputs, run)
    snapshots = {key: {'producer': capture['producer'], 'frame': capture[key]}
                 for key in ('before', 'after')}
    before, after = _snapshots(inputs, run, snapshots, limit=metrics_producer.PREFIX_LIMIT,
                               reference=reference, option=option)
    expected = metrics_producer.reconcile(before, after)
    analysis.require(canonical_json(capture) == canonical_json(expected),
                     'R12 producer capture differs')
    lists = run.membership.receipt['lists']
    left, right = before.evidence, after.evidence
    analysis.require(left['owner_boot_id'] == right['owner_boot_id']
                     == run.membership.receipt['owner_boot']
                     and left['raw_ns'][1] <= right['raw_ns'][0]
                     and left['owner_raw_ns'][1] <= min(
                         item['before_ns'] for item in lists['baseline'].values())
                     and data['loaded']['clock_capture']['after_ns'] <= right['owner_raw_ns'][0]
                     and right['owner_raw_ns'][1] <= min(
                         item['before_ns'] for item in lists['final'].values()),
                     'R12 producer reads do not bracket sampling before the membership lists')
    return after


def _decode_input(row, endpoint, *, body_limit=_BODY_LIMIT):
    """Recover the exact complete response supplied to the private decoder."""
    request, end = (analysis.integer(row[key])
                    for key in ('request_time_ns', 'observed_time_ns'))
    analysis.require(0 < request <= end and row['http_status'] == 200
                     and row['endpoint'] == endpoint, 'Metrics decoder request binding differs')
    compressed = base64.b64decode(row['decoder_input_gzip'], validate=True)
    with gzip.GzipFile(fileobj=BytesIO(compressed)) as source:
        decoded = source.read(body_limit+1)
    analysis.require(0 < len(decoded) == row['decoder_input_bytes'] <= body_limit
                     and analysis.sha(decoded) == row['decoder_input_sha256'],
                     'Metrics decoder input bytes differ')
    return {**row, 'series': _series(decoded, request)}


def _selection(event, scrapes, identity):
    """Verify each referenced decoder input predates the selection in the same stream."""
    require = analysis.require
    require(set(event) == _SELECTION_FIELDS, 'R12 storage selection fields differ')
    row = event['selection']
    status = row['status']
    node = row['kind'] == 'NodeMetrics'
    require(status in _SELECTION_STATES and row['kind'] in ('NodeMetrics', 'PodMetrics')
            and (not node or (row['name'] == identity['node'] and not row.get('namespace')
                              and not row.get('container'))),
            'R12 storage selection identity differs')
    latest, previous = row['latest']['decoder_input'], row['previous'].get('decoder_input')
    require(isinstance(latest, dict)
            and (status == 'query_uid_differs'
                 or (previous is None) == (status == 'previous_unbound'))
            and (status != 'synthetic_previous' or previous == latest),
            'R12 storage operand reference differs')
    for ref in (latest, previous):
        if ref is None:
            continue
        source = scrapes.get(analysis.integer(ref['ordinal']))
        require(source is not None and ref['node_uid'] == source['node_uid']
                and ref['sha256'] == source['decoder_input_sha256'],
                'R12 storage reference is missing, changed or forward')
    return _selection_key(row), row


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
            'R12 scrape ledger identity, limit or order differs')
    route = row.get('endpoint')
    if status in ('record_limit', 'unbound_target'):
        require(route is None, 'R12 unbound scrape reports an endpoint')
    else:
        require(route == endpoint, 'R12 scrape route differs')
    if status == 'decoder_input':
        if dense_400:
            return _decode_input(row, endpoint, body_limit=_MAX_400_BODY)
        return _decode_input(row, endpoint)
    require((marker or status in _SCRAPE_HOLDS) and row['decoder_input_bytes'] == 0
            and not ({'decoder_input_gzip', 'decoder_input_sha256'} & row.keys()),
            'R12 failed scrape shape differs')
    return None


def _decode_ledger(after, endpoint, *, count):
    """Decode the independent bounded scrape and selection streams in one writer."""
    identity = after.identity
    normal, selections, gaps = {}, defaultdict(list), []
    scrape_count, selection_count = 0, 0
    maximum_selections = _MAX_SELECTIONS[count]
    dense_400 = count == 400
    selection_marker, file_marker = False, False
    lines = after.body.splitlines()
    for index, line in enumerate(lines, 1):
        row = analysis.decode(line)
        kind = row.get('kind')
        if kind == 'metrics_selection':
            selection_count += 1
            analysis.require(not selection_marker and selection_count <= maximum_selections
                             and analysis.integer(row['selection_ordinal']) == selection_count,
                             'R12 storage selection order differs')
            key, item = _selection(row, normal, identity)
            selections[key].append((selection_count, item))
            continue
        if kind == 'metrics_selection_limit':
            analysis.require(not selection_marker and selection_count == maximum_selections
                             and set(row) == {'kind'}, 'R12 selection limit misplaced')
            selection_marker = True
            continue
        if kind == 'metrics_capture_limit':
            analysis.require(dense_400 and index == len(lines) and set(row) == {'kind'},
                             'R12 capture file limit misplaced')
            file_marker = True
            continue
        analysis.require(_SELECTION_FIELDS.isdisjoint(row),
                         'R12 scrape record fields differ')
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


def _created_times(inputs, run, ledger):
    """Retain the two original inspection receipts and their application labels."""
    inspected = defaultdict(list)
    for label, row in ledger.items():
        args = row['argv']
        if args[:-1] == list(_NATIVE_ROUTE) and row['vm_id'] == run.worker.vm_id:
            inspected[args[-1]].append(label)
    native_pods = {}
    for pod, uid in run.pod_uids.items():
        identity = run.cri[uid]
        cid = identity['container_id']
        labels = {'io.kubernetes.pod.name': pod, 'io.kubernetes.pod.namespace': 'default',
                  'io.kubernetes.pod.uid': uid, 'io.kubernetes.container.name': 'empty'}
        first, last = inspected[cid]
        for receipt in (first, last):
            status = inputs.document(receipt+'.stdout')['status']
            analysis.require(all(status['labels'][key] == value for key, value in labels.items()),
                             'R12 inspected application labels differ')
        native_pods[uid] = {'container_id': cid, 'created_ns': identity['created_ns'],
                            'inspection': [first, last]}
    return native_pods


def _clock_range(observer, start, end):
    """Enclose the widest exact guest wall-time interval on the owner RAW clock."""
    analysis.require(0 < start <= end, 'R12 native wall envelope differs')
    left = analysis.causal_event(start, observer)
    right = analysis.causal_event(end, observer)
    return left['lower_ns'], right['upper_ns']


def _advance(history, api, row):
    """Check every enclosed source, even when another source excludes the attempt."""
    key = row['kind'], row['query_uid']
    stamp = row['storage_timestamp_ns']
    # A new scrape can carry the same measurements and a different decoder ordinal.
    operands = [{k: v for k, v in row[side].items() if k != 'decoder_input'}
                for side in ('latest', 'previous')]
    identity = memory_clock.metric_identity(api), operands
    if key in history:
        previous, prior = history[key]
        analysis.require(stamp >= previous, 'R12 exact producer timestamp regressed')
        analysis.require(stamp != previous or identity == prior,
                         'R12 conflicting exact producer point')
    history[key] = stamp, identity


def _row_projection(api, uid, observer, acquisition, *, phase_start, selected, scrapes, created,
                    history):
    """Match one aggregate value, then check its actual decoder and clock operands."""
    # pylint: disable=too-many-arguments,too-many-locals
    output = {'status': 'held', 'value_attributed': False}
    try:
        candidates = _equivalent_matches(selected.get(_api_key(api, uid), []))
        _, row = candidates[0]
        points = _selected_points(row, scrapes)
        output.update(value_attributed=True,
                      storage_ordinals=[ordinal for ordinal, _ in candidates],
                      latest_timestamp_ns=row['storage_timestamp_ns'],
                      source_ordinals={key: point['record']['decoder_input']['ordinal']
                                       for key, point in points.items()})
        if created is not None:
            # The kubelet emits float64(created_ns)/1e9; Metrics Server multiplies before int64.
            anchor = int((float(created['created_ns'])/_SECOND)*_SECOND)
            analysis.require(all(point['record']['start_time_ns'] == anchor
                                 for point in points.values()),
                             'R12 decoder start time differs from the exact current CRI container')
            output['current_container'] = created
        analysis.require(row['status'] == 'recorded_pair', 'R12 synthetic previous point')
        lower, upper = acquisition['before_ns'], acquisition['after_ns']
        compatible = []
        for ordinal, selection in candidates:
            stamp = selection['storage_created_ns']
            start, end = _clock_range(observer, stamp, stamp)
            if start <= upper and lower <= end:
                compatible.append(ordinal)
        analysis.require(compatible, 'R12 creation clock incompatible with the native HTTP read')
        output['request_compatible_ordinals'] = compatible
        bounds = {}
        for key, point in points.items():
            cpu, memory = point['timestamps']
            analysis.require(cpu is not None and memory is not None,
                             'R12 decoder request-time fallback')
            analysis.require(cpu == memory, 'R12 decoder CPU and memory timestamps differ')
            cpu_upper = cpu+_MILLISECOND-1
            analysis.require(cpu_upper <= point['observed_ns'],
                             'R12 decoder body end precedes the sample')
            measurement = _clock_range(observer, cpu, cpu_upper)
            scrape = _clock_range(observer, point['request_ns'], point['observed_ns'])
            analysis.require(all(phase_start <= start <= end <= lower
                                 for start, end in (measurement, scrape)),
                             'R12 decoder sample or scrape outside the phase/query fence')
            bounds[key] = {'metric_wall_ns': [cpu, cpu_upper],
                           'metric_owner_raw_ns': list(measurement),
                           'request_wall_ns': [point['request_ns'], point['observed_ns']],
                           'request_owner_raw_ns': list(scrape)}
        output.update(status='phase_enclosed', bounds=bounds)
    except (IndexError, KeyError, TypeError, ValueError) as error:
        output['hold'] = (str(error) or type(error).__name__)[:256]
        return output
    _advance(history, api, row)
    return output


def _phase(read, result, worker, phase, *, data, clock_report, inputs, selected, created):
    # pylint: disable=too-many-arguments,too-many-locals
    name = worker['runtime_node']
    observer = analysis.validate_causal_clock(
        analysis.decode(read(phase+'-clock-node-'+str(worker['vm_id'])+'.json')),
        result['run_id'].replace('-', ''), 'node-'+str(worker['vm_id']))
    phase_start = data['clock_capture']['before_ns']
    identity = data['node']
    pods = data['pod_uids']
    counts = {source: set() for source in ('node/'+name, *('pod/'+pod for pod in pods))}
    linux = {row['attempt']: row['linux_enclosed'] for row in clock_report['samples']}
    report = {'attempts': [], 'joint_attempts': []}
    history = {}
    for observation in data['observations']:
        serial = observation['attempt']
        native = observation['raw_commands']
        values = {'node/'+name: _row_projection(
            observation['node_metrics'], identity['node_uid'], observer, native['node'],
            phase_start=phase_start, selected=selected, scrapes=inputs,
            created=None, history=history)}
        values.update({'pod/'+pod: _row_projection(
            observation['pod_metrics'][pod], uid, observer, native['pods'],
            phase_start=phase_start,
            selected=selected, scrapes=inputs, created=created[uid], history=history)
            for pod, uid in pods.items()})
        report['attempts'].append({'attempt': serial, 'linux_enclosed': linux[serial],
            'linux_commands': {key: native[key] for key in ('free', 'meminfo')},
            'metrics_commands': {key: native[key] for key in ('node', 'pods')}, 'values': values})
        if linux[serial] and all(row['status'] == 'phase_enclosed' for row in values.values()):
            report['joint_attempts'].append(serial)
            for source, row in values.items():
                counts[source].add(row['latest_timestamp_ns'])
    report['distinct_joint_points'] = {source: len(points) for source, points in counts.items()}
    return report


def producer_inputs(directory, *, include_operands=False):
    """Return one ten-Pod result and its Nodes only after full native and producer replay."""
    report = {'status': 'held', 'phases': {}, 'holds': [], 'scientific_qualified': False,
              'continuous_coverage': False, 'http_request_identity_qualified': False}
    try:
        inputs = native_replay.Inputs(directory)
        run = native_replay._StoredRun(inputs, memory_pass=True, ten_producer=True)
        nodes = run.verify()
        ledger = {row['receipt']: row for row in map(analysis.decode, run.ledger.splitlines())}
        clocks = {'phases': {}, 'holds': []}
        native_replay._stock_phases(run, clocks)
        analysis.require(not any(p.get('metrics_quarantine') for p in clocks['phases'].values()),
                         'R12 private capture contains quarantined Metrics samples')
        analysis.require(not clocks['holds'] and all(
            phase['status'] == 'provisional_enclosures_observed'
            for phase in clocks['phases'].values()), 'R12 original Linux/clock replay is held')
        data = {phase: run.memory_phase(phase) for phase in clocks['phases']}
        endpoint = _endpoint(inputs, ledger, run)
        after = _producer_prefixes(inputs, run, data)
        scrapes, selected, evidence = _decode_ledger(after, endpoint, count=run.count)
        created = _created_times(inputs, run, ledger)
        membership = {'status': 'api_membership_verified', 'idle_absence': True,
                      'loaded_running': run.started, 'holds': []}
        report.update(run_id=inputs.result['run_id'], producer=after.identity,
                      membership=membership, decoder_inputs=len(scrapes), ledger=evidence)
        worker, = inputs.result['placements']
        for phase, clock in clocks['phases'].items():
            report['phases'][phase] = _phase(inputs.read, inputs.result, worker, phase,
                data=data[phase], clock_report=clock, inputs=scrapes, selected=selected,
                created=created)
        analysis.require(not evidence['selection_limit'] and not evidence['scrape_gaps'],
                         'R12 producer ledger retains capture gaps')
        analysis.require(all(min(row['distinct_joint_points'].values()) >= 2
                             for row in report['phases'].values()),
                         'R12 fewer than two distinct jointly enclosed points for a source')
        if include_operands:
            report['operands'] = memory_operands._rows(
                inputs.result, data, report['phases'], run.uid)
        report['status'] = 'discrete_windows_matched'
        return inputs, nodes, report
    except _FAILURES as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    return None, None, report


def replay(directory, *, include_operands=False):
    """Match the current private ten-Pod producer and its discrete phase windows."""
    return producer_inputs(directory, include_operands=include_operands)[2]
