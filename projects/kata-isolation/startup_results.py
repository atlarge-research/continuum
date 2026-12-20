"""Reproduce the observed R07 startup figures from 17 moved result directories."""

import importlib.util
from pathlib import Path
import re

from input.configuration.runtime_receipt import decode_json
from input.configuration.yaml_io import load_yaml_source
from modules.benchmarks.analysis import require, sha
from modules.benchmarks.kube_startup.replay import verified_inputs
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r07_results', PROJECT/'results.py')
results = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(results)
startup = results.project_module('startup')
WORKERS = (1, 2, 4)
ARMS = {'runc': 'runc', 'kata-qemu-overlayfs': 'kata_qemu_overlayfs',
        'kata-fc-devmapper': 'kata_fc'}
CONTROLS = [f'r07-start-strong-kata-qemu-devmapper-w{w}' for w in (1, 2)]
_TITLES = {
    '5.1': 'Strong scaling with 100 Pods in total',
    '5.6': 'Weak scaling with 25 Pods per worker',
    '7.1': 'Startup time relative to runc in strong scaling',
}


def read_case(directory, cases):
    """Match the original experiment and the verified Running list to the selected layout."""
    return verified_case(*verified_inputs(directory), cases)


def verified_case(inputs, nodes, report, cases):
    """Reuse the same checked native inputs when reading per-Pod breakdowns."""
    case = inputs.experiment.sources[0].path.stem
    row, document = startup.select(case, cases)
    if document is None:
        document, digest = load_yaml_source(PROJECT/(case+'.yaml'))
    else:
        digest = sha(startup.render(document))
    expected = row['runtime'], row['runtime_filesystem']
    config = results.sleep_settings(inputs, document, digest, expected, 'startup')
    measured = report['measurement']
    workers, pods = len(nodes)-1, len(measured['pods'])
    require(workers == row['workers'] and pods == workers*row['pods_per_worker'],
            'R07 startup population differs')
    protocol = inputs.document('protocol.json')
    return {
        **results.sleep_provenance(inputs, nodes, report, config, 'startup'),
        'workers': workers, 'pods': pods, 'job_uid': measured['job_uid'],
        'observed_ns': measured['observed_ns'], 'poll_width_ns': measured['poll_width_ns'],
        'running_per_poll': [p['running'] for p in measured['polls']],
        'runc_tasks_per_read': (protocol.get('runc_tasks_per_read', 1)
                                if config['runtime'] == 'runc' else None),
    }


def _shared(cases, arm, strong, weak):
    """Check both archive pins and the entire effective input except the benchmark ID."""
    inputs = []
    for case in (strong, weak):
        row, document = startup.select(case, cases)
        archive = row['archived_configuration']
        path = (f"configuration/experiment_kata/1_startup_performance/{row['scale']}_scalability/"
                f"node_4_{ARMS[arm]}.cfg")
        require(archive['path'] == path and re.fullmatch('[0-9a-f]{64}', archive['sha256'])
                and re.fullmatch('[0-9a-f]{40}', archive['blob']), 'Invalid R07 startup archive')
        require(document['benchmark']['id'] == case, 'R07 four-worker label differs')
        document['benchmark']['id'] = strong
        inputs.append((archive['sha256'], archive['blob'], startup.render(document)))
    require(inputs[0] == inputs[1], 'R07 four-worker inputs differ')


def _labels(catalog):
    """Use only the three published arms for the scaling and derived figures."""
    figures = {}
    for scale, name in (('strong', 'figure_5_1'), ('weak', 'figure_5_6')):
        labels = [f'r07-start-{scale}-{arm}-w{w}' for arm in ARMS for w in WORKERS]
        require(catalog['outputs'][name] == labels, f'R07 {name} case list differs')
        figures[name] = labels
    require(catalog['outputs']['figure_7_1'] == figures['figure_5_1'],
            'R07 startup reference differs')
    pairs = [[f'r07-start-{scale}-{arm}-w4' for scale in ('strong', 'weak')] for arm in ARMS]
    candidates = [pair for pair in catalog['historical_equivalence_candidates']
                  if any(label.startswith('r07-start-') for label in pair)]
    require(candidates == pairs, 'R07 startup equivalence candidates differ')
    for arm, pair in zip(ARMS, pairs, strict=True):
        _shared(catalog['cases'], arm, *pair)
    return figures, pairs


def analyze(directories):
    """Keep both QEMU/devmapper controls separate from the published scaling series."""
    paths = tuple(directories)
    require(len(paths) == 17, 'Expected 17 R07 startup results')
    source = (PROJECT/'cases.json').read_bytes()
    catalog = decode_json(source)
    figures, pairs = _labels(catalog)
    expected = {name for labels in figures.values() for name in labels} | set(CONTROLS)
    rows = [read_case(path, catalog['cases']) for path in paths]
    results.match_guests(rows, 'startup')
    runs, by_label = results.match_labels(rows, pairs, expected, 'startup')
    outputs = {key: [{'case': case, 'run_id': by_label[case]['run_id']} for case in labels]
               for key, labels in figures.items()}
    outputs['figure_7_1'] = [
        results.comparison(by_label, f'r07-start-strong-{arm}-w{w}',
                           f'r07-start-strong-runc-w{w}', w)
        for w in WORKERS for arm in ARMS if arm != 'runc']
    return {
        'scope': 'Submission through first full Running observation on the owner clock',
        'figure_7_1_calculation': '100 * strong Kata ns / strong runc ns at equal worker counts',
        'catalog_sha256': sha(source), 'scientific_qualified': False,
        'physical_placement_verified': False, 'teardown_independently_verified': False,
        'runs': runs, 'figures': outputs,
        'qemu_devmapper_controls': {case: by_label[case]['run_id'] for case in CONTROLS},
    }


def render(directories, output_dir):
    """Produce all three PDFs and their exact source data together."""
    paths = tuple(map(Path, directories))
    target = kube_results.output_directory(paths, output_dir)
    results.write_figures(
        target, analyze(paths), _TITLES,
        duration_label='Time to first full Running observation (s)',
        interval_note='Lines start at the last incomplete poll or at submission '
                      'if the first poll was complete.',
        ratio_note='Same worker count and 100 Pods in total. The dashed line marks runc at 100%.',
        caveat='CPU modes, images and warmup durations differ. Kata adds tracing. '
               'Timings include polling costs.')


if __name__ == '__main__':
    kube_results.run_cli(__doc__, 17, render)
