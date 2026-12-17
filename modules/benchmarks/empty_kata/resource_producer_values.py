"""Replay exact dual-node R04 Metrics operands and separate their clock domains."""

# The authenticated producer and resource readers provide the shared replay primitives.
# pylint: disable=protected-access
from collections import Counter, defaultdict
from dataclasses import dataclass
import zlib

from modules.benchmarks.empty import clock
from modules.benchmarks.empty_kata import clock_replay
from modules.benchmarks.empty_kata import resource_producer, resource_producer_replay
from modules.benchmarks.empty_kata import resource_replay, resource_transport, trace
from modules.benchmarks.wasm_memory import metrics_producer, producer_replay
from modules.software.kube_kata import metrics
from modules.benchmarks import analysis

MAX_SCRAPES = 128
MAX_SELECTIONS = 1024
_SCRAPE_GAPS = frozenset(('transport_error', 'response_status', 'body_read_error', 'unbound_target',
                        'redirect_or_route_mismatch', 'body_limit', 'compression_error'))
_SELECTION_STATUSES = frozenset(('recorded_pair', 'synthetic_previous', 'query_uid_differs',
                               'previous_unbound', 'point_scope_differs'))
_FAILURES = (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError,
             StopIteration, RecursionError, zlib.error)


def _check_selection(selection, scrapes):
    """Check every available decoder reference against the preceding mixed ledger."""
    require = trace.require
    require(selection['status'] in _SELECTION_STATUSES
            and selection['kind'] in ('NodeMetrics', 'PodMetrics'),
            'R04 producer selection shape differs')
    for key in ('storage_timestamp_ns', 'storage_created_ns', 'output_window_ns'):
        require(analysis.integer(selection[key]) > 0, 'R04 producer selection time differs')
    status = selection['status']
    latest = selection['latest']['decoder_input']
    previous = selection['previous'].get('decoder_input')
    for ref in (latest, previous):
        if ref is None:
            continue
        scrape = scrapes[analysis.integer(ref['ordinal'])]
        require(ref == {'ordinal': scrape['ordinal'], 'sha256': scrape['decoder_input_sha256'],
                        'node_uid': scrape['node_uid']},
                'R04 selection references a foreign decoder input')
    if status in ('recorded_pair', 'synthetic_previous'):
        require(previous is not None and latest['node_uid'] == previous['node_uid']
                and (selection['kind'] == 'PodMetrics'
                     or selection['query_uid'] == latest['node_uid']),
                'R04 selected operands are outside one Node')
    if status == 'synthetic_previous':
        require(latest == previous and selection['previous']['synthetic_container_start'] is True,
                'R04 synthetic operand differs')


def _scrape(row, routes, ordinal):
    """Authenticate one decoder body or preserve its explicit failed capture reason."""
    status, node = row['status'], row['node']
    expected = routes[node]
    require = trace.require
    require(analysis.integer(row['ordinal']) == ordinal
            and 0 < analysis.integer(row['request_time_ns']) <=
            analysis.integer(row['observed_time_ns']), 'R04 decoder ordinal or timing differs')
    if status == 'decoder_input':
        require(ordinal <= MAX_SCRAPES and row['node_uid'] == expected['node_uid'],
                'R04 decoder input Node UID or quota differs')
        return producer_replay._decode_input(row, expected['endpoint'])
    require((status == 'record_limit' and ordinal == MAX_SCRAPES+1)
            or (status in _SCRAPE_GAPS and ordinal <= MAX_SCRAPES),
            'R04 decoder diagnostic or quota marker differs')
    require(analysis.integer(row['decoder_input_bytes']) == 0
            and 'decoder_input_gzip' not in row and 'decoder_input_sha256' not in row,
            'R04 failed scrape carries decoder bytes')
    if status in ('unbound_target', 'record_limit'):
        require('endpoint' not in row and 'http_status' not in row,
                'R04 unbound scrape or quota marker carries route fields')
    else:
        require(row['node_uid'] == expected['node_uid'] and row['endpoint'] == expected['endpoint'],
                'R04 known failed scrape route differs')
    return None


def _decode_ledger(body, routes, *, transport=False):
    """Read one bounded prefix with independently limited scrape and selection streams."""
    require = trace.require
    require(0 < len(body) <= metrics_producer.PREFIX_LIMIT and body.endswith(b'\n'),
            'R04 decoder ledger prefix is incomplete')
    lines = body[:-1].split(b'\n')
    require(0 < len(lines) <= MAX_SCRAPES+MAX_SELECTIONS+2,
            'R04 decoder ledger line count differs')
    scrapes, selected = {}, defaultdict(list)
    decoded, gaps, statuses = Counter(), Counter(), Counter()
    scrape_count = selection_count = 0
    selection_limit = False
    observations = []
    for line in lines:
        row = analysis.decode(line)
        kind = row.get('kind')
        if kind == 'metrics_selection_limit':
            require(not selection_limit and selection_count == MAX_SELECTIONS
                    and set(row) == {'kind'}, 'R04 selection quota marker differs')
            selection_limit = True
        elif kind == 'metrics_selection':
            selection_count += 1
            require(not selection_limit and selection_count <= MAX_SELECTIONS
                    and analysis.integer(row['selection_ordinal']) == selection_count
                    and set(row) == {'kind', 'selection_ordinal', 'selection'},
                    'R04 selection ordering or quota differs')
            selection = row['selection']
            _check_selection(selection, scrapes)
            key = producer_replay._selection_key(selection)
            selected[key].append((selection_count, selection))
            statuses[selection['status']] += 1
        else:
            require('kind' not in row, 'R04 decoder ledger contains an unknown row kind')
            scrape_count += 1
            raw = _scrape(row, routes, scrape_count)
            observed = resource_transport.observation(row, enabled=transport)
            if observed is not None:
                observations.append(observed)
            if raw is None:
                gaps[(row['node'], row['status'])] += 1
            else:
                scrapes[scrape_count] = raw
                decoded[row['node']] += 1
    require(scrapes and selected, 'R04 decoder inputs or selections are missing')
    stats = {'decoder_inputs_by_node': dict(decoded), 'selections_by_status': dict(statuses),
             'scrape_holds': [{'node': node, 'status': status, 'count': count}
                             for (node, status), count in sorted(gaps.items())],
             'scrape_limit_observed': scrape_count == MAX_SCRAPES+1,
             'selection_limit_observed': selection_limit}
    if transport:
        stats['client_transport'] = resource_transport.summarize(observations)
    return scrapes, selected, stats


def _observer_set(inputs, routes):
    """Reconstruct both authenticated guest-clock mappings after phase admission."""
    output = {}
    token = inputs.receipt['run_id'].replace('-', '')
    for node, route in routes.items():
        name = 'node-'+str(route['vm_id'])
        artifact = inputs.read('resource-clock-'+name+'.json', clock.CAP)
        output[node] = analysis.validate_causal_clock(analysis.decode(artifact), token,
                                                     name, resource=True)
    return output


@dataclass(frozen=True)
class ClockPair:
    """One mandatory resource observer and one shorter causal observation window."""

    resource: dict
    causal: dict


def _paired_observers(inputs, causal, observers):
    """Reuse the verified causal capture, matching every worker and owner boot."""
    trace.require(causal['status'] == 'verified' and not causal['errors']
                  and set(causal['clock_files']) == {row['clock_id'] for row in observers.values()},
                  'R04 causal observers incomplete')
    paired = {}
    for node, resource in observers.items():
        name = resource['clock_id']
        pin = causal['clock_files'][name]
        role = 'timing.clock-'+name+'.json'
        raw = inputs.read(role, clock.CAP)
        trace.require(pin == {'path': inputs.artifacts[role]['path'], 'bytes': len(raw),
                              'sha256': analysis.sha(raw)}, 'R04 causal observer pin differs')
        observer = analysis.validate_causal_clock(
            analysis.decode(raw), inputs.receipt['run_id'].replace('-', ''), name)
        trace.require(resource['reference'] == observer['reference'] == causal['reference']
                      and all(resource[key] == observer[key] for key in ('boot_id', 'node_uid')),
                      'R04 observer boot or node differs')
        paired[node] = ClockPair(resource, observer)
    return paired


def _range(observer, start, end):
    """Tighten endpoints independently without extending either observer's window."""
    if not isinstance(observer, ClockPair):
        return producer_replay._clock_range(observer, start, end)
    trace.require(0 < start <= end, 'R04 native wall envelope differs')
    samples = observer.causal['samples']

    def endpoint(stamp):
        clocks = {'resource': observer.resource}
        if samples[0]['wall_ns'] <= stamp <= samples[-1]['wall_ns']:
            clocks['causal'] = observer.causal
        _, lower, upper = clock_replay._endpoint(stamp, clocks)
        return lower, upper

    left = endpoint(start)
    right = endpoint(end) if start != end else left
    trace.require(left[0] <= right[1], 'R04 refined time range reversed')
    return left[0], right[1]


def _row_sources(inputs, sample, ledger, controller):
    """Get the original six projected API values and their separate native read fences."""
    require = trace.require
    pod_uri = '/apis/metrics.k8s.io/v1beta1/namespaces/kube-system/pods'
    paths = {'nodes': '/apis/metrics.k8s.io/v1beta1/nodes', 'pods': pod_uri}
    commands = sample['commands']
    require(len(commands) == 8 and len(sample['identities']['nodes']) == 2
            and len(sample['identities']['pods']) == 4, 'R04 producer sample scope differs')
    for position, (kind, uri) in enumerate(paths.items(), 2):
        command = commands[position]
        label = command['receipt']
        expected = ['/usr/bin/kubectl', '--namespace=default', '--request-timeout=2s',
                    'get', '--raw', uri]
        command_row = ledger[label]
        require(command_row['argv'] == expected and
                analysis.integer(command_row['vm_id']) == controller and
                analysis.integer(command_row['returncode']) == 0, 'R04 Metrics native read differs')
        wire = analysis.decode(inputs.read(label+'.stdout', resource_replay.STREAM_CAP))['items']
        fence = [analysis.integer(command[key]) for key in
                 ('owner_raw_before_ns', 'owner_raw_after_ns')]
        require(sample['owner_before_ns'] <= fence[0] <= fence[1] <= sample['owner_after_ns'],
                'R04 Metrics command clock fence differs')
        native = {row['metadata']['name']: row for row in wire}
        require(len(native) == len(wire), 'R04 duplicate Metrics wire name')
        for name, identity in sorted(sample['identities'][kind].items()):
            source = kind+'/'+name
            if source not in sample['sources']:
                require(name not in native, 'R04 missing Metrics wire value differs')
                yield source, None, identity, label, fence
            else:
                yield source, native[name], identity, label, fence


def _point_bounds(point, target_clock, producer_clock, query_start):
    """Enclose separate kubelet sample time and Metrics Server HTTP scrape time."""
    cpu, memory = point['timestamps']
    trace.require(cpu is not None and cpu == memory,
                  'R04 target CPU/memory stamps absent or differ')
    until = cpu+producer_replay._MILLISECOND-1
    wall = [cpu, until]
    metric = _range(target_clock, *wall)
    request = [point['request_ns'], point['observed_ns']]
    scrape = _range(producer_clock, *request)
    observed = _range(producer_clock, request[1], request[1])
    trace.require(metric[1] <= observed[0] and scrape[1] <= query_start,
                  'R04 target sample or producer scrape order is uncertain')
    return {'metric_wall_ns': wall, 'target_metric_owner_raw_ns': list(metric),
            'scrape_wall_ns': request, 'producer_scrape_owner_raw_ns': list(scrape)}


def _match(source, api, identity, fence, *, values, routes, observers, producer_node):
    """Reproduce one aggregate value and independently test its clock compatibility."""
    result = {'status': 'held', 'value_reproduced': False, 'source': source,
              'wire_owner_raw_ns': fence}
    if api is None:
        result['hold'] = 'R04 selected stock Metrics row absent'
        return result
    try:
        scrapes, selected = values
        pod = source.startswith('pods/')
        target = identity['node_name'] if pod else source.split('/', 1)[1]
        uid = identity['pod_uid' if pod else 'node_uid']
        key = producer_replay._api_key(api, uid)
        matches = producer_replay._equivalent_matches(selected.get(key, []))
        _, row = matches[0]
        points = producer_replay._selected_points(row, scrapes)
        target_uid = routes[target]['node_uid']
        trace.require(all(item['record']['decoder_input']['node_uid'] == target_uid
                          for item in points.values()), 'R04 selected decoder target differs')
        result.update(value_reproduced=True, target_node=target, target_node_uid=target_uid,
                      query_uid=uid, api_timestamp_ns=key[5], usage={'cpu': key[-2],
                                                                     'memory': key[-1]},
                      storage_ordinals=[index for index, _row in matches],
                      source_ordinals={end: item['record']['decoder_input']['ordinal']
                                       for end, item in points.items()})
        if pod:
            result['api_bracket_container_id'] = identity['container_id']
        trace.require(row['status'] == 'recorded_pair', 'R04 synthetic previous operand')
        trace.require(observers is not None, 'R04 resource phase clocks are held')
        producer_clock = observers[producer_node]
        compatible = []
        for index, candidate in matches:
            created = candidate['storage_created_ns']
            lo, hi = _range(producer_clock, created, created)
            if lo <= fence[1] and fence[0] <= hi:
                compatible.append(index)
        trace.require(compatible, 'R04 storage creation incompatible with the API read')
        result['wire_compatible_ordinals'] = compatible
        result['bounds'] = {end: _point_bounds(point, observers[target], producer_clock, fence[0])
                            for end, point in points.items()}
        result['status'] = 'operands_time_bounded'
    except _FAILURES as error:
        result['hold'] = (str(error) or type(error).__name__)[:256]
    return result


def _historical(inputs, coverage):
    """Reuse the existing complete stock gate for any historical-window subset."""
    try:
        anchors, selected = resource_replay._resource_export(coverage, inputs.artifacts)
    except _FAILURES as error:
        return None, (str(error) or type(error).__name__)[:256]
    return (anchors[4], anchors[5], {attempt for attempt, _sample in selected}), None


def _historical_interior(row, historical, attempt):
    if historical is None or row['status'] != 'operands_time_bounded':
        return False
    lower, upper, selected = historical
    return attempt in selected and all(
        lower < bounds[role][0] <= bounds[role][1] < upper
        for bounds in row['bounds'].values()
        for role in ('target_metric_owner_raw_ns', 'producer_scrape_owner_raw_ns'))


def _samples(inputs, ledger, coverage, *, values, routes, observers, producer):
    """Report six exact scoped rows per authenticated discrete acquisition."""
    resources = coverage['resource_replay']
    samples = resources['samples']
    trace.require(samples, 'R04 has no authenticated resource acquisitions')
    attempts = resources.get('sample_attempts', range(1, len(samples)+1))
    controller, = (row['vm_id'] for row in routes.values() if row['role'] == 'controller')
    historical, hold = _historical(inputs, coverage)
    rows = []
    for attempt, sample in zip(attempts, samples, strict=True):
        for source, api, identity, label, fence in _row_sources(inputs, sample, ledger, controller):
            row = _match(source, api, identity, fence, values=values, routes=routes,
                         observers=observers, producer_node=producer['node'])
            row.update(attempt=attempt, wire_command=label,
                       wire_stdout_sha256=inputs.artifacts[label+'.stdout']['sha256'],
                       historical_interior=_historical_interior(row, historical, attempt))
            rows.append(row)
    return rows, hold


def replay(directory, *, refine_clocks=False):
    """Bind successful exact values and retain clock, request and scientific holds separately."""
    producer = resource_producer_replay
    result = {'kind': 'R04MetricsProducerValuesV1', 'status': 'held', 'holds': [],
              'individual_http_request_qualified': False,
              'scrape_container_identity_qualified': False,
              'continuous_coverage': False, 'scientific_qualified': False}
    try:
        source = trace._R04Inputs(directory)
        inputs = source.projection(producer.READ_CAP+resource_replay.READ_CAP)
        result['run_id'] = inputs.receipt['run_id']
        acquisition = analysis.decode(inputs.read(resource_producer.ROLE, 128*1024))
        ledger = producer._ledger(inputs)
        snapshots, routes, ranges = producer._prefixes(inputs, ledger, acquisition)
        final = snapshots['after']
        instrumented = final.identity['reference'].rpartition('@')[2] == metrics.R04_TRANSPORT_LEAF
        scrapes, selections, stats = _decode_ledger(final.body, routes, transport=instrumented)
        result.update(native_producer=final.identity, native_ledger=stats)
        coverage = trace._r04_coverage(source)
        observers = None
        try:
            result['phase'] = producer._phase(inputs, ledger, acquisition, snapshots=snapshots,
                                              routes=routes, ranges=ranges, coverage=coverage)
            observers = _observer_set(inputs, routes)
        except _FAILURES as error:
            detail = (str(error) or type(error).__name__)[:256]
            result['phase'] = {'status': 'held', 'detail': detail}
        if refine_clocks:
            refinement = {'status': 'held'}
            result['clock_refinement'] = refinement
            if observers is not None:
                try:
                    causal = coverage['causal']
                    observers = _paired_observers(source, causal, observers)
                    refinement.update(status='paired', causal_sources=causal['clock_files'],
                                      reference=causal['reference'])
                except _FAILURES as error:
                    observers = None
                    refinement['detail'] = (str(error) or type(error).__name__)[:256]
        rows, historical_hold = _samples(
            inputs, ledger, coverage, values=(scrapes, selections), routes=routes,
            observers=observers, producer=final.identity)
        summary = _source_summary(rows)
        matched = sum(values['reproduced_rows'] for values in summary.values())
        status = 'all_observed_values_reproduced' if matched == len(rows) else 'partial_values'
        if not matched:
            status = 'held'
        result.update(status=status, rows=rows, requested_rows=len(rows), matched_rows=matched,
                      per_source=summary,
                      historical_interior_rows=sum(row['historical_interior'] for row in rows),
                      historical_gate_hold=historical_hold)
    except _FAILURES as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result


def _source_summary(rows):
    """Include every expected source, even with no matching or interior points."""
    rows_by_source = defaultdict(list)
    for row in rows:
        rows_by_source[row['source']].append(row)
    result = {}
    for source, items in rows_by_source.items():
        historical = [row for row in items if row['historical_interior']]
        result[source] = {
            'requested_rows': len(items),
            'reproduced_rows': sum(row['value_reproduced'] for row in items),
            'bounded_distinct_points': len({row['api_timestamp_ns'] for row in items
                                            if row['status'] == 'operands_time_bounded'}),
            'historical_interior_rows': len(historical),
            'historical_interior_distinct_points': len({row['api_timestamp_ns']
                                                       for row in historical}),
        }
    return result
