"""Replay the exact private ten-Pod Metrics producer and its discrete phase windows."""

# The other Wasm readers provide the same bounded artifact/command primitives.
# pylint: disable=protected-access,unidiomatic-typecheck
import base64
from collections import defaultdict
from fractions import Fraction
import gzip
from io import BytesIO
from ipaddress import IPv4Address
import math
from pathlib import Path
import re
from types import SimpleNamespace

from modules.benchmarks import result_bundle
from modules.benchmarks.kubernetes_metrics import positive_quantity
from modules.benchmarks.wasm_memory import (
    memory_clock, memory_membership, memory_operands, metrics_producer,
)
from modules.software.kube_kata import metrics
from modules.benchmarks import analysis

_SECOND = 10**9
_MILLISECOND = 10**6
_BODY_LIMIT = 128*1024
_MAX_SELECTIONS = 1024
_MAX_SCRAPES = 64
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


def _producer_options(directory, result, reference):
    """Read the exact portable lock's producer options and registry authority."""
    lock = result['artifacts']['experiment.lock']
    analysis.require(lock['path'] == 'experiment_lock.json'
                     and lock['sha256'] == result['lock_sha256'], 'R12 portable lock pin differs')
    raw = analysis.read_input(directory, {'path': lock['path'], 'bytes': lock['size'],
        'sha256': lock['sha256'][7:]}, memory_clock.ROLE_CAP, memory_clock.ROLE_CAP)
    settings = analysis.decode(raw)['payload']['settings']
    module, = (row for row in settings['software']['modules'] if row['type'] == 'kube_kata')
    option = metrics.resolve_option(module['config']['resource_metrics'])
    pin = module['config']['image_pins']['metrics-server']
    analysis.require(option.get('r12_selection_capture') is True, 'R12 private capture absent')
    metrics.validate_pin(pin['source_ref'], pin['config_digest'], option)
    provider = settings['provider']['config']
    authority = f"127.0.0.1:{provider['registry_port']}"
    namespace = provider.get('registry_namespace')
    repository = (f'{authority}/{namespace}/software/' if namespace else
                  f'{authority}/metrics-server@')
    analysis.require(reference.startswith(repository), 'R12 private registry mapping differs')
    return option


def _producer_prefixes(read, proof, controller, worker, option):
    """Rebind the durable live frames to the exact private producer stream receipts."""
    identity = proof['producer']
    analysis.require(proof['kind'] == 'R12MetricsProducerSelectionV1'
                     and identity['vm_id'] == worker.vm_id
                     and identity['node'] == worker.name
                     and identity['reference'].rpartition('@')[2] == metrics.CAPTURE_LEAF
                     and identity['config_digest'] == metrics.CAPTURE_CONFIG
                     and identity['path'] == metrics.CAPTURE_PATH
                     and identity['mount'] == metrics_producer._MOUNT_PREFIX+identity['pod_uid']
                                              +metrics_producer._MOUNT_SUFFIX,
                     'R12 capture is outside the private worker producer scope')
    rows = [analysis.decode(line) for line in read('producer-commands.jsonl').splitlines()]
    names = [f'producer-command-{index:04d}' for index in range(1, len(rows)+1)]
    analysis.require(0 < len(rows) <= metrics_producer.COMMAND_LIMIT
                     and [row['receipt'] for row in rows] == names,
                     'R12 private command ledger differs')
    ledger = iter(rows)

    def command(guest, arguments):
        observed = next(ledger, {})
        analysis.require(observed.get('vm_id') == guest.vm_id
                         and observed.get('returncode') == 0
                         and observed.get('argv') == list(arguments),
                         'R12 private native identity command differs')
        label = observed['receipt']
        error = read(label+'.stderr')
        analysis.require(not error or (arguments[0] == memory_clock.KUBE[0]
                        and memory_clock.accept_kubectl_trace_stderr(error)),
                        'R12 private native identity stderr differs')
        return read(label+'.stdout')

    prefixes = []
    for name in ('before', 'after'):
        guest, observed = metrics_producer.inspect_producer(
            command, controller, worker, identity['reference'], option)
        analysis.require(guest.vm_id == worker.vm_id
                         and all(identity[key] == value for key, value in observed.items()),
                         'R12 retained native producer identity differs')
        captured = proof[name]
        label = captured['command']
        capture = next(ledger, {})
        analysis.require(capture.get('receipt') == label and capture.get('vm_id') == worker.vm_id
                         and capture.get('returncode') == 0
                         and capture.get('argv') == ['sudo', '-n', '/usr/bin/python3', '-I', '-B',
                                                     '-c', metrics_producer.READ_PREFIX]
                         and not read(label+'.stderr'), 'R12 private capture command differs')
        request = analysis.decode(read(label+'.stdin'))
        analysis.require(request == {'boot_id': identity['boot_id'], 'pid': identity['pid'],
            'mount': identity['mount'], 'filename': Path(metrics.CAPTURE_PATH).name,
            'limit': metrics_producer.PREFIX_LIMIT}, 'R12 private capture request differs')
        frame, body = metrics_producer.decode_prefix(
            read(label+'.stdout'), identity['boot_id'], identity['pid'])
        analysis.require(all(captured[key] == value for key, value in frame.items())
            and all(identity[key] == frame[key] for key in (
                'pid', 'start_ticks', 'writer_fd', 'device', 'inode')),
            'R12 private frame proof differs')
        prefixes.append(body)
    first, final = prefixes[0], prefixes[1]
    analysis.require(next(ledger, None) is None
                     and proof['before']['command'] < proof['after']['command']
                     and len(final) > len(first) and final.startswith(first),
                     'R12 private prefix continuity differs')
    return final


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


def _inputs_and_selections(body, identity, endpoint):
    scrapes, selected = {}, defaultdict(list)
    series_count = selection_count = 0
    for line in body.splitlines():
        row = analysis.decode(line)
        if row.get('kind') == 'metrics_selection':
            selection_count += 1
            analysis.require(selection_count <= _MAX_SELECTIONS
                             and analysis.integer(row['selection_ordinal']) == selection_count,
                             'R12 selection ledger order differs')
            key, selection = _selection(row, scrapes, identity)
            selected[key].append((selection_count, selection))
            continue
        analysis.require(_SELECTION_FIELDS.isdisjoint(row), 'R12 scrape record fields differ')
        series_count += 1
        analysis.require(series_count <= _MAX_SCRAPES
                         and analysis.integer(row['ordinal']) == series_count
                         and row['node_uid'] == identity['node_uid']
                         and row['node'] == identity['node'],
                         'R12 scrape ledger identity, limit or order differs')
        if row['status'] != 'decoder_input':
            continue
        scrapes[series_count] = _decode_input(row, endpoint)
    analysis.require(scrapes and selected, 'R12 decoder or storage evidence unavailable')
    return scrapes, selected


def _worker_endpoint(read, log, worker, controller, identities):
    """Bind the decoder route to the native worker InternalIP and kubelet status port."""
    expected = memory_clock.KUBE+['get', 'nodes', '-o', 'json']
    candidates = [row['receipt'] for row in log if row['vm_id'] == controller
                  and row['argv'] == expected and row['returncode'] == 0]
    analysis.require(len(candidates) >= 2, 'R12 worker Node brackets unavailable')
    routes = []
    for receipt in (candidates[0], candidates[-1]):
        nodes = analysis.decode(read(receipt+'.stdout'))['items']
        node, = (row for row in nodes if row['metadata']['name'] == worker['runtime_node'])
        other, = (row for row in nodes if row is not node)
        for vm_id, native in ((worker['vm_id'], node), (controller, other)):
            identity = identities[str(vm_id)]
            analysis.require(native['metadata']['uid'] == identity['node_uid']
                             and native['status']['nodeInfo']['bootID'] == identity['boot_id'],
                             'R12 capture Node/boot differs')
        address, = [row['address'] for row in node['status']['addresses']
                    if row['type'] == 'InternalIP']
        address = str(IPv4Address(address))
        port = analysis.integer(node['status']['daemonEndpoints']['kubeletEndpoint']['Port'])
        analysis.require(0 < port < 65536, 'R12 worker kubelet port differs')
        routes.append((f'https://{address}:{port}/metrics/resource', other['metadata']['name']))
    analysis.require(routes[0] == routes[1], 'R12 worker capture route differs')
    return routes[0]


def _created_times(read, log, loaded, worker, proof, left, right):
    """Bind exact CRI creation clocks to the two native inspections per admitted Pod."""
    after = max(binding['receipt'] for observation in loaded['observations']
                for binding in observation['raw_commands'].values())
    native = {}
    for pod, uid in loaded['pod_uids'].items():
        identity = proof['pods'][uid]
        cid = identity['container_id']
        labels = {'io.kubernetes.pod.name': pod, 'io.kubernetes.pod.namespace': 'default',
                  'io.kubernetes.pod.uid': uid, 'io.kubernetes.container.name': 'empty'}
        exact = list(_NATIVE_ROUTE)+[cid]
        before, final = [row['receipt'] for row in log if row['argv'] == exact
                         and row['vm_id'] == worker and row['returncode'] == 0]
        analysis.require(before < left <= after < final < right,
                         'R12 container inspections do not bracket loaded collection')
        created = []
        for receipt in (before, final):
            record = analysis.decode(read(receipt+'.stdout'))['status']
            analysis.require(not read(receipt+'.stderr') and record['id'] == cid
                and record['state'] == 'CONTAINER_RUNNING'
                and record['metadata'] == {'name': 'empty', 'attempt': 0}
                and all(record['labels'][key] == value for key, value in labels.items()),
                'R12 current CRI createdAt identity differs')
            created.append(analysis.timestamp(record['createdAt']))
        analysis.require(created[0] == created[1] > 0, 'R12 current CRI creation clock differs')
        native[uid] = {'container_id': cid, 'created_ns': created[0], 'inspection': [before, final]}
    return native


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


def replay(directory, *, include_operands=False):
    """Authenticate and match this private pilot's discrete native memory observations."""
    # pylint: disable=too-many-locals
    report = {'status': 'held', 'phases': {}, 'holds': [], 'scientific_qualified': False,
              'continuous_coverage': False, 'http_request_identity_qualified': False}
    try:
        directory = Path(directory).absolute()
        result = result_bundle.load_result_bundle(directory)
        analysis.require(result['procedure_id'] == 'wasm_memory' and result['resolved_inputs'] == {
            'arm': 'runc-python', 'pods': 10, 'pass': 'memory', 'sleep_time': 6000}
            and all(result[key]['status'] == 'succeeded' for key in (
                'outcome', 'workload_cleanup', 'deployment_teardown')),
            'R12 private pilot outcome or scope differs')
        membership = memory_membership.replay(directory)
        analysis.require(membership['status'] == 'api_membership_verified'
                         and membership['idle_absence'] is True
                         and membership['loaded_running'] == 10,
                         'R12 native membership is held')
        clocks = {phase: memory_clock.replay(directory, phase) for phase in memory_clock.PHASES}
        analysis.require(all(row['status'] == 'provisional_enclosures_observed'
                             for row in clocks.values()), 'R12 original Linux/clock replay is held')
        read = memory_clock._artifact_reader(directory, result)
        data = {phase: analysis.decode(read(phase+'.json')) for phase in clocks}
        worker, = [row for row in result['placements'] if row['role'] == 'worker']
        native = analysis.decode(read('runtime-proof.json'))
        controller, = (int(vm) for vm in native['nodes'] if vm != str(worker['vm_id']))
        proof = analysis.decode(read('producer-selection.json'))
        owner = data['baseline']['capture_bounds']['owner_boot_id']
        analysis.require(proof['before']['owner_boot_id'] == proof['after']['owner_boot_id']
                         == data['loaded']['capture_bounds']['owner_boot_id'] == owner
                         and proof['before']['owner_raw_ns'][1]
                             <= data['baseline']['clock_capture']['before_ns']
                         and data['loaded']['clock_capture']['after_ns']
                             <= proof['after']['owner_raw_ns'][0]
                         and all(proof['producer'][key] == value for key, value
                                 in native['nodes'][str(worker['vm_id'])].items()),
                         'R12 producer custody or clock scope differs')
        log = [analysis.decode(line) for line in read('commands.jsonl').splitlines()]
        endpoint, controller_name = _worker_endpoint(
            read, log, worker, controller, native['nodes'])
        option = _producer_options(directory, result, proof['producer']['reference'])
        body = _producer_prefixes(read, proof, SimpleNamespace(vm_id=controller,
            name=controller_name), SimpleNamespace(vm_id=worker['vm_id'],
            name=worker['runtime_node']), option)
        inputs, selected = _inputs_and_selections(body, proof['producer'], endpoint)
        membership_receipt = analysis.decode(read(memory_membership.ROLE))
        lists = membership_receipt['lists']
        created = _created_times(read, log, data['loaded'], worker['vm_id'], native,
            lists['loaded']['pods']['receipt'], lists['final']['pods']['receipt'])
        report.update(run_id=result['run_id'], producer=proof['producer'], membership=membership,
                      decoder_inputs=len(inputs))
        for phase, clock in clocks.items():
            report['phases'][phase] = _phase(read, result, worker, phase, data=data[phase],
                clock_report=clock, inputs=inputs, selected=selected, created=created)
        analysis.require(all(min(row['distinct_joint_points'].values()) >= 2
                             for row in report['phases'].values()),
                         'R12 fewer than two distinct jointly enclosed points for a source')
        if include_operands:
            report['operands'] = memory_operands._rows(
                result, data, report['phases'], native['job_uid'])
        report['status'] = 'discrete_windows_matched'
    except (AttributeError, EOFError, IndexError, KeyError, OSError, OverflowError, TypeError,
            UnicodeError, ValueError) as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    return report
