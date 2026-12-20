"""Reproduce the observed R07 CPU figure data from moved stress bundles."""

import importlib.util
from pathlib import Path

from input.configuration.runtime_receipt import decode_json
from modules.benchmarks.analysis import require, sha
from modules.benchmarks.stress.replay import verified_inputs
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r07_results', PROJECT/'results.py')
results = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(results)
cpu = results.project_module('cpu')
WORKERS = (1, 2, 4)
SCALES = {'strong': 'figure_5_8', 'weak': 'figure_5_9'}
_TITLES = {
    '5.8': 'Strong scaling with eight Pods in total',
    '5.9': 'Weak scaling with eight Pods per worker',
    '7.2': 'Job duration relative to runc in weak scaling',
}


def _inputs(inputs, cases):
    """Match the original experiment and settings without reopening source paths."""
    experiment, environment, software = inputs.experiment.sources
    case = experiment.path.stem
    document = cpu.experiment(case, cases)
    use = document['use']
    require(experiment.path.name == case+'.yaml'
            and environment.path == experiment.path.with_name(use['environment']+'.yaml')
            and software.path == experiment.path.with_name(use['software']+'.yaml')
            and experiment.sha256 == sha(cpu.render(document)), 'R07 CPU source differs')
    return case, results.resolve_settings(inputs, document, 'CPU')


def _span(reading):
    return reading['owner_after_ns']-reading['owner_before_ns']


def read_case(directory, cases):
    """Read one complete native result. Retain only the summary once verified."""
    return verified_case(*verified_inputs(directory), cases)


def verified_case(inputs, report, cases):
    """Match an already replayed run to the generated CPU experiment."""
    case, config = _inputs(inputs, cases)
    builds = [g.versions for g in (inputs.controller, *inputs.workers)]
    running = inputs.samples[1:-1]
    timing = report['timing']
    counter_reads = (c for s in running for c in s['worker_cpu'].values())
    return {
        'case': case, **results.provenance(inputs, report, config, builds),
        'runtime': report['runtime'], 'workers': report['workers'], 'pods': report['pods'],
        'observed_ns': timing['observed_elapsed_ns'], 'poll_width_ns': report['poll_width_ns'],
        'terminal_poll_ns': timing['terminal_after_ns']-timing['terminal_before_ns'],
        'worker_bounds': timing['worker_bounds'], 'samples': report['cpu_samples'],
        'running_api_validation_ns': sum(map(_span, running)),
        'running_counter_reads_ns': sum(map(_span, counter_reads)),
        'missing_pod_entries': report['missing_pod_entries'],
        'terminal_missing_pods': len(inputs.samples[-1]['missing_pods']),
        'pod_scrapes': report['pod_scrapes'], 'worker_scrapes': report['worker_scrapes'],
    }


def _labels(catalog):
    """Match both figure lists and prove the three shared one-worker inputs."""
    figures = {}
    for scale, name in SCALES.items():
        labels = [f'r07-cpu-{scale}-{arm}-w{w}' for arm in cpu.ARMS for w in WORKERS]
        require(catalog['outputs'][name] == labels, f'R07 {name} case list differs')
        figures[name] = labels

    pairs = [[f'r07-cpu-{scale}-{arm}-w1' for scale in SCALES] for arm in cpu.ARMS]
    candidates = [pair for pair in catalog['historical_equivalence_candidates']
                  if any(label.startswith('r07-cpu-') for label in pair)]
    require(candidates == pairs, 'R07 CPU equivalence candidates differ')
    for strong, weak in pairs:
        left, right = (cpu.experiment(label, catalog['cases']) for label in (strong, weak))
        require(cpu.render(left) == cpu.render(right), 'R07 one-worker inputs differ')
    return figures, pairs


def _ratios(catalog, by_label):
    """Use weak scaling for both operands and preserve the original nanoseconds."""
    derived = catalog['derived_cpu_overhead']
    require(derived['figure'] == '7.2' and derived['source_figure'] == '5.9'
            and derived['baseline'] == 'runc', 'R07 CPU reference differs')
    arms = [arm for arm in cpu.ARMS if arm != 'runc']
    values = []
    for workers, pair in zip(WORKERS, derived['pairs'], strict=True):
        baseline = f'r07-cpu-weak-runc-w{workers}'
        require(type(pair['workers']) is type(workers) and pair['workers'] == workers
                and pair['baseline_case'] == baseline, 'R07 CPU denominator differs')
        for arm, comparison in zip(arms, pair['comparisons'], strict=True):
            label = f'r07-cpu-weak-{arm}-w{workers}'
            require(comparison['case'] == label, 'R07 CPU comparison differs')
            values.append(results.comparison(by_label, label, baseline, workers))
    return values


def _match(rows, catalog):
    """Allow one native run to populate both one-worker labels for its runtime only."""
    figures, pairs = _labels(catalog)
    expected = {name for labels in figures.values() for name in labels}
    runs, by_label = results.match_labels(rows, pairs, expected, 'CPU')
    results.match_software(runs.values())
    outputs = {name: [{'case': case, 'run_id': by_label[case]['run_id']} for case in labels]
               for name, labels in figures.items()}
    outputs['figure_7_2'] = _ratios(catalog, by_label)
    return {
        'scope': 'Submission through observed Job and Pod completion on the owner clock',
        'figure_7_2_calculation': '100 * weak Kata ns / weak runc ns at equal worker counts',
        'continuous_coverage': False, 'scientific_qualified': False,
        'physical_placement_verified': False, 'teardown_independently_verified': False,
        'runs': runs, 'figures': outputs,
    }


def analyze(directories):
    """Verify all 15 result directories before returning any R07 figure data."""
    paths = tuple(directories)
    require(len(paths) == 15, 'expected 15 R07 CPU results')
    source = (PROJECT/'cases.json').read_bytes()
    catalog = decode_json(source)
    report = _match((read_case(path, catalog['cases']) for path in paths), catalog)
    return dict(report, catalog_sha256=sha(source))


def render(directories, output_dir):
    """Render only complete native sets and keep the plots with their exact input data."""
    paths = tuple(map(Path, directories))
    target = kube_results.output_directory(paths, output_dir)
    results.write_figures(
        target, analyze(paths), _TITLES,
        duration_label='Time to observed completion (s)',
        interval_note='Lines span the last incomplete poll to confirmed completion on the owner '
                      'clock.',
        ratio_note='Same worker count and eight Pods per worker. '
                   'The dashed line marks runc at 100%.',
        caveat='CPU settings differ (runc host-model, Kata host-passthrough). '
               'Kata adds tracing. Sampling costs vary.')


if __name__ == '__main__':
    kube_results.run_cli(__doc__, 15, render)
