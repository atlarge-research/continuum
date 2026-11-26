"""Authenticate R04 Kubernetes and guest OS resource observations offline."""

import re
from types import SimpleNamespace

from modules.benchmarks.empty import clock
from modules.benchmarks.empty.trace import require
from modules.benchmarks.empty_kata.timing_inputs import (
    RAW_CLOCK, RESOURCE_CLOCK_DEADLINE, RESOURCE_CLOCK_EXTENDED_KIND, RESOURCE_CLOCK_KIND,
    RESOURCE_CLOCK_ROLE, RESOURCE_KINDS, RESOURCE_READ_LIMIT, RESOURCE_STREAM_LIMIT,
    RESOURCE_TIMEOUT_KIND, RESOURCE_TIMEOUT_LIMIT, Resources)
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from projects.columbo import analysis

READ_CAP = 8 * 1024 * 1024
STDOUT_CAP = RESOURCE_READ_LIMIT
STREAM_CAP = RESOURCE_STREAM_LIMIT
RECEIPT = re.compile(r'command-[0-9]{4}')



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


def _clock_projection(inputs, nodes, reader, report, completed_job):
    """Check the separate clock receipts and report measured acquisition fences."""
    result = {'status': 'held', 'samples': [], 'holds': [], 'producer_clock_qualified': False}
    try:
        require(reader.clocked and report['samples'], 'R04 clocked resource samples missing')
        projection = inputs.projection(2*clock.CAP+160*1024)
        receipt = analysis.decode(projection.read(RESOURCE_CLOCK_ROLE, 32*1024))
        pins = receipt['clock_files']
        errors = receipt['errors']
        deadline = errors == [RESOURCE_CLOCK_DEADLINE]
        extended = receipt['kind'] == RESOURCE_CLOCK_EXTENDED_KIND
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
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RecursionError) as error:
        result['holds'].append((str(error) or type(error).__name__)[:512])
    return result


def _owner_fences(windows):
    """Intersect the independently closed guest observation ranges."""
    return (max(left['after_ns'] for left, _right in windows.values()),
            min(right['before_ns'] for _left, right in windows.values()))


def _completion_projection(result, projection, windows, reader, report, *, completion, job):
    """Bind the optional completion fence to the exact retained Job read."""
    if completion is None:
        result['holds'].append('R04 measured completion clock fence unavailable')
        return
    label = completion['command']
    line, command = reader.index[label]
    name = job['metadata']['name']
    # Reject booleans as JSON VM IDs and exit codes.
    # pylint: disable-next=unidiomatic-typecheck
    exact_types = type(command['vm_id']) is int and type(command['returncode']) is int
    require(RECEIPT.fullmatch(label) is not None and line > reader.submission_line
            and completion['job_uid'] == job['metadata']['uid']
            and command['vm_id'] == reader.driver.controller.vm_id
            and exact_types and command['returncode'] == 0 and command['argv'] == [
                '/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                'get', 'job', name, '--ignore-not-found', '-o', 'json'],
            'R04 measured completion command differs')
    require(analysis.decode(projection.read(label+'.stdout', 64*1024)) == job
            and analysis.integer(job['status']['succeeded']) == 100,
            'R04 measured completion Job differs')
    stderr = projection.read(label+'.stderr', 64*1024)
    require(not stderr or accept_kubectl_trace_stderr(stderr),
            'R04 measured completion stderr differs')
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


def replay(inputs, nodes, controller, worker, *, submission, owner_boot, completed_job):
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
        driver = _driver(recorded['identities'], nodes, controller, worker, placement)
        require(submission is not None, 'Missing authenticated R04 resource Job submission')
        reader = _Replay(projection, driver, submission['command']['line'], clocked=clocked)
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
            complete = (not recorded['errors'] and recorded['stop_reason'] != 'fixed_sample_cap'
                        and len(reader.sources) == 6
                        and min(report['advancing_scrapes'].values()) >= 2
                        and not any(row['missing'] for row in report['samples']))
            if (report['advancing_scrapes'] != recorded['advancing_scrapes']
                    or reader.read_bytes != analysis.integer(recorded['read_bytes'])
                    or complete is not recorded['complete']):
                report['holds'].append('R04 resource summary differs from raw responses')
            elif complete:
                report['status'] = 'observations_verified'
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
            report['clock_window'] = _clock_projection(inputs, nodes, reader, report, completed_job)
    return report
