"""Generate one R07 weak startup experiment for the ordinary Continuum CLI."""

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
    'kata-fc-devmapper': ('kata-fc', 'devmapper'),
}


class _Dumper(yaml.SafeDumper):
    """Indent sequence items below their parent keys."""

    def increase_indent(self, flow=False, indentless=False):
        super().increase_indent(flow, indentless=False)


def _check(row, expected):
    if any(key not in row or type(row[key]) is not type(value) or row[key] != value
           for key, value in expected.items()):
        raise ValueError('Startup case disagrees with the one-worker weak scaling protocol')


def experiment(case_id, cases):
    """Keep the pinned strong input's runtime, image and profiles for the same arm."""
    match = re.fullmatch(r'r07-start-weak-([a-z-]+)-w1', case_id)
    selected = [case for case in cases if case['id'] == case_id]
    if match is None or match[1] not in ARMS or len(selected) != 1:
        raise ValueError(f'Expected one supported weak startup case: {case_id}')
    case, = selected
    runtime, filesystem = ARMS[match[1]]
    _check(case, {'pass': 'start', 'scale': 'weak', 'workers': 1, 'pods_per_worker': 25,
                  'runtime': runtime, 'runtime_filesystem': filesystem})
    archive = case['archived_configuration']
    declared = 'overlayfs' if runtime == 'kata-qemu' else None
    _check(archive, {'cloud_vms': 2, 'vcpus_per_vm': 4, 'memory_gib_per_vm': 16,
                     'cpu_pin': True, 'pods_per_worker': 25, 'sleep_time': 60,
                     'declared_runtime_filesystem': declared})
    template = f'r07-start-strong-{match[1]}-w1'
    document = yaml.safe_load((PROJECT/(template+'.yaml')).read_bytes())
    cluster, = document['infrastructure']['clusters']
    vms = cluster['resources']['vms']
    _check(vms, {'count': 2})
    vms['spec'].update(cores=archive['vcpus_per_vm'], memory_gb=archive['memory_gib_per_vm'])
    benchmark = document['benchmark']
    _check(benchmark, {'id': template, 'type': 'kube_startup'})
    _check(benchmark['config'], {'runtime': runtime})
    benchmark['id'] = case_id
    benchmark['config'].update(pods=case['pods_per_worker'], sleep_time=archive['sleep_time'])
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
    parser.add_argument('case_id', help='r07-start-weak-{'+','.join(ARMS)+'}-w1')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        print(generate(args.case_id, args.output_dir))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
