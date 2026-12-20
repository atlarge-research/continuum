"""Common inputs, cohort checks and private output handling for the R07 analyses."""

import argparse
from copy import deepcopy
import importlib.util
from io import BytesIO
from pathlib import Path
import re

from input.configuration.image_requirements import local_oci_archive_path
from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import require, sha


def project_module(name):
    """Load a sibling by filename, including when a reader was imported by path."""
    path = Path(__file__).resolve().with_name(name+'.py')
    spec = importlib.util.spec_from_file_location('r07_'+name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_settings(inputs, document, study):
    """Rebuild the exact saved lock from a trusted experiment and the recorded settings."""
    settings = inputs.document('experiment.lock')['payload']['settings']
    module, = settings['software']['modules']
    profile = {k: module[k] for k in ('id', 'type', 'assign_to', 'config')}
    resolved = resolve_documents(document, {'provider': settings['provider']},
                                 {'software': {'modules': [profile]}}, inputs.experiment.sources)
    require(prepare_lock(resolved).serialized == inputs.read('experiment.lock'),
            f'R07 {study} experiment and resolved settings differ')
    return profile['config']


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


def provenance(inputs, report, config, builds):
    """Keep the original result, effective software and observed guest versions comparable."""
    shared, kata = _software(config)
    versions = builds[0]
    require(all(v == versions for v in builds)
            and all(isinstance(v, str) and v and v == v.strip() and v.isprintable()
                    for v in versions.values()), 'R07 guest versions differ')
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
    return {
        'run_id': report['run_id'], 'lock_sha256': report['lock_sha256'],
        'canonical_result_sha256': sha(canonical_json(inputs.result)+b'\n'),
        'experiment_sha256': inputs.experiment.sources[0].sha256,
        'common_software_sha256': shared, 'kata_inputs_sha256': kata,
        'guest_versions': versions,
        'native_commands': report['native_commands'],
    }


def match_software(rows):
    """Compare common settings across all runs and Kata-only pins across both hypervisors."""
    require(len({canonical_json(r['guest_versions']) for r in rows}) == 1,
            'R07 guest versions differ across runs')
    require(len({r['common_software_sha256'] for r in rows}) == 1
            and len({r['kata_inputs_sha256'] for r in rows
                     if r['runtime'] != 'runc'}) == 1, 'R07 software inputs differ')


def sleep_settings(inputs, document, digest, expected, study):
    """Match the experiment and both profile selections without opening recorded paths."""
    experiment, environment, software = inputs.experiment.sources
    case = experiment.path.stem
    runtime, storage = expected
    profile = 'kata-qemu-devmapper' if expected == ('kata-qemu', 'devmapper') else runtime
    use = {'environment': 'kata-study-local', 'software': f'kata-study-{profile}-local'}
    require(experiment.path.name == case+'.yaml' and experiment.sha256 == digest
            and document['use'] == use and document['benchmark']['id'] == case,
            f'R07 {study} experiment differs')
    root = environment.path.parent.parent
    env, sw = use['environment']+'.yaml', use['software']+'.yaml'
    paths = environment.path, software.path
    require(paths == (experiment.path.with_name(env), experiment.path.with_name(sw))
            or (root.parts[-3:] == ('.continuum', 'configs', 'profiles')
                and paths == (root/'environment'/env, root/'software'/sw)),
            f'R07 {study} profile paths differ')
    config = resolve_settings(inputs, document, study)
    require(config['runtime'] == runtime and config['runtime_filesystem'] == storage,
            f'R07 {study} runtime or storage differs')
    return config


def sleep_provenance(inputs, nodes, report, config, study):
    """Keep the original host and fresh guest identities for the two sleep studies."""
    invocation = inputs.document('infrastructure.invocation')
    machine = invocation['owners'][0].get('machine_id')
    require(isinstance(machine, str) and re.fullmatch('[0-9a-f]{32}', machine)
            and machine != '0'*32, f'R07 {study} host identity missing or invalid')
    info = [n['info'] for n in nodes.values()]
    builds = [{k: node.get(k) for k in (
        'architecture', 'operatingSystem', 'osImage', 'kernelVersion',
        'containerRuntimeVersion', 'kubeletVersion', 'kubeProxyVersion')} for node in info]
    return {
        'case': inputs.experiment.sources[0].path.stem,
        **provenance(inputs, report, config, builds),
        'runtime': config['runtime'], 'runtime_filesystem': config['runtime_filesystem'],
        'host_sha256': sha(machine.encode()),
        'workspace_sha256': sha(invocation['workspace'].encode()),
        'node_uids': [n['uid'] for n in nodes.values()],
        'guest_uuids': [n['systemUUID'] for n in info], 'boot_ids': [n['bootID'] for n in info],
    }


def match_guests(rows, study):
    """Check all independent runs before any equivalent labels share observations."""
    require(len({row['host_sha256'] for row in rows}) == 1, f'R07 {study} hosts differ')
    require(len({r['workspace_sha256'] for r in rows}) == len(rows), 'Reused R07 workspace')
    guests = sum(1+row.get('workers', 1) for row in rows)
    for field in ('node_uids', 'guest_uuids', 'boot_ids'):
        require(len({v for row in rows for v in row[field]}) == guests, f'Reused R07 {field}')
    match_software(rows)


def comparison(by_label, label, reference, workers):
    """Keep exact durations and both source labels alongside the percentage."""
    measured, baseline = by_label[label], by_label[reference]
    numerator, denominator = measured['observed_ns'], baseline['observed_ns']
    return {
        'workers': workers, 'case': label, 'baseline_case': reference,
        'run_id': measured['run_id'], 'baseline_run_id': baseline['run_id'],
        'numerator_ns': numerator, 'denominator_ns': denominator,
        'percent_of_baseline': 100*numerator/denominator,
    }


def match_labels(rows, pairs, expected, study):
    """Expand only explicitly paired cases and reject an extra run for either alias."""
    aliases = {source: other for a, b in pairs for source, other in ((a, b), (b, a))}
    by_label = {}
    runs = {}
    for row in rows:
        case, run_id = row['case'], row['run_id']
        require(run_id not in runs and case not in by_label, f'reused R07 {study} run or case')
        runs[run_id] = row
        by_label[case] = row
        if case in aliases:
            by_label[aliases[case]] = row

    require(by_label.keys() == expected, f'expected all R07 {study} cases')
    return runs, by_label


def output_directory(paths, output_dir):
    """Keep the new output directory outside every input, including through symlinks."""
    output = Path(output_dir)
    target = output.parent.resolve(strict=True)/output.name
    require(all(not target.is_relative_to(path.resolve(strict=True)) for path in paths),
            'Choose an output directory outside every result')
    return target


def write_files(target, files):
    """Create the entire set in a new private directory or remove partial output on error."""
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


# Markers distinguish runtimes in monochrome as well as in colour.
_SERIES = {
    'runc': ('runc / overlayfs', '#324967', 's'),
    'kata-qemu': ('Kata QEMU / overlayfs', '#007661', 'o'),
    'kata-fc': ('Kata Firecracker / devmapper', '#ae481b', '^'),
}


def points(data, number):
    """Join through run IDs so shared observations retain the original experiment label."""
    rows = data['figures']['figure_'+number.replace('.', '_')]
    for point in rows:
        run = data['runs'][point['run_id']]
        if 'percent_of_baseline' in point:
            yield run, point['percent_of_baseline'], None
        else:
            yield run, run['observed_ns']/1e9, (run['observed_ns']-run['poll_width_ns'])/1e9


def _draw(axis, data, number, duration_label):
    ratio = number in ('7.1', '7.2')
    series = ['kata-qemu', 'kata-fc'] if ratio else list(_SERIES)
    offsets = (0.14, -0.14) if ratio else (0.24, 0, -0.24)
    seen = set()
    for run, value, start in points(data, number):
        key = run['runtime']
        label, colour, marker = _SERIES[key]
        y = 2-(1, 2, 4).index(run['workers'])+offsets[series.index(key)]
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
    axis.set_xlabel('Observed duration (% of runc)' if ratio else duration_label)
    axis.spines[:].set_visible(False)
    axis.tick_params(length=0, pad=7, colors='#344358', labelsize=10)
    axis.set_axisbelow(True)
    axis.grid(axis='x', color='#d7dee6', linewidth=0.6)
    for y in (0.5, 1.5):
        axis.axhline(y, color='#d7dee6', linewidth=0.6)
    axis.legend(loc='lower center', bbox_to_anchor=(0.45, 1), frameon=False,
                fontsize=9, ncols=len(series), handletextpad=0.3)


def _pdf(data, number, title, *, duration_label, note, caveat):
    # pylint: disable=import-outside-toplevel
    from matplotlib.figure import Figure

    fig = Figure(figsize=(8, 5.3))
    header = f'R07    /    FIGURE {number}       •       DEVELOPMENT     /     ONE RUN PER SETTING'
    fig.text(0.06, 0.928, header, color='#4c6176', size=9, weight='bold')
    fig.text(0.06, 0.85, title, size=16, weight='bold', color='#203247')
    _draw(fig.add_axes([0.17, 0.255, 0.77, 0.49]), data, number, duration_label)
    fig.text(0.06, 0.10, note, color='#33455b', size=9)
    fig.text(0.06, 0.055, caveat, color='#33455b', size=9)
    buf = BytesIO()
    fig.savefig(buf, format='pdf', metadata={'CreationDate': None})
    return buf.getvalue()


def write_figures(target, data, titles, *, duration_label, interval_note, ratio_note, caveat):
    """Keep the plots with their exact input data."""
    files = {'analysis.json': canonical_json(data)+b'\n'}
    for number, title in titles.items():
        note = ratio_note if number in ('7.1', '7.2') else interval_note
        files[f'figure-{number}.pdf'] = _pdf(data, number, title, duration_label=duration_label,
                                            note=note, caveat=caveat)
    write_files(target, files)


def run_cli(description, count, render):
    """Accept the exact number of moved result directories for this study."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('directories', nargs=count, type=Path, metavar='RESULT')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        render(args.directories, args.output_dir)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            ArithmeticError) as error:
        parser.error(str(error))
