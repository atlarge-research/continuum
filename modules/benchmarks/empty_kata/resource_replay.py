"""Authenticate R04 Kubernetes and controller OS resource observations offline."""

import re
from types import SimpleNamespace

from modules.benchmarks.empty.trace import require
from modules.benchmarks.empty_kata.timing_inputs import Resources
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from projects.columbo import analysis

READ_CAP = 8 * 1024 * 1024
STDOUT_CAP = 4 * 1024 * 1024
STREAM_CAP = 256 * 1024
RECEIPT = re.compile(r'command-[0-9]{4}')


class _Replay(Resources):
    """Use the live sample checks with bounded, authenticated command responses."""

    def __init__(self, inputs, driver, submission_line):
        super().__init__(driver)
        self.inputs = inputs
        self.submission_line = submission_line
        self.baseline = False
        self.last_line = -1
        lines = inputs.read('commands.jsonl').splitlines()
        require(len(lines) <= 2048, 'R04 resource command index bound')
        self.index = {}
        for number, line in enumerate(lines, 1):
            command = analysis.decode(line)
            label = command['receipt']
            require(label not in self.index, 'R04 duplicate resource command receipt')
            self.index[label] = (number, command)
        self.responses = iter(())

    def command(self, arguments):
        binding = next(self.responses)
        label = binding['receipt']
        require(RECEIPT.fullmatch(label) is not None, 'R04 resource command name differs')
        number, command = self.index[label]
        in_phase = (number < self.submission_line if self.baseline
                    else number > self.submission_line)
        # Reject booleans as JSON VM IDs and exit codes.
        # pylint: disable=unidiomatic-typecheck
        require(number > self.last_line and in_phase and type(command['vm_id']) is int
                and command['vm_id'] == self.driver.controller.vm_id
                and type(command['returncode']) is int and command['returncode'] == 0
                and command['argv'] == list(arguments), 'R04 resource command differs')
        self.last_line = number
        roles = {suffix: label+'.'+suffix for suffix in ('stdout', 'stderr')}
        paths = {suffix: self.inputs.artifacts[role]['path'] for suffix, role in roles.items()}
        require(binding['streams'] == paths, 'R04 resource command stream paths differ')
        raw = self.inputs.read(roles['stdout'], STREAM_CAP)
        error = self.inputs.read(roles['stderr'], STREAM_CAP)
        require(not error or arguments[0] == '/usr/bin/kubectl'
                and accept_kubectl_trace_stderr(error), 'R04 resource command stderr differs')
        self.read_bytes += len(raw)
        require(self.read_bytes <= STDOUT_CAP, 'R04 resource stdout budget exceeded')
        return analysis.decode(raw)

    def sample(self, recorded):
        """Rebuild one sample from its original bracket responses."""
        self.baseline = recorded['relation'] == 'baseline_before_timing_begin'
        commands = recorded['commands']
        require(len(commands) == 7, 'R04 resource bracket command count differs')
        lines = [self.index[row['receipt']][0] for row in commands]
        require(lines == list(range(lines[0], lines[0]+7)),
                'R04 resource bracket commands are not contiguous')
        self.responses = iter(commands)
        replayed = {'sources': {}, 'missing': []}
        os_values = self.read_sample(replayed)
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


def replay(inputs, nodes, controller, worker, *, submission, owner_boot):
    """Recover complete discrete samples and retain any partial tail as a hold."""
    projection = inputs.projection(READ_CAP)
    report = {'status': 'held', 'samples': [], 'advancing_scrapes': {}, 'holds': [],
              'continuous_coverage': False, 'clock_qualified': False,
              'csv_families_qualified': False}
    try:
        raw = projection.read('resource-inputs.json', 512 * 1024)
        recorded = analysis.decode(raw)
        report['resource_inputs_sha256'] = analysis.sha(raw)
        require(recorded['kind'] == 'KataR04RawResourceInputs'
                and isinstance(recorded['samples'], list) and 1 <= len(recorded['samples']) <= 32
                and isinstance(recorded['errors'], list)
                and isinstance(recorded['owner_boot_id'], str) and recorded['owner_boot_id']
                and (owner_boot is None or recorded['owner_boot_id'] == owner_boot),
                'R04 resource receipt shape or owner boot differs')
        report['owner_boot_id'] = recorded['owner_boot_id']
        placement, = [row['runtime_node'] for row in inputs.receipt['placements']
                      if row['role'] == 'worker' and row['vm_id'] == worker]
        driver = _driver(recorded['identities'], nodes, controller, worker, placement)
        require(submission is not None, 'Missing authenticated R04 resource Job submission')
        reader = _Replay(projection, driver, submission['command']['line'])
        end = starts = 0
        for index, sample in enumerate(recorded['samples']):
            relation = sample['relation']
            before, after = (analysis.integer(sample[key]) for key in
                             ('owner_before_ns', 'owner_after_ns'))
            observed = analysis.integer(sample['authenticated_starts_observed'])
            require(0 < before <= after and end <= before and starts <= observed <= 100,
                    'R04 resource observation brackets differ')
            if index == 0:
                require(relation == 'baseline_before_timing_begin' and sample['job_uid'] is None
                        and observed == 0,
                        'R04 resource baseline differs')
            else:
                require(sample['job_uid'] == submission['job_uid']
                    and (relation == 'measured_boundary'
                    or relation == 'after_causal_clock_shutdown'
                    and index == len(recorded['samples']) - 1), 'R04 resource Job or phase differs')
            if 'error' in sample:
                require(index == len(recorded['samples']) - 1,
                        'R04 resource error must end capture')
                report['holds'].append('Native resource sample ended with an error')
                report['partial_sample'] = index + 1
                break
            os_values = reader.sample(sample)
            require(reader.identities == recorded['identities'],
                    'R04 resource summary identity differs')
            report['samples'].append({**sample, 'controller_os': os_values})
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
    return report
