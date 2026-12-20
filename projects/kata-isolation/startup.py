"""Generate one R07 startup scaling experiment for the ordinary Continuum CLI."""

import argparse
import json
import os
from pathlib import Path
import re

import yaml


PROJECT = Path(__file__).resolve().parent
ARMS = {
    'runc': ('runc', 'overlayfs'),
    'kata-qemu-overlayfs': ('kata-qemu', 'overlayfs'),
    'kata-qemu-devmapper': ('kata-qemu', 'devmapper'),
    'kata-fc-devmapper': ('kata-fc', 'devmapper'),
}


class _Dumper(yaml.SafeDumper):
    """Indent sequence items below their parent keys."""

    def increase_indent(self, flow=False, indentless=False):
        super().increase_indent(flow, indentless=False)


def _check(row, expected):
    if any(key not in row or type(row[key]) is not type(value) or row[key] != value
           for key, value in expected.items()):
        raise ValueError('Startup case disagrees with its scaling protocol')


def select(case_id, cases):
    """Check one catalog entry. Return a generated document only for untracked inputs."""
    match = re.fullmatch(r'r07-start-(strong|weak)-([a-z-]+)-w([124])', case_id)
    selected = [case for case in cases if case['id'] == case_id]
    if match is None or match[2] not in ARMS or len(selected) != 1:
        raise ValueError(f'Expected one supported startup case: {case_id}')
    scale, arm, count = match.groups()
    workers = int(count)
    if arm == 'kata-qemu-devmapper' and (scale != 'strong' or workers == 4):
        raise ValueError('QEMU/devmapper needs strong scaling with one or two workers')
    case, = selected
    runtime, filesystem = ARMS[arm]
    per_worker = 100//workers if scale == 'strong' else 25
    cores, memory, seconds = {100: (8, 64, 180), 50: (6, 32, 120), 25: (4, 16, 60)}[per_worker]
    _check(case, {'pass': 'start', 'scale': scale, 'workers': workers,
                  'pods_per_worker': per_worker, 'runtime': runtime,
                  'runtime_filesystem': filesystem})
    archive = case['archived_configuration']
    declared = filesystem if runtime == 'kata-qemu' else None
    _check(archive, {'cloud_vms': workers+1, 'vcpus_per_vm': cores, 'memory_gib_per_vm': memory,
                     'cpu_pin': True, 'pods_per_worker': per_worker, 'sleep_time': seconds,
                     'resource_manager': 'kubecontrol' if runtime == 'runc' else 'kube_kata',
                     'application': 'empty' if runtime == 'runc' else 'empty_kata',
                     'declared_runtime_filesystem': declared})
    template = f'r07-start-strong-{arm}-w1'
    if case_id == template:
        return case, None
    document = yaml.safe_load((PROJECT/(template+'.yaml')).read_bytes())
    cluster, = document['infrastructure']['clusters']
    vms = cluster['resources']['vms']
    _check(vms, {'count': 2})
    vms['count'] = workers+1
    vms['spec'].update(cores=cores, memory_gb=memory)
    benchmark = document['benchmark']
    _check(benchmark, {'id': template, 'type': 'kube_startup'})
    _check(benchmark['config'], {'runtime': runtime})
    benchmark['id'] = case_id
    benchmark['config'].update(pods=workers*per_worker, sleep_time=seconds)
    if per_worker == 50:
        benchmark['config']['phase_capture'] = True
    return case, document


def experiment(case_id, cases):
    """Generate only inputs without a checked-in experiment."""
    _, document = select(case_id, cases)
    if document is None:
        raise ValueError('Use the checked-in one-worker strong input')
    return document


def render(document):
    """Return the exact bytes for the resolved experiment lock."""
    return yaml.dump(document, Dumper=_Dumper, explicit_start=True, sort_keys=False).encode()


def generate(case_id, output_dir):
    """Write a private experiment without replacing another selection."""
    catalog = json.loads((PROJECT/'cases.json').read_bytes())
    raw = render(experiment(case_id, catalog['cases']))
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = output_dir/(case_id+'.yaml')
    with open(path, 'xb',
              opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(raw)
    return path


def main():
    """Generate an input only. VM admission and execution belong to Continuum."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case_id', help='Weak or multi-worker startup ID from cases.json')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        print(generate(args.case_id, args.output_dir))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
