"""Generate one R07 CPU experiment for the ordinary Continuum CLI."""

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
    """Indent sequence items below their parent keys in generated experiments."""

    def increase_indent(self, flow=False, indentless=False):
        super().increase_indent(flow, indentless=False)


def experiment(case_id, cases):
    """Match the study label to its exact scale and per-worker Pod count."""
    match = re.fullmatch(r'r07-cpu-(strong|weak)-([a-z-]+)-w([124])', case_id)
    selected = [row for row in cases if row['id'] == case_id]
    if match is None or match[2] not in ARMS or len(selected) != 1:
        raise ValueError(f'Expected one supported CPU case: {case_id}')
    case, = selected
    scale, arm, count = match.groups()
    runtime, filesystem = ARMS[arm]
    workers = int(count)
    expected = {'pass': 'cpu', 'scale': scale, 'runtime': runtime,
                'runtime_filesystem': filesystem, 'workers': workers,
                'pods_per_worker': 8 if scale == 'weak' else 8//workers}
    if any(type(case.get(key)) is not type(value) or case[key] != value
           for key, value in expected.items()):
        raise ValueError(f'CPU case disagrees with scaling protocol: {case_id}')

    document = yaml.safe_load((PROJECT/'r07-cpu-runc-w1-p8.yaml').read_bytes())
    cluster, = document['infrastructure']['clusters']
    cluster['resources']['vms']['count'] = 1+workers
    document['use']['software'] = f'kata-study-{runtime}-local'
    benchmark = document['benchmark']
    benchmark['id'] = 'cpu-'+runtime
    benchmark['config'].update(runtime=runtime, pods=workers*expected['pods_per_worker'])
    return document


def render(document):
    """Return the exact bytes used for the experiment source in a resolved lock."""
    return yaml.dump(document, Dumper=_Dumper, explicit_start=True, sort_keys=False).encode()


def generate(case_id, output_dir, *, archive_cores=False):
    """Write a private experiment without replacing an earlier selection."""
    catalog = json.loads((PROJECT/'cases.json').read_bytes())
    document = experiment(case_id, catalog['cases'])
    if archive_cores:
        if (case_id != 'r07-cpu-strong-kata-qemu-overlayfs-w2'
                or case_id != catalog['cpu_comparison']['archive_exception']):
            raise ValueError('Only two-worker strong Kata QEMU has a separate CPU allocation')
        case, = (row for row in catalog['cases'] if row['id'] == case_id)
        if case['archived_configuration']['vcpus_per_vm'] != 4:
            raise ValueError('Expected four vCPUs in the archived configuration')
        cluster, = document['infrastructure']['clusters']
        cluster['resources']['vms']['spec']['cores'] = 4
        case_id += '-archive-cores'
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = output_dir/(case_id+'.yaml')
    with open(path, 'xb',
              opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(render(document))
    return path


def main():
    """Generate an input only. VM admission and execution belong to Continuum."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case_id', help='r07-cpu-{strong,weak}-{'+','.join(ARMS)+'}-w{1,2,4}')
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--archive-cores', action='store_true',
                        help='Generate the separate four-vCPU two-worker Kata QEMU input')
    args = parser.parse_args()
    try:
        print(generate(args.case_id, args.output_dir, archive_cores=args.archive_cores))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
