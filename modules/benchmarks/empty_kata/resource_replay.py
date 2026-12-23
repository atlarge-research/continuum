"""Authenticate R04 Kubernetes and guest OS resource observations offline."""

import csv
import io
import re
from types import SimpleNamespace

from modules.benchmarks.empty import clock
from modules.benchmarks.empty.trace import require
from modules.benchmarks.empty_kata.timing_inputs import (
    RAW_CLOCK, RESOURCE_CLOCK_CUTOFF_KIND, RESOURCE_CLOCK_DEADLINE, RESOURCE_CLOCK_EXTENDED_KIND,
    RESOURCE_CLOCK_KIND, RESOURCE_CLOCK_ROLE, RESOURCE_CUTOFF_NS, RESOURCE_KINDS,
    RESOURCE_READ_LIMIT, RESOURCE_STREAM_LIMIT, RESOURCE_TIMEOUT_KIND, RESOURCE_TIMEOUT_LIMIT,
    Resources, full_population)
from modules.benchmarks.kubernetes_metrics import metric_quantity
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.benchmarks import analysis

READ_CAP = 8 * 1024 * 1024
STDOUT_CAP = RESOURCE_READ_LIMIT
STREAM_CAP = RESOURCE_STREAM_LIMIT
RECEIPT = re.compile(r'command-[0-9]{4}')
POPULATION_REPLAY_CAP = 128 * 1024 * 1024
POPULATION_LIST_CAP = 4 * 1024 * 1024
KUBE_GET = ['/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s', 'get']
_EXPORT_ANCHOR_FIELDS = ('run_id', 'owner_clock', 'owner_boot_id', 'left_lower_ns', 'left_upper_ns',
    'right_lower_ns', 'right_upper_ns', 'origin_file', 'origin_file_sha256', 'origin_line',
    'origin_raw_sha256', 'cutoff_command', 'cutoff_stdout_path', 'cutoff_stdout_sha256')



class _RecordedTimeout(Exception):
    """End one replayed attempt after its authenticated partial command."""


class _Replay(Resources):
    """Use the live sample checks with bounded, authenticated command responses."""

    def __init__(self, inputs, driver, submission_line, *, clocked):
        super().__init__(driver, clocked=clocked)
        self.inputs = inputs
        self.submission_line = submission_line
        self.submission_label = None
        self.baseline = False
        self.last_line = -1
        self.last_serial = 0
        self.timeout_label = None
        lines = inputs.read('commands.jsonl').splitlines()
        require(len(lines) <= 2048, 'R04 resource command index bound')
        self.index = {}
        for number, line in enumerate(lines, 1):
            command = analysis.decode(line)
            label = command['receipt']
            require(label not in self.index, 'R04 duplicate resource command receipt')
            self.index[label] = (number, command)
            if number == submission_line:
                self.submission_label = label
        self.responses = iter(())

    def command(self, arguments, *, guest=None):
        binding = next(self.responses)
        guest = guest or self.driver.controller
        label = binding['receipt']
        require(RECEIPT.fullmatch(label) is not None, 'R04 resource command name differs')
        serial = int(label[-4:])
        require(serial > self.last_serial, 'R04 resource command serial differs')
        self.last_serial = serial
        if label == self.timeout_label:
            self.replay_timeout(binding, guest.vm_id, arguments)
        require('timeout' not in binding, 'R04 timeout binding on successful command')
        number, command = self.index[label]
        in_phase = (number < self.submission_line if self.baseline
                    else number > self.submission_line)
        # Reject booleans as JSON VM IDs and exit codes.
        # pylint: disable=unidiomatic-typecheck
        require(number > self.last_line and in_phase and type(command['vm_id']) is int
                and command['vm_id'] == guest.vm_id
                and type(command['returncode']) is int and command['returncode'] == 0
                and command['argv'] == list(arguments), 'R04 resource command differs')
        self.last_line = number
        raw, error = self.streams(binding)
        require(not error or arguments[0] == '/usr/bin/kubectl'
                and accept_kubectl_trace_stderr(error), 'R04 resource command stderr differs')
        return analysis.decode(raw)

    def streams(self, binding):
        """Authenticate and charge both normal and partial streams."""
        label = binding['receipt']
        roles = {suffix: label+'.'+suffix for suffix in ('stdout', 'stderr')}
        paths = {suffix: self.inputs.artifacts[role]['path'] for suffix, role in roles.items()}
        require(binding['streams'] == paths, 'R04 resource command stream paths differ')
        raw = self.inputs.read(roles['stdout'], STREAM_CAP)
        error = self.inputs.read(roles['stderr'], STREAM_CAP)
        self.read_bytes += len(raw)
        require(self.read_bytes <= STDOUT_CAP, 'R04 resource stdout budget exceeded')
        return raw, error

    def replay_timeout(self, binding, vm_id, arguments):
        """Verify only the failed command's scope and bytes, then skip its observations."""
        label = binding['receipt']
        require(self.submission_label is not None and RECEIPT.fullmatch(self.submission_label)
                and int(label[-4:]) > int(self.submission_label[-4:]),
                'R04 resource timeout precedes measured submission')
        role = label+'.timeout.json'
        require(label not in self.index
                and binding['timeout'] == self.inputs.artifacts[role]['path'],
                'R04 resource timeout stream binding differs')
        recorded = analysis.decode(self.inputs.read(role, 8192))
        counterpart = {'kind': RESOURCE_TIMEOUT_KIND, 'receipt': label,
                       'vm_id': vm_id, 'argv': list(arguments)}
        # pylint: disable-next=unidiomatic-typecheck
        require(recorded == counterpart and type(recorded['vm_id']) is int,
            'R04 resource timeout command differs')
        self.streams(binding)
        raise _RecordedTimeout

    def sample(self, recorded, *, gap=False):
        """Rebuild one sample from its original bracket responses."""
        require(not {'controller_os', 'worker_os'} & recorded.keys(),
                'R04 embedded guest OS projection differs')
        require(self.clocked or not {'owner_clock', 'worker_os_units'} & recorded.keys(),
                'R04 legacy resource sample contains clocked fields')
        self.baseline = recorded['relation'] == 'baseline_before_timing_begin'
        commands = recorded['commands']
        if gap:
            require(1 <= len(commands) <= self.command_count,
                    'R04 partial resource command count differs')
            serials = [int(row['receipt'][-4:]) for row in commands]
            require(serials == list(range(serials[0], serials[0]+len(serials))),
                    'R04 partial resource commands are not contiguous')
        else:
            require(len(commands) == self.command_count,
                    'R04 resource bracket command count differs')
        self.timeout_label = commands[-1]['receipt'] if gap else None
        successful = commands[:-1] if gap else commands
        lines = [self.index[row['receipt']][0] for row in successful]
        require(not lines or lines == list(range(lines[0], lines[0]+len(lines))),
                'R04 resource bracket commands are not contiguous')
        if self.clocked:
            require(recorded['owner_clock'] == RAW_CLOCK, 'R04 resource owner clock differs')
            end, ceiling = recorded['owner_before_ns'], recorded['owner_after_ns']
            for command in commands:
                before, after = (analysis.integer(command[key]) for key in
                                 ('owner_raw_before_ns', 'owner_raw_after_ns'))
                require(end <= before <= after <= ceiling, 'R04 owner command bracket differs')
                end = after
        self.responses = iter(commands)
        replayed = {'sources': {}, 'missing': []}
        snapshot = self.observation_state() if gap else None
        try:
            os_values = self.read_sample(replayed)
        except _RecordedTimeout:
            self.restore_observations(snapshot)
            return {}
        require(not gap, 'R04 missing replayed timeout')
        require(all(recorded[key] == value for key, value in replayed.items()),
                'R04 recorded resource observations differ from raw responses')
        return os_values


def _driver(identities, nodes, controller, worker, placement):
    names = {
        vm_id: [name for name, identity in identities['nodes'].items()
                if identity == nodes[str(vm_id)]]
        for vm_id in (controller, worker)
    }
    require(len(identities['nodes']) == 2 and all(len(rows) == 1 for rows in names.values())
            and names[controller] != names[worker] and names[worker] == [placement],
            'R04 resource Node mapping differs from runtime proof')
    return SimpleNamespace(
        controller=SimpleNamespace(name=names[controller][0], vm_id=controller),
        worker=SimpleNamespace(name=placement, vm_id=worker),
        node_identities={vm_id: nodes[str(vm_id)] for vm_id in names})


def _metrics_range(observation):
    """Cover all endpoints possible at the encoded Metrics timestamp precision."""
    return analysis.metrics_interval(observation)


def _clock_projection(inputs, nodes, reader, report, *, completed_job, measured_pods):
    """Check the separate clock receipts and report measured acquisition fences."""
    result = {'status': 'held', 'samples': [], 'holds': [], 'producer_clock_qualified': False}
    try:
        require(reader.clocked and report['samples'], 'R04 clocked resource samples missing')
        projection = inputs.projection(2*clock.CAP+160*1024)
        receipt = analysis.decode(projection.read(RESOURCE_CLOCK_ROLE, 32*1024))
        pins = receipt['clock_files']
        errors = receipt['errors']
        deadline = errors == [RESOURCE_CLOCK_DEADLINE]
        cutoff = receipt['kind'] == RESOURCE_CLOCK_CUTOFF_KIND
        extended = cutoff or receipt['kind'] == RESOURCE_CLOCK_EXTENDED_KIND
        require((extended or receipt['kind'] == RESOURCE_CLOCK_KIND) and (errors == [] or deadline)
                and set(pins) == {'node-'+key for key in nodes},
                'R04 resource clock window incomplete')
        windows = {}
        for vm_id, identity in nodes.items():
            name = 'node-'+vm_id
            role = 'resource-clock-'+name+'.json'
            artifact = projection.artifacts[role]
            raw = projection.read(role, clock.CAP)
            require(pins[name] == {'path': 'benchmark/'+role, 'bytes': len(raw),
                                   'sha256': artifact['sha256'][7:]}
                    and artifact['path'] == 'benchmark/'+role, 'R04 resource clock pin differs')
            observer = analysis.validate_causal_clock(analysis.decode(raw),
                inputs.receipt['run_id'].replace('-', ''), name, resource=extended)
            require(all(observer[key] == value for key, value in identity.items())
                    and observer['reference']['boot_id'] == report['owner_boot_id'],
                    'R04 resource clock Node/boot differs')
            windows[vm_id] = observer['samples'][0], observer['samples'][-1]
        if deadline:
            result['holds'].append(RESOURCE_CLOCK_DEADLINE)
        if extended:
            _completion_projection(result, projection, windows, reader, report,
                                   completion=receipt['completion'], job=completed_job)
        _clock_coverage(result, windows, reader.driver, report['samples'],
                        attempts=report.get('sample_attempts'))
        if cutoff:
            result['historical_cutoff'] = _historical_cutoff(
                inputs, reader, report, result, cutoff=receipt['cutoff'],
                job=completed_job, measured_pods=measured_pods, fences=_owner_fences(windows))
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RecursionError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result


def _owner_fences(windows):
    """Intersect the independently closed guest observation ranges."""
    return (max(left['after_ns'] for left, _right in windows.values()),
            min(right['before_ns'] for _left, right in windows.values()))


def _controller_query(projection, reader, label, argv, *, cap, stage):
    """Verify an exact successful native controller query and its original streams."""
    line, command = reader.index[label]
    # Reject booleans as JSON VM IDs and exit codes.
    # pylint: disable-next=unidiomatic-typecheck
    exact_types = type(command['vm_id']) is int and type(command['returncode']) is int
    require(RECEIPT.fullmatch(label) is not None and line > reader.submission_line
            and exact_types and command['vm_id'] == reader.driver.controller.vm_id
            and command['returncode'] == 0 and command['argv'] == argv,
            f'R04 {stage} command differs')
    body = analysis.decode(projection.read(label+'.stdout', cap))
    stderr = projection.read(label+'.stderr', 64*1024)
    require(not stderr or accept_kubectl_trace_stderr(stderr), f'R04 {stage} stderr differs')
    return line, body


def _completion_projection(result, projection, windows, reader, report, *, completion, job):
    """Bind the optional completion fence to the exact retained Job read."""
    if completion is None:
        result['holds'].append('R04 measured completion clock fence unavailable')
        return
    label = completion['command']
    argv = KUBE_GET+['job', job['metadata']['name'], '--ignore-not-found', '-o', 'json']
    require(completion['job_uid'] == job['metadata']['uid'],
            'R04 measured completion command differs')
    line, response = _controller_query(projection, reader, label, argv, cap=64*1024,
                                       stage='measured completion')
    require(response == job
            and analysis.integer(job['status']['succeeded']) == 100,
            'R04 measured completion Job differs')
    owner = analysis.integer(completion['owner_ns'])
    begin, end = _owner_fences(windows)
    attempts = report.get('sample_attempts', range(1, len(report['samples'])+1))
    after = None
    for attempt, sample in zip(attempts, report['samples']):
        first, last = sample['commands'][0]['receipt'], sample['commands'][-1]['receipt']
        if sample['owner_before_ns'] >= owner:
            require(first > label and reader.index[first][0] > line and after is None,
                    'R04 completion sample order differs')
            after = attempt
        else:
            require(sample['owner_after_ns'] <= owner and last < label
                    and reader.index[last][0] < line,
                    'R04 completion sample order differs')
    enclosed = begin <= owner <= end
    result['measured_completion'] = {'command': label, 'owner_ns': owner,
                                     'owner_enclosed': enclosed, 'sample_after': after}
    if not enclosed:
        result['holds'].append('R04 measured completion outside owner clock fences')


def _first_full_poll(projection, reader, population, job, measured_pods):
    """Replay each exact measured list through the proposed first full population."""
    meta = job['metadata']
    label = population['command']
    candidate, _command = reader.index[label]
    labels = {name: meta['labels'][name] for name in ('continuum.io/phase', 'continuum.io/run')}
    selector = ','.join(key+'='+value for key, value in sorted(labels.items()))
    argv = KUBE_GET+['pods', '-l', selector, '-o', 'json']
    previous = reader.submission_label
    require(RECEIPT.fullmatch(previous) is not None, 'R04 population submission serial differs')
    prior_lists = 0
    for key, (line, command) in reader.index.items():
        if not reader.submission_line < line <= candidate or command['argv'] != argv:
            continue
        require(previous < key <= label, 'R04 measured population serial order differs')
        _line, body = _controller_query(projection, reader, key, argv, cap=POPULATION_LIST_CAP,
                                        stage='measured population')
        previous = key
        require(body['kind'] == 'List' and body['apiVersion'] == 'v1',
                'R04 measured population List differs')
        rows = body['items']
        uids = {row['metadata']['uid'] for row in rows}
        names = {row['metadata']['name'] for row in rows}
        require(len(rows) == len(uids) == len(names) <= 100
                and all(_population_member(row['metadata'], meta, labels, measured_pods)
                        for row in rows),
                'R04 measured population Pod scope differs')
        if full_population(rows):
            require(key == label and uids == measured_pods.keys(),
                    'R04 first full measured population differs')
            return candidate, prior_lists
        prior_lists += 1
    raise ValueError('R04 first full measured population missing')


def _population_member(metadata, job, labels, measured_pods):
    """Require native Pod ownership and invocation labels for one retained list row."""
    owners = [ref for ref in metadata.get('ownerReferences', []) if ref.get('controller') is True]
    return (metadata['namespace'] == 'default'
            and measured_pods.get(metadata['uid']) == metadata['name']
            and all(metadata['labels'].get(key) == value for key, value in labels.items())
            and len(owners) == 1 and owners[0].get('kind') == 'Job'
            and owners[0].get('uid') == job['uid'] and owners[0].get('name') == job['name'])


def _historical_cutoff(inputs, reader, report, clocks, *, cutoff, job, measured_pods, fences):
    """Check acquisition at the right edge without qualifying the historical CSV."""
    result = {'status': 'held', 'holds': []}
    try:
        result['holds'].extend(cutoff['holds'])
        population = cutoff['population']
        require(population is not None, 'R04 first full population unavailable')
        label = population['command']
        before, after = (analysis.integer(population[key]) for key in
                         ('owner_before_ns', 'owner_after_ns'))
        result['candidate'] = {'command': label, 'owner_before_ns': before, 'owner_after_ns': after}
        completion = clocks['measured_completion']
        require(0 < fences[0] <= before <= after <= completion['owner_ns'] <= fences[1]
                and population['job_uid'] == job['metadata']['uid'],
                'R04 first full population owner fence differs')
        projection = inputs.projection(POPULATION_REPLAY_CAP)
        line, prior_lists = _first_full_poll(projection, reader, population, job, measured_pods)
        completion_line = reader.index[completion['command']][0]
        require(line < completion_line and label < completion['command'],
                'R04 first full population follows completion')
        begin = before+RESOURCE_CUTOFF_NS
        end = after+RESOURCE_CUTOFF_NS
        result.update(prior_lists_verified=prior_lists, cutoff_begin_owner_ns=begin,
                      cutoff_end_owner_ns=end)
        edge = _cutoff_sample(reader, report, clocks,
                              population_fence=(label, line, before, after), target=end)
        require(edge is not None, 'R04 historical cutoff lacks enclosed right-edge sample')
        if edge['owner_before_ns'] >= completion['owner_ns']:
            _cutoff_job(projection, reader, cutoff['job_recheck'], job,
                        completion_label=completion['command'], edge=edge,
                        not_before=max(end, completion['owner_ns']))
        else:
            require(cutoff['job_recheck'] is None, 'R04 unexpected cutoff Job recheck')
        result['right_edge_attempt'] = edge['attempt']
        if not result['holds']:
            result['status'] = 'right_edge_observed'
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RecursionError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result


def _cutoff_sample(reader, report, clocks, *, population_fence, target):
    """Verify acquisition order against the original population query's position."""
    label, line, before, after = population_fence
    edge = None
    for indexed, sample in zip(clocks['samples'], report['samples']):
        first, last = sample['commands'][0]['receipt'], sample['commands'][-1]['receipt']
        if reader.index[last][0] < line:
            require(last < label and sample['owner_after_ns'] <= before,
                    'R04 cutoff population sample order differs')
        else:
            require(first > label and reader.index[first][0] > line
                    and sample['owner_before_ns'] >= after,
                    'R04 cutoff population sample order differs')
        if edge is None and indexed['owner_enclosed'] and sample['owner_before_ns'] >= target:
            edge = {**sample, 'attempt': indexed['sample']}
    return edge


def _cutoff_job(projection, reader, recheck, job, *, completion_label, edge, not_before):
    """Authenticate the retained successful Job before any post-completion tail sample."""
    require(recheck is not None, 'R04 cutoff Job recheck missing')
    argv = KUBE_GET+['job', job['metadata']['name'], '--ignore-not-found', '-o', 'json']
    line, row = _controller_query(projection, reader, recheck['command'], argv, cap=64*1024,
                                  stage='cutoff Job recheck')
    first = edge['commands'][0]['receipt']
    require(completion_label < recheck['command'] < first
            and reader.index[completion_label][0] < line < reader.index[first][0]
            and not_before <= analysis.integer(recheck['owner_ns']) <= edge['owner_before_ns']
            and row['spec'] == job['spec'] and analysis.integer(row['status']['succeeded']) == 100
            and all(row['metadata'][key] == job['metadata'][key]
                    for key in ('namespace', 'name', 'uid', 'labels')),
            'R04 cutoff Job recheck identity or order differs')


def _clock_coverage(result, windows, driver, samples, *, attempts=None):
    """Keep numeric Metrics coverage explicitly separate from clock attribution."""
    begin, end = _owner_fences(windows)
    for index, sample in zip(attempts or range(1, len(samples)+1), samples):
        owner = begin <= sample['owner_before_ns'] <= sample['owner_after_ns'] <= end
        outside = []
        for source, observation in sorted(sample['sources'].items()):
            guest = driver.worker if source == 'nodes/'+driver.worker.name else driver.controller
            left, right = windows[str(guest.vm_id)]
            lower, upper = _metrics_range(observation)
            if not left['wall_ns'] <= lower <= upper <= right['wall_ns']:
                outside.append(source)
        result['samples'].append({'sample': index, 'owner_enclosed': owner,
                                  'metrics_outside_provisional_wall_range': outside})
    if not all(row['owner_enclosed'] for row in result['samples']):
        result['holds'].append('R04 resource acquisition outside owner clock fences')
    elif any(row['metrics_outside_provisional_wall_range'] for row in result['samples']):
        result['holds'].append('R04 Metrics windows outside provisional wall ranges')
    elif not result['holds']:
        result['status'] = 'enclosures_observed'


def replay(inputs, nodes, controller, worker, *, submission, owner_boot, completed_job,
           measured_pods):
    """Recover complete discrete samples and retain any partial tail as a hold."""
    projection = inputs.projection(READ_CAP)
    reader = None
    gaps, attempts = [], []
    report = {'status': 'held', 'samples': [], 'advancing_scrapes': {}, 'holds': [],
              'continuous_coverage': False, 'clock_qualified': False,
              'csv_families_qualified': False}
    try:
        raw = projection.read('resource-inputs.json', 512 * 1024)
        recorded = analysis.decode(raw)
        report['resource_inputs_sha256'] = analysis.sha(raw)
        require(recorded['kind'] in RESOURCE_KINDS
                and isinstance(recorded['samples'], list) and 1 <= len(recorded['samples']) <= 32
                and isinstance(recorded['errors'], list)
                and isinstance(recorded['owner_boot_id'], str) and recorded['owner_boot_id']
                and (owner_boot is None or recorded['owner_boot_id'] == owner_boot),
                'R04 resource receipt shape or owner boot differs')
        report['owner_boot_id'] = recorded['owner_boot_id']
        clocked = recorded['kind'] == RESOURCE_KINDS[1]
        if clocked:
            require(recorded['owner_clock'] == RAW_CLOCK, 'R04 resource owner clock differs')
            report['owner_clock'] = RAW_CLOCK
        placement, = [row['runtime_node'] for row in inputs.receipt['placements']
                      if row['role'] == 'worker' and row['vm_id'] == worker]
        require(submission is not None, 'Missing authenticated R04 resource Job submission')
        reader = _Replay(
            projection, _driver(recorded['identities'], nodes, controller, worker, placement),
            submission['command']['line'], clocked=clocked,
        )
        end = starts = 0
        for index, sample in enumerate(recorded['samples']):
            relation = sample['relation']
            observed = analysis.integer(sample['authenticated_starts_observed'])
            require(starts <= observed <= 100, 'R04 resource observed Start count differs')
            if index == 0:
                require(relation == 'baseline_before_timing_begin' and sample['job_uid'] is None
                        and observed == 0,
                        'R04 resource baseline differs')
            else:
                require(sample['job_uid'] == submission['job_uid']
                    and (relation == 'measured_boundary'
                    or relation == 'after_causal_clock_shutdown'
                    and index == len(recorded['samples']) - 1), 'R04 resource Job or phase differs')
            gap = sample.get('resume_after_timeout') is True
            if 'error' in sample and not gap:
                require(index == len(recorded['samples']) - 1,
                        'R04 resource error must end capture')
                report['holds'].append('Native resource sample ended with an error')
                report['partial_sample'] = index + 1
                break
            before, after = (analysis.integer(sample[key]) for key in
                             ('owner_before_ns', 'owner_after_ns'))
            require(0 < before <= after and end <= before, 'R04 resource brackets differ')
            if gap:
                require(clocked and attempts and relation == 'measured_boundary'
                        and sample['error']['type'] == 'CaptureFailure'
                        and sample['error'] in recorded['errors']
                        and len(gaps) < RESOURCE_TIMEOUT_LIMIT, 'R04 resource timeout gap differs')
                reader.sample(sample, gap=True)
                gaps.append(index+1)
                end, starts = after, observed
                continue
            os_values = reader.sample(sample)
            require(reader.identities == recorded['identities'],
                    'R04 resource summary identity differs')
            report['samples'].append({**sample, **os_values})
            attempts.append(index+1)
            end, starts = after, observed
            report['advancing_scrapes'] = {
                source: row['distinct'] for source, row in reader.sources.items()
            }
        if not report['holds']:
            verified = (not recorded['errors'] and recorded['stop_reason'] != 'fixed_sample_cap'
                        and len(reader.sources) == 6
                        and min(report['advancing_scrapes'].values()) >= 2)
            complete = verified and not any(row['missing'] for row in report['samples'])
            if (report['advancing_scrapes'] != recorded['advancing_scrapes']
                    or reader.read_bytes != analysis.integer(recorded['read_bytes'])
                    or complete is not recorded['complete']):
                report['holds'].append('R04 resource summary differs from raw responses')
            elif complete:
                report['status'] = 'observations_verified'
            elif verified:
                report['status'] = 'observations_with_gaps'
                report['holds'].append('Missing selected Metrics observations')
            else:
                report['holds'].append('R04 resource coverage incomplete')
    except (KeyError, TypeError, ValueError, AttributeError, OSError, StopIteration,
            UnicodeError, RecursionError) as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    if gaps:
        report['timeout_gaps'] = gaps
        report['sample_attempts'] = attempts
        report['holds'].append('Resource capture skipped timed-out attempts')
    if RESOURCE_CLOCK_ROLE in inputs.artifacts:
        if reader is None:
            report['clock_window'] = {'status': 'held', 'samples': [],
                'producer_clock_qualified': False, 'holds': ['R04 resource input unavailable']}
        else:
            report['clock_window'] = _clock_projection(
                inputs, nodes, reader, report, completed_job=completed_job,
                measured_pods=measured_pods)
    return report


def _stdout_pin(artifacts, command):
    """Read the manifest pin already authenticated during resource replay."""
    require(RECEIPT.fullmatch(command) is not None, 'R04 export native command differs')
    artifact = artifacts[command+'.stdout']
    return artifact['path'], artifact['sha256'][7:]


def _os_export_point(sample, attempt, role, artifacts):
    """Keep one guest's original operands and exact command attribution."""
    values = sample[role+'_os']
    boot = values['boot_id']
    (node, identity), = ((name, identity) for name, identity
                         in sample['identities']['nodes'].items() if identity['boot_id'] == boot)
    require(len(sample['commands']) == 8, 'R04 export requires clocked OS commands')
    position = 4 if role == 'controller' else 5
    command = sample['commands'][position]
    path, digest = _stdout_pin(artifacts, command['receipt'])
    require(path == command['streams']['stdout'], 'R04 OS export stream differs')
    units = sample['os_units' if role == 'controller' else 'worker_os_units']
    total, used, *_rest = values['free_mem_row_bytes']
    require(0 <= used <= total and total > 0, 'R04 native free memory ratio differs')
    return {'node': node, 'node_uid': identity['node_uid'], 'boot_id': boot,
            'cpu': values['cpu_ticks'][:8], 'memory': (used, total),
            'clock_ticks': units['clock_ticks_per_second'], 'attempt': attempt,
            'owner': (sample['owner_before_ns'], sample['owner_after_ns']),
            'brackets': values['read_brackets'], 'source': (command['receipt'], path, digest)}


def _os_endpoint(point, bracket):
    if point is None:
        return ('',)*10
    return (point['attempt'], *point['owner'], *point['brackets'][bracket], *point['source'])


def _os_cpu_fraction(before, after):
    require((before['node'], before['node_uid'], before['boot_id'], before['clock_ticks'])
            == (after['node'], after['node_uid'], after['boot_id'], after['clock_ticks'])
            and before['brackets']['stat'][3] < after['brackets']['stat'][0],
            'R04 OS interval boot, node or local read order differs')
    delta = [right-left for left, right in zip(before['cpu'], after['cpu'], strict=True)]
    total = sum(delta)
    require(len(delta) == 8 and min(delta) >= 0 and total > 0,
            'R04 OS CPU delta differs')
    return total-delta[3], total


def _resource_origin(coverage):
    """Find the same native submission point in every authenticated Pod trace."""
    stages = coverage['causal'].get('stages', {})
    submission = coverage.get('submission', {})
    pods = coverage.get('pods', [])
    rows = stages.get('pods', [])
    cohort = {row['pod_uid'] for row in pods}
    require(stages.get('kind') == 'KataR04AdjacentStageBounds'
            and len(pods) == len(cohort) == len(rows) == 100
            and {row['pod_uid'] for row in rows} == cohort,
            'R04 export requires a complete 0400 origin cohort')
    controller = f"node-{analysis.integer(submission.get('vm_id'))}"
    submitted_ns = analysis.integer(submission.get('timestamp_ns'))
    common = None
    for row in rows:
        candidates = [boundary for boundary in row['boundaries'] if boundary['code'] == '0400']
        require(len(candidates) == 1, 'R04 export requires one 0400 origin per Pod')
        point, = candidates
        interval = point.get('interval', {})
        require(point.get('status') == 'enclosed' and point.get('clock_id') == controller
                and point.get('boot_id') and point.get('node_uid')
                and point.get('timestamp_ns') == interval.get('raw_ns') == submitted_ns
                and point.get('source') == submission,
                'R04 export requires the authenticated 0400 submission origin')
        require(common is None or point == common, 'R04 export common 0400 origin differs')
        common = point
    return common


def _resource_export(coverage, artifacts, *, allow_metric_gaps=False):
    """Select fully enclosed authenticated acquisitions from one V3 window."""
    # pylint: disable=too-many-locals
    resource = coverage.get('resource_replay', {})
    require(resource.get('status') == 'observations_verified'
            or allow_metric_gaps and resource.get('status') == 'observations_with_gaps',
            'R04 export requires complete authenticated resource replay')
    causal = coverage.get('causal', {})
    reference = causal.get('reference', {})
    require(causal.get('status') == 'verified'
            and reference.get('clock') == resource.get('owner_clock') == RAW_CLOCK
            and reference.get('boot_id') == resource.get('owner_boot_id'),
            'R04 export requires verified resource replay on the same owner clock')
    origin = _resource_origin(coverage)
    left_min = analysis.integer(origin['interval']['lower_ns'])-10**9
    left_max = analysis.integer(origin['interval']['upper_ns'])-10**9
    clock_window = resource.get('clock_window', {})
    cutoff = clock_window.get('historical_cutoff', {})
    require(cutoff.get('status') == 'right_edge_observed', 'R04 export needs the V3 cutoff')
    right_min = analysis.integer(cutoff['cutoff_begin_owner_ns'])
    right_max = analysis.integer(cutoff['cutoff_end_owner_ns'])
    candidate = cutoff['candidate']
    require(left_min <= left_max < right_min <= right_max
            and right_min == candidate['owner_before_ns']+RESOURCE_CUTOFF_NS
            and right_max == candidate['owner_after_ns']+RESOURCE_CUTOFF_NS,
            'R04 export cutoff is unavailable')
    origin_source = origin['source']
    anchors = (coverage['run_id'], RAW_CLOCK, reference['boot_id'], left_min, left_max, right_min,
               right_max, origin_source['file'], origin_source['file_sha256'],
               origin_source['line'], origin_source['raw_sha256'], candidate['command'],
               *_stdout_pin(artifacts, candidate['command']))
    samples = resource['samples']
    attempts = tuple(resource.get('sample_attempts', range(1, len(samples)+1)))
    fences = {row['sample']: row['owner_enclosed'] for row in clock_window['samples']}
    require(list(attempts) == sorted(set(attempts)) and set(fences) == set(attempts)
            and len(samples) == len(attempts), 'R04 export attempt mapping differs')
    selected = [(attempt, sample) for attempt, sample in zip(attempts, samples, strict=True)
                if left_max < sample['owner_before_ns'] <= sample['owner_after_ns'] < right_min]
    require(selected, 'R04 export has no interior observations')
    require(all(fences[attempt] is True for attempt, _sample in selected),
            'R04 export acquisition is outside owner fences')
    return anchors, selected


def os_resource_csv(coverage, artifacts):
    """Export discrete native ratios using only full brackets inside the open window."""
    anchors, selected = _resource_export(coverage, artifacts, allow_metric_gaps=True)
    out = io.StringIO(newline='')
    writer = csv.writer(out, lineterminator='\n')
    endpoint = ('attempt', 'owner_acquisition_lower_ns', 'owner_acquisition_upper_ns',
                'guest_raw_lower_ns', 'guest_wall_lower_ns', 'guest_wall_upper_ns',
                'guest_raw_upper_ns', 'command', 'stdout_path', 'stdout_sha256')
    writer.writerow((*_EXPORT_ANCHOR_FIELDS,
        'guest_role', 'node_name', 'node_uid', 'boot_id', 'metric', 'numerator', 'denominator',
        'clock_ticks_per_second', *('start_'+field for field in endpoint),
        *('end_'+field for field in endpoint), 'scientific_qualified'))
    prior = {}
    for attempt, sample in selected:
        for role in ('controller', 'worker'):
            point = _os_export_point(sample, attempt, role, artifacts)
            identity = (role, point['node'], point['node_uid'], point['boot_id'])
            writer.writerow((*anchors, *identity, 'free_used_bytes', *point['memory'], '',
                             *_os_endpoint(None, 'free'), *_os_endpoint(point, 'free'), 'false'))
            before = prior.get(role)
            if before is not None and before['attempt']+1 == attempt:
                value = _os_cpu_fraction(before, point)
                writer.writerow((*anchors, *identity, 'cpu_nonidle_ticks', *value,
                                 point['clock_ticks'], *_os_endpoint(before, 'stat'),
                                 *_os_endpoint(point, 'stat'), 'false'))
            prior[role] = point
    return out.getvalue()


def _metrics_export_values(native):
    stamp = native['timestamp_ns']
    start, end = analysis.metrics_interval(native)
    cpu, memory = (native['usage'][key] for key in ('cpu', 'memory'))
    millicores = metric_quantity(cpu)*1000
    mib = metric_quantity(memory)/1024**2
    return (native['timestamp'], stamp, end, native['window'], start, end, cpu,
            millicores.numerator, millicores.denominator, memory, mib.numerator, mib.denominator,
            'true' if native['advancing'] else 'false')


def _metrics_export_identity(source, identities):
    """Associate the reported names with independently bracketed API identities."""
    kind, name = source.split('/', 1)
    identity = identities[kind][name]
    if kind == 'nodes':
        return 'NodeMetrics', '', name, name, identity['node_uid'], identity['boot_id'], '', '', '', ''
    node = identities['nodes'][identity['node_name']]
    return ('PodMetrics', 'kube-system', name, identity['node_name'], node['node_uid'],
            node['boot_id'], identity['pod_uid'], identity['container_name'],
            identity['container_id'], identity['component'])


def metrics_resource_csv(coverage, artifacts):
    """Export exact bounded aggregate quantities with their original API response custody."""
    anchors, selected = _resource_export(coverage, artifacts, allow_metric_gaps=True)
    out = io.StringIO(newline='')
    writer = csv.writer(out, lineterminator='\n')
    fields = ('metrics_timestamp', 'encoded_end_lower_ns', 'encoded_end_upper_ns',
              'metrics_cpu_window', 'encoded_cpu_window_lower_ns', 'encoded_cpu_window_upper_ns',
              'cpu_quantity', 'cpu_millicores_numerator', 'cpu_millicores_denominator',
              'memory_quantity', 'memory_mib_numerator', 'memory_mib_denominator', 'advancing')
    writer.writerow((*_EXPORT_ANCHOR_FIELDS, 'attempt', 'owner_acquisition_lower_ns',
        'owner_acquisition_upper_ns', 'kind', 'namespace', 'name', 'bracket_node_name',
        'bracket_node_uid', 'bracket_node_boot_id', 'bracket_pod_uid', 'bracket_container_name',
        'bracket_container_id', 'bracket_component', 'metrics_command', 'metrics_stdout_path',
        'metrics_stdout_sha256', 'metrics_owner_raw_lower_ns', 'metrics_owner_raw_upper_ns',
        'before_nodes_command', 'before_pods_command', 'after_nodes_command', 'after_pods_command',
        *fields, 'producer_clock_qualified', 'scientific_qualified'))
    observed = set()
    for attempt, sample in selected:
        identities, sources = sample['identities'], sample['sources']
        commands, missing = sample['commands'], sample['missing']
        expected = {kind+'/'+name for kind in ('nodes', 'pods') for name in identities[kind]}
        require(len(commands) == 8 and len(identities['nodes']) == 2
                and len(identities['pods']) == 4 and len(sources) + len(missing) == 6
                and set(sources).union(missing) == expected,
                'R04 aggregate export source cohort differs')
        observed.update(sources)
        fences = tuple(commands[index]['receipt'] for index in (0, 1, 6, 7))
        for source in sorted(expected):
            values = (('',)*len(fields) if source in missing
                      else _metrics_export_values(sources[source]))
            identity = _metrics_export_identity(source, identities)
            command = commands[2 if identity[0] == 'NodeMetrics' else 3]
            path, digest = _stdout_pin(artifacts, command['receipt'])
            require(path == command['streams']['stdout'], 'R04 aggregate export stream differs')
            writer.writerow((*anchors, attempt, sample['owner_before_ns'], sample['owner_after_ns'],
                *identity, command['receipt'], path, digest, command['owner_raw_before_ns'],
                command['owner_raw_after_ns'], *fences, *values, 'false', 'false'))
    require(len(observed) == 6, 'R04 aggregate source missing throughout the reporting window')
    return out.getvalue()
