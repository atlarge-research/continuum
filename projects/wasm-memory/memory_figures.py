"""Plot R12 development memory Figures 3–7 and 10 from one stock cohort."""

import importlib.util
from io import BytesIO
from pathlib import Path

from input.configuration.runtime_receipt import canonical_json
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r12_memory', PROJECT/'memory_results.py')
memory = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(memory)
results = memory.results

_EMBEDDED = ('crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge')
_SHIMS = ('crun-wamr', 'shim-wasmtime', 'shim-wasmer', 'shim-wasmedge')
_PYTHON = ('crun-wamr', 'crun-python', 'runc-python')
_PANELS = {
    '3': ('Embedded Wasm engines', _EMBEDDED, 'kubernetes'),
    '4': ('Embedded Wasm engines', _EMBEDDED, 'linux'),
    '5': ('Wasm shims and embedded WAMR', _SHIMS, 'linux'),
    '6': ('Python containers and embedded WAMR', _PYTHON, 'kubernetes'),
    '7': ('Python containers and embedded WAMR', _PYTHON, 'linux'),
    '10': ('Mean memory across Pod counts', results.analysis.ARMS, None),
}
_DENSITIES = (10, 100, 400)
_MARKS = (('#324967', 'o', '●'), ('#007661', 's', '■'), ('#a55a12', '^', '▲'))


def series(report, number):
    """Keep the original arm order and reveal missing inputs independently of scale."""
    _, arms, source = _PANELS[number]
    if source is None:
        return {key.title(): [(report['density_means'][arm] or {}).get(key) for arm in arms]
                for key in ('kubernetes', 'linux')}
    cells = {(r['arm'], r['pods']): r['measurements'][source] for r in report['runs'].values()}
    return {f'{n} Pods': [cells.get((arm, n)) for arm in arms] for n in _DENSITIES}


def _draw(axis, columns, arms):
    # pylint: disable=import-outside-toplevel
    from matplotlib.ticker import MaxNLocator

    axis.set_yticks(range(len(arms)), [results.label(arm) for arm in arms], size=9)
    axis.tick_params(axis='both', length=0, pad=6, colors='#33455b')
    axis.tick_params(axis='x', labelsize=9)
    axis.xaxis.set_major_locator(MaxNLocator(5))
    axis.spines[:].set_visible(False)
    axis.set_ylim(len(arms)-0.5, -0.5)
    for i in range(0, len(arms), 2):
        axis.axhspan(i-0.5, i+0.5, color='#f3f6f9', zorder=0)
    axis.grid(axis='x', color='#dbe4ec', linewidth=0.7)
    axis.axvline(0, color='#99aabb', linewidth=1)
    axis.set_xlabel('MiB per container', size=9, color='#33455b', labelpad=5)
    for j, (name, values) in enumerate(columns.items()):
        color, marker, symbol = _MARKS[j]
        x = 1.04+(j+0.5)*0.82/len(columns)
        axis.text(x, 1.06, f'{symbol}  {name}', va='center', ha='center',
                  transform=axis.transAxes, color=color, size=9, weight='bold')
        for i, value in enumerate(values):
            if value is not None:
                offset = 0.21*(j-(len(columns)-1)/2)
                axis.plot(value, i+offset, marker, color=color, markersize=5)
            axis.text(x, i, 'Missing' if value is None else f'{value:.3g}',
                      color=color if value is not None else '#994622', size=9,
                      va='center', ha='center', transform=axis.get_yaxis_transform())


def _figure(report, number):
    # pylint: disable=import-outside-toplevel
    from matplotlib.figure import Figure

    title, arms, source = _PANELS[number]
    height = 3.1+0.48*len(arms)
    fig = Figure(figsize=(8.9, height))
    header = f'R12    /    FIGURE {number}       •       DEVELOPMENT'
    if source:
        header += '       /       '+('KUBERNETES' if source == 'kubernetes' else 'LINUX FREE')
    fig.text(0.048, 1-0.35/height, header, color='#4c6176', size=9, weight='bold')
    fig.text(0.048, 1-0.73/height, title, size=16, weight='bold', color='#203247')
    axis = fig.add_axes([0.22, 1.26/height, 0.4, 1-2.52/height])
    _draw(axis, series(report, number), arms)
    note = {
        'kubernetes': 'Kubernetes measures the increase in worker memory usage from idle to load.',
        'linux': 'Linux measures the decrease in free memory on the worker from idle to load.',
        None: 'The mean gives equal weight to 10, 100 and 400 Pods. All three are required.',
    }
    fig.text(0.048, 0.45/height, note[source], size=9, color='#33455b')
    fig.text(0.048, 0.21/height, 'Each result includes background activity from one run per case.',
             size=9, color='#33455b')
    return fig


def render(directories, output_dir):
    """Write all six panels and their exact source data together."""
    paths = [Path(path) for path in directories]
    target = kube_results.output_directory(paths, output_dir)
    report = memory.analyze(paths)
    files = {'analysis.json': canonical_json(report)+b'\n'}
    for number in _PANELS:
        stream = BytesIO()
        _figure(report, number).savefig(stream, format='pdf', metadata={'CreationDate': None})
        files[f'figure-{number}.pdf'] = stream.getvalue()
    kube_results.write_files(target, files)


if __name__ == '__main__':
    kube_results.run_cli(__doc__, 26, render)
