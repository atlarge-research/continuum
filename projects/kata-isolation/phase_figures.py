"""Render the R07 per-Pod breakdowns from the four moved strong two-worker results."""

import importlib.util
from io import BytesIO
from pathlib import Path

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import require, sha
from modules.benchmarks.kube_startup.replay import verified_inputs
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r07_startup_results', PROJECT/'startup_results.py')
startup = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(startup)
results = startup.results
phases = results.project_module('startup_phases')
_FIGURES = {
    '5.2': ('kata-qemu-overlayfs', 'Kata QEMU / overlayfs'),
    '5.3': ('kata-fc-devmapper', 'Kata Firecracker / devmapper'),
    '5.4': ('runc', 'runc / overlayfs'),
    '5.5': ('kata-qemu-devmapper', 'Kata QEMU / devmapper'),
}


def read_case(directory, cases):
    """Use one replay for the provenance, the active identities and the timing inputs."""
    inputs, nodes, report = verified_inputs(directory)
    row = startup.verified_case(inputs, nodes, report, cases)
    require(row['workers'] == 2 and row['pods'] == 100, 'Expected 50 Pods on each worker')
    row['breakdown'] = phases.breakdown(inputs, report['measurement'], row['runtime'])
    return row


def analyze(directories):
    """Require the original four labels, including the two-worker storage control."""
    paths = tuple(directories)
    require(len(paths) == 4, 'Expected four R07 breakdown results')
    source = (PROJECT/'cases.json').read_bytes()
    catalog = decode_json(source)
    labels = {}
    for number, (arm, _) in _FIGURES.items():
        key = 'figure_'+number.replace('.', '_')
        case = f'r07-start-strong-{arm}-w2'
        require(catalog['outputs'][key] == [case], 'R07 breakdown labels differ')
        labels[key] = case
    rows = [read_case(p, catalog['cases']) for p in paths]
    results.match_guests(rows, 'startup')
    runs, by_label = results.match_labels(rows, [], set(labels.values()), 'breakdown')
    figures = {key: {'case': case, 'run_id': by_label[case]['run_id']}
               for key, case in labels.items()}
    return {
        'scope': 'Observed worker events and separate raw trace deltas per original Pod',
        'catalog_sha256': sha(source), 'scientific_qualified': False,
        'physical_placement_verified': False, 'teardown_independently_verified': False,
        'trace_clock_qualified': False, 'runs': runs, 'figures': figures,
    }


_DEPLOYMENT = ('0500', '0504', '0505', '0514', '0517', 'application')
_COLORS = ('#217668', '#cb7715', '#61588f', '#4285ae', '#9d4051')


def _axis(fig, left, width, title):
    axis = fig.add_axes([left, .223, width, .59])
    axis.set_title(title, loc='left', fontsize=11, weight='bold', color='#203247', pad=12)
    axis.set_ylim(0, 105)
    axis.axhline(52.5, color='#7d8b99', lw=.7)
    axis.set_yticks([])
    axis.set_axisbelow(True)
    axis.grid(axis='x', color='#e0e6ea', linewidth=.6)
    axis.spines[['left', 'top', 'right']].set_visible(False)
    axis.spines['bottom'].set_color('#98a7af')
    axis.tick_params(labelsize=8, length=3, colors='#33455b')
    axis.set_xlabel('Seconds', fontsize=9, color='#33455b')
    return axis


def _stack(axis, y, durations, labels, units):
    left = [0.0]*len(y)
    for i, label in enumerate(labels):
        values = [row[i]/units for row in durations]
        axis.barh(y, values, height=.77, left=left, color=_COLORS[i], label=label)
        left = [a+b for a, b in zip(left, values)]
    axis.set_xlim(left=0)


def _caption(pods):
    earlier = sum(bool(p['deployment']['earlier_sync_lines']) for p in pods)
    return ('Rows follow the successful sync start on each worker. '
            f'Earlier syncs were logged for {earlier} of {len(pods)} Pods.')


def _pdf(run, number, title):
    # pylint: disable=import-outside-toplevel
    from matplotlib.figure import Figure

    rows = [(p['worker_rank']+54*worker, p)
            for worker, data in enumerate(run['breakdown']['workers'])
            for p in data['pods'].values()]
    y, pods = zip(*sorted(rows))
    separate = run['runtime'] != 'runc'
    fig = Figure(figsize=(11.6 if separate else 8.6, 8.7))
    ink = '#33455b'
    fig.text(.073, .945, f'R07    /    FIGURE {number}       •       DEVELOPMENT     /     ONE RUN',
             fontsize=9, color=ink, weight='bold')
    fig.text(.073, .899, title+'    ·    100 Pods on two workers', size=16, weight='bold',
             color='#203247')
    fig.text(.073, .866, _caption(pods), fontsize=9, color=ink)
    owner = _axis(fig, .073, .283 if separate else .39, 'Owner  /  since submission')
    owner.set_yticks([1, 25, 50, 55, 79, 104], ['1', '25', '50']*2)
    owner.set_ylabel('Pod rank     ·     worker 1 below, worker 2 above', color=ink, fontsize=9)
    for key, name, color in [('0500', 'Successful sync start', '#22688a'),
                             ('application', 'Application log', '#ad4d25')]:
        bounds = [p['deployment']['elapsed'][key] for p in pods]
        owner.hlines(y, [b['lower_ns']/1e9 for b in bounds], [b['upper_ns']/1e9 for b in bounds],
                     label=name, color=color, lw=2.1, capstyle='round')
    owner.axvline(0, lw=.7, color='#81909e')
    deployment = _axis(fig, .388 if separate else .52, .28 if separate else .44,
                       'Worker  /  since sync start')
    intervals = []
    for pod in pods:
        values = [pod['deployment']['wall_ns'][key] for key in _DEPLOYMENT]
        intervals.append([b-a for a, b in zip(values, values[1:])])
    _stack(deployment, y, intervals, ['Pod setup', 'Dirs / volumes', 'Sandbox', 'Container',
                                      'Application log'], 1e9)
    if separate:
        trace = _axis(fig, .702, .269, 'Kata  /  since trace root')
        _stack(trace, y, [p['kata']['deltas_us'] for p in pods],
               ['Runtime', 'VM start', 'Connect', 'Container launch'], 1e6)
    for axis in fig.get_axes():
        axis.legend(frameon=False, loc='upper left', bbox_to_anchor=(0, -.087),
                    ncol=2 if axis is not owner else 1, fontsize=8, borderaxespad=0,
                    handlelength=1.3, columnspacing=.9)
    fig.text(.073, .052, 'Owner marks show elapsed bounds. Worker bars use local wall time.',
             fontsize=9, color=ink)
    note = ('Kata spans use a separate clock. Their alignment with worker events is unverified.'
            if separate else 'The last marker records CRI log time for the initial container.')
    fig.text(.073, .029, note, fontsize=9, color=ink)
    out = BytesIO()
    fig.savefig(out, format='pdf', metadata={'CreationDate': None})
    return out.getvalue()


def render(directories, output_dir):
    """Keep the original UID mapping, exact operands and all plots together."""
    paths = tuple(map(Path, directories))
    target = kube_results.output_directory(paths, output_dir)
    data = analyze(paths)
    files = {'analysis.json': canonical_json(data)+b'\n'}
    for number, (_, title) in _FIGURES.items():
        entry = data['figures']['figure_'+number.replace('.', '_')]
        files[f'figure-{number}.pdf'] = _pdf(data['runs'][entry['run_id']], number, title)
    kube_results.write_files(target, files)


if __name__ == '__main__':
    kube_results.run_cli(__doc__, 4, render)
