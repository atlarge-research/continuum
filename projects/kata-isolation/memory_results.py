"""Reproduce the observed R07 memory tables from three moved result directories."""

import csv
import importlib.util
from io import StringIO
from pathlib import Path

from input.configuration.runtime_receipt import canonical_json, decode_json
from input.configuration.yaml_io import load_yaml_source
from modules.benchmarks.analysis import require, sha
from modules.benchmarks.mem_usage.replay import verified_inputs
from projects import kube_results


PROJECT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location('r07_results', PROJECT/'results.py')
results = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(results)

CASES = {
    'r07-mem-runc-w1-p100': ('runc', 'overlayfs'),
    'r07-mem-kata-qemu-overlayfs-w1-p100': ('kata-qemu', 'overlayfs'),
    'r07-mem-kata-fc-devmapper-w1-p100': ('kata-fc', 'devmapper'),
}


def _catalog():
    source = (PROJECT/'cases.json').read_bytes()
    catalog = decode_json(source)
    for key in ('table_5_1', 'table_7_1'):
        require(catalog['outputs'][key] == list(CASES), f'R07 {key} case list differs')
    for case, (runtime, storage) in CASES.items():
        row, = (r for r in catalog['cases'] if r['id'] == case)
        expected = {'pass': 'mem', 'workers': 1, 'pods_per_worker': 100,
                    'runtime': runtime, 'runtime_filesystem': storage}
        require(canonical_json({k: row[k] for k in expected}) == canonical_json(expected),
                'R07 memory case differs')
    return sha(source)


def read_case(directory):
    """Retain the per-worker readings, reported identities and effective software."""
    return verified_case(*verified_inputs(directory))


def verified_case(inputs, nodes, report):
    """Match an already replayed run to its memory case and software profiles."""
    case = inputs.experiment.sources[0].path.stem
    require(case in CASES, 'R07 memory case differs')
    document, digest = load_yaml_source(PROJECT/(case+'.yaml'))
    config = results.sleep_settings(inputs, document, digest, CASES[case], 'memory')
    observed = report['measurement']
    baseline, loaded = observed['baseline'], observed['loaded']
    return {
        **results.sleep_provenance(inputs, nodes, report, config, 'memory'),
        'worker': observed['worker'], 'job_uid': observed['job_uid'],
        'baseline': baseline, 'loaded': loaded, 'background': observed['background'],
        'free_delta_sum_kib': sum(baseline['free_kib'])-sum(loaded['free_kib']),
        'ready_pods': observed['ready_pods'], 'mib_per_pod': observed['mib_per_pod'],
    }


def _match(rows):
    by_case = {row['case']: row for row in rows}
    require(by_case.keys() == CASES.keys(), 'Expected each R07 memory case once')
    require(len({r['run_id'] for r in rows}) == len(rows), 'Reused R07 run_id')
    results.match_guests(rows, 'memory')
    return [by_case[case] for case in CASES]


def analyze(directories):
    """Use the exact signed sums since every run has eleven readings and 100 Ready Pods."""
    paths = tuple(directories)
    require(len(paths) == len(CASES), 'Expected three R07 memory results')
    digest = _catalog()
    rows = _match([read_case(path) for path in paths])
    baseline = rows[0]
    denominator = baseline['free_delta_sum_kib']
    require(denominator > 0, 'R07 memory needs a positive runc baseline')
    fields = ('case', 'run_id', 'runtime', 'runtime_filesystem', 'ready_pods', 'mib_per_pod')
    estimates, comparisons = [], []
    for row in rows:
        point = {k: row[k] for k in fields}
        estimates.append(point)
        ratio = None if row is baseline else 100*row['free_delta_sum_kib']/denominator
        comparisons.append({**point, 'baseline_run_id': baseline['run_id'],
                            'percent_of_runc': ratio})
    return {
        'scope': 'Whole-worker MemFree including runtime and background activity',
        'table_5_1_calculation': '(sum of baseline KiB - sum of loaded KiB) / (11 * 1024 * 100)',
        'table_7_1_calculation': '100 * Kata MiB per Pod / runc MiB per Pod',
        'catalog_sha256': digest, 'scientific_qualified': False,
        'physical_placement_verified': False, 'teardown_independently_verified': False,
        'runs': {row['run_id']: row for row in rows},
        'tables': {'table_5_1': estimates, 'table_7_1': comparisons},
    }


def render(directories, output_dir):
    """Write both CSV tables with their complete analysis in a fresh directory."""
    paths = tuple(map(Path, directories))
    target = kube_results.output_directory(paths, output_dir)
    data = analyze(paths)
    files = {'analysis.json': canonical_json(data)+b'\n'}
    for number in ('5.1', '7.1'):
        rows = data['tables']['table_'+number.replace('.', '_')]
        stream = StringIO(newline='')
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)
        files[f'table-{number}.csv'] = stream.getvalue().encode()
    kube_results.write_files(target, files)


if __name__ == '__main__':
    kube_results.run_cli(__doc__, 3, render)
