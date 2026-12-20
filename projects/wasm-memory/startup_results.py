"""Compare single R12 startup observations at one published density."""

import importlib.util
from io import BytesIO
from pathlib import Path
import re
from uuid import UUID

import yaml

from input.configuration.image_requirements import local_oci_archive_path
from input.configuration.resolved_experiment import SourceIdentity
from input.configuration.runtime_receipt import canonical_json, decode_json
from input.configuration.yaml_io import load_yaml_source
from modules.benchmarks.analysis import require, sha
from modules.benchmarks.wasm_memory import replay
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r12_analysis', PROJECT/'analysis.py')
analysis = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(analysis)
FIGURES = {10: '8', 400: '9'}
LIMITATION = 'r12-shim-wasmer-pods400'


def _local_experiment(document, sources, image):
    """Allow the explicit sibling profiles and the Python controls' pinned OCI locator."""
    original, environment, software = sources
    require(environment.path == original.path.with_name('environment.yaml')
            and software.path == original.path.with_name('software.yaml'),
            'R12 local profile paths differ')
    document['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
    config = document['benchmark']['config']
    worker = config['image_pins']['worker']
    if worker['source_ref'] != image:
        require(config['arm'] in ('crun-python', 'runc-python') and local_oci_archive_path(image)
                and image.partition('@')[2] == worker['source_ref'].partition('@')[2],
                'Unexpected R12 workload image')
        worker['source_ref'] = image
    require(sha(yaml.safe_dump(document, sort_keys=False).encode()) == original.sha256,
            'R12 local experiment bytes differ')


def _settings(inputs, case):
    document, public = load_yaml_source(PROJECT/(case+'.yaml'))
    payload = inputs.document('experiment.lock')['payload']
    sources = tuple(SourceIdentity(Path(s['path']), s['sha256']) for s in payload['sources'])
    require(len({s.path for s in sources}) == 3, 'Reused R12 source path')
    original = sources[0].sha256
    if public == original:
        kube_results.named_profiles(sources, document['use'], 'R12')
    else:
        _local_experiment(document, sources, inputs.result['observed_images'][0]['source_ref'])
    modules = kube_results.verified_modules(inputs, document, sources, 'R12')
    config, = (m['config'] for m in modules if m['type'] == 'kube_kata')
    return public, original, config


def _identities(pair):
    for value in pair:
        require(isinstance(value, str) and str(UUID(value)) == value and UUID(value).int,
                'Invalid R12 guest identity')
    require(pair[0] != pair[1], 'Repeated R12 guest identity')
    return pair


def _guests(inputs, nodes, config):
    """Use the verified final Ready list. Earlier version reports can be incomplete."""
    owner = inputs.document('infrastructure.invocation')
    machine = owner['owners'][0].get('machine_id')
    require(isinstance(machine, str) and re.fullmatch('[a-f0-9]{32}', machine)
            and machine != '0'*32, 'Missing R12 host identity')
    worker = inputs.result['placements'][0]['runtime_node']
    guests = sorted(nodes, key=lambda n: n['metadata']['name'] == worker)
    for node in guests:
        ready = [c['status'] for c in node['status']['conditions'] if c['type'] == 'Ready']
        require(ready == ['True'], 'R12 final Node readiness differs')
    info = [n['status']['nodeInfo'] for n in guests]
    builds = [{key: entry[key] for key in (
        'architecture', 'operatingSystem', 'osImage', 'kernelVersion', 'containerRuntimeVersion',
        'kubeletVersion', 'kubeProxyVersion')} for entry in info]
    versions = kube_results.guest_versions(builds, '22.04', config['kube_version'], 'R12')
    return {
        'guest_versions': versions,
        'host_sha256': sha(machine.encode()),
        'workspace_sha256': sha(owner['workspace'].encode()),
        'guest_uuids': _identities([entry['systemUUID'] for entry in info]),
        'boot_ids': _identities([entry['bootID'] for entry in info]),
        'node_uids': _identities([n['metadata']['uid'] for n in guests]),
    }


def read_case(directory):
    """Bind one interval to the exact experiment, owner and original guests from replay."""
    inputs, nodes, report = replay.startup_inputs(directory)
    if report['holds']:
        raise ValueError(f"R12 startup held. {report['holds'][0]}")
    require(report['status'] == 'startup_verified' and report['startup_interval_ns'] is not None
            and inputs.count in FIGURES, 'Expected a timed 10- or 400-Pod startup')
    arm = report['arm']
    require(arm in analysis.ARMS, 'Unknown R12 arm')
    case = f'r12-{arm}-pods{inputs.count:03d}'
    public, original, config = _settings(inputs, case)
    return {
        'case': case, 'arm': arm, 'pods': inputs.count, 'run_id': report['run_id'],
        'startup_interval_ns': report['startup_interval_ns'],
        'native_commands': report['native_commands'],
        'canonical_result_sha256': sha(canonical_json(inputs.result)+b'\n'),
        'lock_sha256': inputs.result['lock_sha256'],
        'project_experiment_sha256': public, 'experiment_sha256': original,
        'common_software_sha256': sha(canonical_json(kube_results.portable_software(config))),
        **_guests(inputs, nodes, config),
    }


def analyze(directories):
    """Select one run per arm. Only the absent 400-Pod shim/Wasmer cell may stay empty."""
    paths = tuple(directories)
    require(len(paths) in (8, 9), 'Expected one R12 startup cohort')
    raw = (PROJECT/'cases.json').read_bytes()
    catalog = analysis.load_catalog(decode_json(raw))
    rows = [read_case(path) for path in paths]
    count = rows[0]['pods']
    labels = [r['id'] for r in catalog['cases'] if r['pods'] == count]
    by_case = {r['case']: r['run_id'] for r in rows}
    missing = set(labels)-by_case.keys()
    require(len(by_case) == len(rows) and by_case.keys() <= set(labels)
            and missing <= {LIMITATION}, 'Incomplete, mixed or repeated R12 startup cases')
    for key in ('run_id', 'workspace_sha256'):
        require(len({r[key] for r in rows}) == len(rows), f'Reused R12 {key}')
    for key in ('guest_uuids', 'boot_ids', 'node_uids'):
        require(len({v for r in rows for v in r[key]}) == 2*len(rows), f'Reused R12 {key}')
    for key in ('host_sha256', 'common_software_sha256', 'guest_versions'):
        require(all(r[key] == rows[0][key] for r in rows), f'R12 {key} differ')
    return {
        'scope': 'Submission to the last original Hello. One observation per available arm.',
        'scientific_qualified': False, 'continuous_coverage': False,
        'physical_placement_verified': False, 'teardown_independently_verified': False,
        'catalog_sha256': sha(raw), 'figure': FIGURES[count], 'pods': count,
        'cases': [{'case': case, 'run_id': by_case.get(case)} for case in labels],
        'runs': {r['run_id']: r for r in rows},
    }


def _label(arm):
    runtime, engine = arm.split('-')
    name = {'wamr': 'WAMR', 'wasmedge': 'WasmEdge'}.get(engine, engine.capitalize())
    return f'{runtime} / {name}'


def _figure(report):
    """Show the two bounds of each observation without estimating a best time."""
    # pylint: disable=import-outside-toplevel
    from matplotlib.figure import Figure

    fig = Figure(figsize=(8, 5.3))
    header = f"R12    /    FIGURE {report['figure']}       •       DEVELOPMENT"
    fig.text(0.055, 0.928, header, color='#4c6176', size=9, weight='bold')
    title = f"Startup at {report['pods']} Pods"
    fig.text(0.055, 0.85, title, size=17, weight='bold', color='#203247')
    fig.text(0.81, 0.794, 'Bounds (s)', size=9, weight='bold', color='#33455b')
    axis = fig.add_axes([0.245, 0.25, 0.54, 0.53])
    labels = [_label(arm) for arm in analysis.ARMS]
    axis.set_yticks(range(len(labels)), labels, size=9)
    axis.tick_params(axis='both', length=0, pad=6, colors='#33455b')
    axis.tick_params(axis='x', labelsize=9)
    axis.spines[:].set_visible(False)
    axis.grid(axis='x', color='#dbe4ec', linewidth=0.7)
    axis.set_ylim(len(labels)-0.5, -0.5)
    for i, point in enumerate(report['cases']):
        if i % 2 == 0:
            axis.axhspan(i-0.5, i+0.5, color='#f3f6f9', zorder=0)
        label, color = 'Missing', '#994622'
        if point['run_id'] is not None:
            bounds = report['runs'][point['run_id']]['startup_interval_ns']
            lower, upper = bounds['lower_ns'], bounds['upper_ns']
            color = '#007661' if i == 0 else '#324967'
            axis.plot([lower/1e9, upper/1e9], [i, i], marker='|', color=color,
                      linewidth=2.3, markersize=8, markeredgewidth=1.5)
            label = f'{lower//1_000_000/1000:.3f}–{(upper+999_999)//1_000_000/1000:.3f}'
        axis.text(1.045, i, label, transform=axis.get_yaxis_transform(), va='center',
                  color=color, size=9)
    axis.set_xlim(left=0)
    axis.set_xlabel('Job submission to the last original Hello (s)', size=9,
                    color='#33455b', labelpad=6)
    fig.text(0.055, 0.095, 'Each interval bounds one run. Labels round outward to milliseconds.',
             size=9, color='#33455b')
    fig.text(0.055, 0.052, 'Startup timing alone cannot establish simultaneous execution.',
             size=9, color='#33455b')
    return fig


def render(directories, output_dir):
    """Retain the figure and all input identities and exact bounds together."""
    paths = [Path(path) for path in directories]
    target = kube_results.output_directory(paths, output_dir)
    report = analyze(paths)
    stream = BytesIO()
    _figure(report).savefig(stream, format='pdf', metadata={'CreationDate': None})
    kube_results.write_files(target, {
        'analysis.json': canonical_json(report)+b'\n',
        f"figure-{report['figure']}.pdf": stream.getvalue(),
    })


if __name__ == '__main__':
    kube_results.run_cli(__doc__, '+', render)
