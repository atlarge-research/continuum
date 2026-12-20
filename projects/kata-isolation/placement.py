"""Check two native QEMU placement observations for one moved R07 result."""

import argparse
import importlib.util
from pathlib import Path
import re

from input.configuration.runtime_receipt import canonical_json, decode_json
from input.configuration.validation_utils import is_int
from modules.benchmarks.analysis import integer, read_input, require, sha
from modules.infrastructure.qemu.cpu_affinity import bandwidth, masks
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r07_results', PROJECT/'results.py')
results = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(results)
_STUDIES = ('cpu', 'memory', 'startup')
_VIRSH = ['env', 'LC_ALL=C', 'virsh', '--connect', 'qemu:///system']
_QUOTA = {'vcpu_period': 100000, 'vcpu_quota': 100000}


def _topology(raw, machine):
    """Read the recorded machine ID and lscpu -p=CPU,CORE,SOCKET,ONLINE snapshot."""
    identity, *lines = raw.decode('ascii').splitlines()
    require(identity == machine and re.fullmatch('[a-f0-9]{32}', identity)
            and identity != '0'*32, 'R07 placement host differs')
    cores = {}
    header = False
    for line in lines:
        if line.startswith('#') and not header:
            header = line == '# CPU,Core,Socket,Online'
            continue
        require(header and re.fullmatch(r'[0-9]+,[0-9]+,[0-9]+,[YN]', line),
                'Unexpected lscpu format')
        cpu, core, socket, online = line.split(',')
        index = int(cpu)
        require(index not in cores, 'Repeated CPU in topology')
        cores[index] = (int(socket), int(core)) if online == 'Y' else None
    return cores


def _pins(query, guest, resource, images):
    """Join both native queries to this exact VM and check the recorded projections."""
    require(resource.vm_id == guest.vm_id == integer(query['vm_id'])
            and query['owner_id'] == 'local' and query['name'] == guest.name
            and query['uuid'] == guest.uuid
            and query['disks'] == [str(images/(guest.name+'.qcow2')),
                                   str(images/f'user_data_{guest.name}.img')],
            'R07 placement VM or disks differ')
    require(query['argv'] == _VIRSH+['vcpuinfo', guest.uuid] and query['stderr'] == ''
            and 'error' not in query, 'Unexpected vcpuinfo query')
    pins = query['planned_pins']
    require(isinstance(pins, list) and len(pins) == resource.spec.cores
            and all(is_int(cpu) and cpu >= 0 for cpu in pins), 'Invalid R07 pins')
    expected = {i: (cpu,) for i, cpu in enumerate(pins)}
    require(masks(query['stdout']) == expected
            and canonical_json(query['observed_masks']) == canonical_json(expected),
            'Native vCPU affinity differs')
    scheduler = query['scheduler']
    require(resource.spec.cpu_quota == 1
            and scheduler['argv'] == _VIRSH+['schedinfo', '--live', guest.uuid]
            and scheduler['status'] == 'verified-positive-bandwidth'
            and scheduler['stderr'] == '' and 'error' not in scheduler,
            'Unexpected live scheduler query')
    actual = bandwidth(scheduler['stdout'])
    require(all(actual[key] == value for key, value in _QUOTA.items())
            and canonical_json(scheduler['expected']) == canonical_json(_QUOTA)
            and canonical_json(scheduler['observed']) == canonical_json(actual),
            'Native vCPU quota or period differs')
    return pins


def observations(inputs, topology, affinity):
    """Match both point checks to the replayed Nodes and the same online physical cores."""
    invocation = inputs.document('infrastructure.invocation')
    machine = invocation['owners'][0]['machine_id']
    cores = _topology(topology, machine)
    images = Path(invocation['workspace'])/'.continuum/images'
    resources = inputs.experiment.infrastructure.resources
    guests = inputs.controller, *inputs.workers
    require(inputs.experiment.provider.config['cpu_pin'] is True, 'Expected pinned R07 VMs')
    before, after = map(decode_json, affinity.splitlines())
    times = []
    observed = []
    previous = 0
    for row in (before, after):
        start, end = integer(row['started_ns']), integer(row['completed_ns'])
        require(integer(row['schema_version']) == 1 and row['status'] == 'verified'
                and 'error' not in row and previous < start < end,
                'Incomplete or unordered R07 placement observations')
        times.append({'started_ns': start, 'completed_ns': end})
        previous = end
        current = []
        for query, guest, vm in zip(row['queries'], guests, resources, strict=True):
            pins = _pins(query, guest, vm, images)
            current.append({'vm_id': guest.vm_id, 'uuid': guest.uuid, 'pins': pins,
                            'socket_core': [cores.get(cpu) for cpu in pins]})
        physical = [pair for vm in current for pair in vm['socket_core']]
        require(None not in physical and len(set(physical)) == len(physical),
                'Unknown, offline or shared physical core')
        require(not observed or current == observed, 'R07 guest pins changed')
        observed = current
    return {
        'scope': 'Two ordered affinity and live scheduler observations on the reported host',
        'scientific_qualified': False, 'continuous_enforcement_verified': False,
        'host_sha256': sha(machine.encode()),
        'workspace_sha256': sha(invocation['workspace'].encode()),
        'topology_sha256': sha(topology), 'affinity_sha256': sha(affinity),
        'observations': times, 'guests': observed, **_QUOTA,
    }


def _read(evidence):
    path, digest = evidence
    path = Path(path).absolute()
    entry = {'path': path.name, 'bytes': path.lstat().st_size, 'sha256': digest}
    return read_input(path.parent, entry, 1024**2)


def render(study, directory, topology, affinity, output_dir):
    """Use one full project replay and two explicitly pinned private host files."""
    require(study in _STUDIES, 'Unknown R07 study')
    target = kube_results.output_directory([directory], output_dir)
    reader = results.project_module(study+'_results')
    native = _read(topology), _read(affinity)
    inputs, *details = reader.verified_inputs(directory)
    if study != 'memory':
        details.append(decode_json((PROJECT/'cases.json').read_bytes())['cases'])
    row = reader.verified_case(inputs, *details)
    report = observations(inputs, *native)
    for key in ('case', 'run_id', 'lock_sha256', 'canonical_result_sha256', 'experiment_sha256'):
        report[key] = row[key]
    kube_results.write_files(target, {'placement.json': canonical_json(report)+b'\n'})


def main():
    """Read private evidence on the analysis machine without querying the original host."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('study', choices=_STUDIES)
    parser.add_argument('result', type=Path)
    parser.add_argument('--topology', nargs=2, metavar=('FILE', 'SHA256'), required=True)
    parser.add_argument('--affinity', nargs=2, metavar=('FILE', 'SHA256'), required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        render(args.study, args.result, args.topology, args.affinity, args.output_dir)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            ArithmeticError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
