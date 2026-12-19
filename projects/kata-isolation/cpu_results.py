"""Reproduce the observed R07 CPU figure data from moved stress bundles."""

import argparse
from copy import deepcopy
import importlib.util
from io import BytesIO
from pathlib import Path
import re

from input.configuration.image_requirements import local_oci_archive_path
from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import require, sha
from modules.benchmarks.stress.replay import verified_inputs


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r07_cpu', PROJECT/'cpu.py')
cpu = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cpu)

WORKERS = (1, 2, 4)
SCALES = {'strong': 'figure_5_8', 'weak': 'figure_5_9'}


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
    settings = inputs.document('experiment.lock')['payload']['settings']
    module, = settings['software']['modules']
    profile = {k: module[k] for k in ('id', 'type', 'assign_to', 'config')}
    resolved = resolve_documents(document, {'provider': settings['provider']},
                                 {'software': {'modules': [profile]}}, inputs.experiment.sources)
    require(prepare_lock(resolved).serialized == inputs.read('experiment.lock'),
            'R07 CPU experiment and resolved settings differ')
    return case, profile['config']


def _software(config):
    """Keep immutable inputs comparable when archive locations move."""
    common = deepcopy(config)
    runtime = common.pop('runtime')
    common.pop('runtime_filesystem')
    node = common['node_artifact']
    del node['archive'], node['manifest']
    kata = common.pop('kata_artifact', None)
    collector = common['image_pins'].pop('jaeger', None)
    for image in common['image_pins'].values():
        ref = image['source_ref']
        if local_oci_archive_path(ref):
            image['source_ref'] = 'oci-archive@'+ref.partition('@')[2]
    if runtime == 'runc':
        require(kata is None and collector is None, 'unexpected runc collector or archive')
        return sha(canonical_json(common)), None
    require(kata and collector, 'missing Kata archive or collector')
    return sha(canonical_json(common)), sha(canonical_json([kata['sha256'], collector]))


def _span(reading):
    return reading['owner_after_ns']-reading['owner_before_ns']


def read_case(directory, cases):
    """Read one complete native result. Retain only the summary once verified."""
    inputs, report = verified_inputs(directory)
    case, config = _inputs(inputs, cases)
    shared, kata = _software(config)
    versions = inputs.controller.versions
    require(all(g.versions == versions for g in inputs.workers), 'R07 guest versions differ')
    release = re.escape(inputs.experiment.provider.config['guest_release'])
    kube = re.escape(config['kube_version'])
    suffix = r'[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*'
    build = rf'{kube}(?:-{suffix})?(?:\+{suffix})?'
    require(versions['architecture'] == 'amd64' and versions['operatingSystem'] == 'linux'
            and re.fullmatch(rf'Ubuntu {release}(?:\.[0-9]+)? LTS', versions['osImage'])
            and versions['containerRuntimeVersion'] == 'containerd://1.7.27'
            and all(re.fullmatch(build, versions[field])
                    for field in ('kubeletVersion', 'kubeProxyVersion')),
            'R07 guest versions conflict with the declared platform')
    running = inputs.samples[1:-1]
    timing = report['timing']
    counter_reads = (c for s in running for c in s['worker_cpu'].values())
    return {
        'case': case, 'run_id': report['run_id'], 'lock_sha256': report['lock_sha256'],
        'canonical_result_sha256': sha(canonical_json(inputs.result)+b'\n'),
        'experiment_sha256': inputs.experiment.sources[0].sha256,
        'common_software_sha256': shared, 'kata_inputs_sha256': kata,
        'guest_versions': versions,
        'runtime': report['runtime'], 'workers': report['workers'], 'pods': report['pods'],
        'observed_ns': timing['observed_elapsed_ns'], 'poll_width_ns': report['poll_width_ns'],
        'terminal_poll_ns': timing['terminal_after_ns']-timing['terminal_before_ns'],
        'worker_bounds': timing['worker_bounds'], 'samples': report['cpu_samples'],
        'native_commands': report['native_commands'],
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
        reference = by_label[baseline]
        for arm, comparison in zip(arms, pair['comparisons'], strict=True):
            label = f'r07-cpu-weak-{arm}-w{workers}'
            require(comparison['case'] == label, 'R07 CPU comparison differs')
            measured = by_label[label]
            numerator, denominator = measured['observed_ns'], reference['observed_ns']
            values.append({
                'workers': workers, 'case': label, 'baseline_case': baseline,
                'run_id': measured['run_id'], 'baseline_run_id': reference['run_id'],
                'numerator_ns': numerator, 'denominator_ns': denominator,
                'percent_of_baseline': 100*numerator/denominator,
            })
    return values


def _match(rows, catalog):
    """Allow one native run to populate both one-worker labels for its runtime only."""
    figures, pairs = _labels(catalog)
    aliases = {source: other for a, b in pairs for source, other in ((a, b), (b, a))}
    by_label = {}
    runs = {}
    for row in rows:
        case, run_id = row['case'], row['run_id']
        require(run_id not in runs and case not in by_label, 'reused R07 CPU run or case')
        runs[run_id] = row
        by_label[case] = row
        if case in aliases:
            by_label[aliases[case]] = row

    expected = {name for labels in figures.values() for name in labels}
    require(by_label.keys() == expected, 'expected all R07 CPU cases')
    require(len({canonical_json(r['guest_versions']) for r in runs.values()}) == 1,
            'R07 guest versions differ across runs')
    require(len({r['common_software_sha256'] for r in runs.values()}) == 1
            and len({r['kata_inputs_sha256'] for r in runs.values()
                     if r['runtime'] != 'runc'}) == 1, 'R07 software inputs differ')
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


# Markers distinguish runtimes in monochrome as well as in colour.
_SERIES = {
    'runc': ('runc / overlayfs', '#324967', 's'),
    'kata-qemu': ('Kata QEMU / overlayfs', '#007661', 'o'),
    'kata-fc': ('Kata Firecracker / devmapper', '#ae481b', '^'),
}
_TITLES = {
    '5.8': 'Strong scaling with eight Pods in total',
    '5.9': 'Weak scaling with eight Pods per worker',
    '7.2': 'Job duration relative to runc in weak scaling',
}


def _points(data, number):
    """Join through run IDs since the one-worker case can carry either scaling label."""
    rows = data['figures']['figure_'+number.replace('.', '_')]
    for point in rows:
        run = data['runs'][point['run_id']]
        if number == '7.2':
            yield run, point['percent_of_baseline'], None
        else:
            yield run, run['observed_ns']/1e9, (run['observed_ns']-run['poll_width_ns'])/1e9


def _draw(axis, data, number):
    ratio = number == '7.2'
    series = ['kata-qemu', 'kata-fc'] if ratio else list(_SERIES)
    offsets = (0.14, -0.14) if ratio else (0.24, 0, -0.24)
    seen = set()
    for run, value, start in _points(data, number):
        key = run['runtime']
        label, colour, marker = _SERIES[key]
        y = 2-WORKERS.index(run['workers'])+offsets[series.index(key)]
        if start is not None:
            axis.plot([start, value], [y, y], color=colour, linewidth=1.5)
            axis.plot(start, y, marker='|', color=colour, markersize=6)
        axis.plot(value, y, marker=marker, markersize=6, color=colour, linestyle='none',
                  label=None if key in seen else label)
        seen.add(key)
        text = f'{value:.1f}%' if ratio else f'{value:.2f}'
        axis.annotate(text, (value, y), (8, 0), textcoords='offset points', color=colour,
                      size=9, va='center')

    if ratio:
        axis.axvline(100, color=_SERIES['runc'][1], linestyle='--', linewidth=1.1)
    axis.set_yticks([2, 1, 0], ['1 worker', '2 workers', '4 workers'])
    axis.set_ylim(-0.45, 2.45)
    axis.margins(x=0.15)
    axis.set_xlabel('Observed duration (% of runc)' if ratio else 'Time to observed completion (s)')
    axis.spines[:].set_visible(False)
    axis.tick_params(length=0, pad=7, colors='#344358', labelsize=10)
    axis.set_axisbelow(True)
    axis.grid(axis='x', color='#d7dee6', linewidth=0.6)
    for y in (0.5, 1.5):
        axis.axhline(y, color='#d7dee6', linewidth=0.6)
    axis.legend(loc='lower center', bbox_to_anchor=(0.45, 1), frameon=False,
                fontsize=9, ncols=len(series), handletextpad=0.3)


def _pdf(data, number):
    # pylint: disable=import-outside-toplevel
    from matplotlib.figure import Figure

    fig = Figure(figsize=(8, 5.3))
    header = f'R07    /    FIGURE {number}       •       DEVELOPMENT     /     ONE RUN PER SETTING'
    fig.text(0.06, 0.928, header, color='#4c6176', size=9, weight='bold')
    fig.text(0.06, 0.85, _TITLES[number], size=16, weight='bold', color='#203247')
    _draw(fig.add_axes([0.17, 0.255, 0.77, 0.49]), data, number)
    if number == '7.2':
        note = 'Same worker count and eight Pods per worker. The dashed line marks runc at 100%.'
    else:
        note = 'Lines span the last incomplete poll to confirmed completion on the owner clock.'
    fig.text(0.06, 0.10, note, color='#33455b', size=9)
    fig.text(0.06, 0.055, 'CPU settings differ (runc host-model, Kata host-passthrough). '
             'Kata adds tracing. Sampling costs vary.', color='#33455b', size=9)
    buf = BytesIO()
    fig.savefig(buf, format='pdf', metadata={'CreationDate': None})
    return buf.getvalue()


def render(directories, output_dir):
    """Render only complete native sets and keep the plots with their exact input data."""
    paths = tuple(map(Path, directories))
    output = Path(output_dir)
    target = output.parent.resolve(strict=True)/output.name
    require(all(not target.is_relative_to(path.resolve(strict=True)) for path in paths),
            'Choose an output directory outside every result')
    data = analyze(paths)
    files = {'analysis.json': canonical_json(data)+b'\n'}
    for number in _TITLES:
        files[f'figure-{number}.pdf'] = _pdf(data, number)
    target.mkdir(mode=0o700)
    created = []
    try:
        for name, raw in files.items():
            path = target/name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(raw)
    except OSError:
        for path in created:
            path.unlink()
        target.rmdir()
        raise


def main():
    """Rebuild Figures 5.8, 5.9 and 7.2 in a new private directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', nargs=15, type=Path, metavar='RESULT')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        render(args.directories, args.output_dir)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            OverflowError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
