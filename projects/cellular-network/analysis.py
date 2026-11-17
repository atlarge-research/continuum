"""Offline worked comparison of hash-bound maintained translation observations."""

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import tarfile
from uuid import UUID

from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_lock import load_lock, prepare_lock
from input.configuration.yaml_io import load_yaml_source

from modules.benchmarks.text_translation.runtime import reextract_result


PROJECT = Path(__file__).resolve().parent
METRICS = {
    'processing': ('subscriber.raw_processing_mean_ms', 'subscriber.service'),
    'rtt': ('publisher.3.raw_rtt_mean_ms', 'publisher.3.source_stamp_reply'),
    'preparation': ('publisher.3.raw_preparation_mean_ms', 'publisher.3.preparation'),
}
LIMITATIONS = [
    'One observed invocation per arm; no run-to-run variability or statistical significance.',
    'Raw finite marginal means in milliseconds; no causal network-effect claim.',
    'One-way exclusions describe negative wall samples, not clock accuracy or improvement.',
    'Queue timing is unobserved; no residual or end-to-end decomposition.',
    'Marginal records are incomplete; Focal guest kernel measurements are unsupported.',
    'Point resource observations establish no continuous enforcement or exclusive capacity.',
    'Ordered output agreement establishes neither unique requests nor translation accuracy.',
    'Maintained model and the selected 530-second case establish no original thesis equivalence.',
    'Replay matrix, scientific, publication and final frozen-source acceptance remain separate.',
]


def require(condition, message):
    """Refuse inconsistent evidence rather than infer missing observations."""
    if not condition:
        raise ValueError(message)


def encode(value):
    """Serialize deterministic finite JSON without operator filesystem paths."""
    return (json.dumps(value, sort_keys=True, allow_nan=False, indent=2) + '\n').encode()


def read_file(root, name):
    """Read only an explicit bounded regular file within this evidence directory."""
    relative = Path(name)
    require(isinstance(name, str) and not relative.is_absolute()
            and name == relative.as_posix() and '..' not in relative.parts,
            'Evidence paths must be canonical relative names')
    path = root / relative
    require(path.resolve(strict=True) == path and path.is_file(), 'Evidence file is not regular')
    require(path.stat().st_size <= 64 * 1024**2, 'Evidence file exceeds the bounded case size')
    return path.read_bytes()


def check_hash(root, name, digest):
    """Bind bytes to an explicit catalog or preservation SHA-256."""
    raw = read_file(root, name)
    require(hashlib.sha256(raw).hexdigest() == digest, 'Evidence hash differs: ' + name)
    return raw


def _selection_json(raw):
    """Reject ambiguous external JSON rather than choose a duplicate field."""
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'Duplicate external catalog field: ' + key)
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs)


def _catalog_policy(catalog):
    """Only the two ordered observation blocks are replaceable outside Git."""
    require(isinstance(catalog, dict) and isinstance(catalog.get('cases'), list)
            and all(isinstance(case, dict) for case in catalog['cases']),
            'Invalid external catalog structure')
    return {**catalog, 'cases': [{key: value for key, value in case.items() if key != 'accepted'}
                                 for case in catalog['cases']]}


def _candidate_pair(catalog):
    """A candidate selection names two distinct canonical UUIDs at one explicit source."""
    observations = []
    for case in catalog['cases']:
        accepted = case.get('accepted')
        require(isinstance(accepted, dict) and set(accepted) == {
            'files', 'lock_sha256', 'preservation_file', 'run_id', 'source_commit'},
            'External observation fields differ')
        require(isinstance(accepted['source_commit'], str)
                and re.fullmatch(r'[0-9a-f]{40}', accepted['source_commit']),
                'Candidate source requires an explicit 40-hex commit')
        run_id = accepted['run_id']
        require(isinstance(run_id, str) and str(UUID(run_id)) == run_id,
                'Candidate run requires a canonical UUID')
        preserved = accepted['preservation_file']
        require(isinstance(preserved, str), 'Preservation filename must be explicit')
        files = accepted['files']
        required = {'native-result/result.json', 'native-result/experiment_lock.json',
                    'source.tar', 'portable-reextract.json'}
        require(preserved not in required and isinstance(files, dict)
                and set(files) == required | {preserved}
                and all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                        for value in files.values())
                and accepted['lock_sha256'] == files['native-result/experiment_lock.json'],
                'External observation pins differ from the closed file contract')
        observations.append(accepted)
    require(len(observations) == 2
            and len({row['run_id'] for row in observations}) == 2
            and len({row['source_commit'] for row in observations}) == 1,
            'Candidate pair requires distinct runs at the same explicit source')


def load_catalog(catalog_path=None, catalog_sha256=None):
    """Verify runnable file identities separately from historical accepted locks."""
    catalog = json.loads((PROJECT / 'cases.json').read_bytes())
    for name, digest in catalog['runnable_files'].items():
        check_hash(PROJECT, name, digest)
    if catalog_path is None and catalog_sha256 is None:
        return catalog
    require(catalog_path is not None and isinstance(catalog_sha256, str)
            and re.fullmatch(r'[0-9a-f]{64}', catalog_sha256),
            'External catalog path and SHA-256 must be supplied together')
    path = Path(catalog_path).absolute()
    require(path.stat().st_size <= 1024**2, 'External catalog exceeds one MiB')
    selected = _selection_json(check_hash(path.parent.resolve(strict=True), path.name,
                                          catalog_sha256))
    require(encode(_catalog_policy(selected)) == encode(_catalog_policy(catalog)),
            'External catalog changes immutable case policy or runnable identities')
    _candidate_pair(selected)
    return selected


def _candidate_policy(root, case):
    """Compare a candidate's saved lock with canonical intent using public offline APIs."""
    accepted = case['accepted']
    raw = check_hash(root, 'native-result/experiment_lock.json', accepted['lock_sha256'])
    actual, _ = load_lock(root / 'native-result/experiment_lock.json')
    experiment, _ = load_yaml_source(PROJECT / case['configuration'])
    software, _ = load_yaml_source(PROJECT / 'software.yaml')
    environment = {'provider': {'name': 'qemu', 'config': {
        'base_path': actual.provider.config['base_path'],
        'ip': dict(actual.provider.config['ip']), 'cpu_pin': True, 'netperf': False,
        'delete_on_exit': True, 'guest_release': '20.04', 'external_physical_machines': [],
    }}}
    expected = resolve_documents(experiment, environment, software, actual.sources)
    require(prepare_lock(expected).serialized == raw, 'Candidate canonical native policy differs')
    result = json.loads(read_file(root, 'native-result/result.json'))
    options = dict(actual.benchmark.config)
    options.pop('image_pins')
    require(encode(result['resolved_inputs']) == encode(options),
            'Candidate result differs from locked policy')
    archive = check_hash(root, 'source.tar', accepted['files']['source.tar'])
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as source:
            comment = source.pax_headers.get('comment')
    except tarfile.TarError as error:
        raise ValueError('Candidate source archive has no readable Git commit comment') from error
    require(comment == accepted['source_commit'], 'Candidate source archive commit claim differs')


def read_case(case_id, root, accepted):
    """Verify preservation and use the existing model-free portable re-extractor."""
    root = Path(root).resolve(strict=True)
    for name, digest in accepted['files'].items():
        check_hash(root, name, digest)
    preservation = json.loads(read_file(root, accepted['preservation_file']))
    payloads = preservation.get('payloads', preservation)
    total = 0
    for name, record in payloads.items():
        raw = check_hash(root, name, record['sha256'])
        require(len(raw) == record['bytes'], 'Preserved byte count differs: ' + name)
        total += len(raw)
    require(total <= 128 * 1024**2, 'Preserved case exceeds the bounded total size')
    result = json.loads(read_file(root, 'native-result/result.json'))
    require(result['run_id'] == accepted['run_id']
            and result['lock_sha256'] == 'sha256:' + accepted['lock_sha256'],
            'Result differs from the accepted invocation/lock')
    require(result['outcome']['status'] == result['workload_cleanup']['status'] == 'succeeded'
            and result['deployment_teardown']['status'] == 'succeeded',
            'Accepted functional result requires successful workload and teardown')
    require(result['resolved_inputs']['frequency'] == 1
            and result['resolved_inputs']['duration'] == 530, 'Different selected demand')
    replayed = reextract_result(root / 'native-result')
    require(replayed == json.loads(read_file(root, 'portable-reextract.json')),
            'Preserved exact-source replay differs from current portable re-extraction')
    metadata = json.loads(read_file(root, 'native-result/benchmark/measurement.json'))
    counts = replayed['counts']
    require(all(counts[key] == 53 for key in
                ('publisher.3.sent', 'subscriber.processed', 'publisher.3.received')),
            'Both selected arms require exactly 53 texts')
    sample_count = len(list(csv.DictReader(io.StringIO(
        read_file(root, 'native-result/benchmark/samples.csv').decode('utf-8')))))
    require(sample_count == 265, 'Selected marginal timing row count differs')
    row = {
        'case': case_id, 'source_commit': accepted['source_commit'],
        'run_id': result['run_id'], 'lock_sha256': accepted['lock_sha256'],
        'result_sha256': accepted['files']['native-result/result.json'],
        'source_archive_sha256': accepted['files']['source.tar'],
        'preservation_sha256': accepted['files'][accepted['preservation_file']],
        'reextract_sha256': accepted['files']['portable-reextract.json'],
        'observed_invocations': 1, 'sent': counts['publisher.3.sent'],
        'processed': counts['subscriber.processed'], 'received': counts['publisher.3.received'],
        'ordered_output_agreement': True, 'timing_rows': sample_count,
        'one_way_excluded': counts['subscriber.one_way_clock_skew_excluded'],
        'marginal_records_complete': replayed['marginal_records_complete'],
        'direct_queue_complete': metadata['direct_queue_complete'],
    }
    for label, (metric, series) in METRICS.items():
        mean = replayed['metrics'][metric]
        observation = metadata['series'][series]
        require(math.isfinite(mean) and observation['complete']
                and observation['valid_count'] == 53, 'Incomplete finite series: ' + label)
        row[label + '_mean_ms'] = mean
        row[label + '_samples'] = observation['valid_count']
    return row


def analyze(standard, verizon, *, catalog_path=None, catalog_sha256=None):
    """Compare the two catalog-bound observations, without loading a model or starting guests."""
    catalog = (load_catalog() if catalog_path is None and catalog_sha256 is None else
               load_catalog(catalog_path, catalog_sha256))
    roots = (Path(standard).resolve(), Path(verizon).resolve())
    rows = [read_case(case['id'], root, case['accepted'])
            for case, root in zip(catalog['cases'], roots)]
    if catalog_path is not None:
        for case, root in zip(catalog['cases'], roots):
            _candidate_policy(root, case)
    require(len({row['run_id'] for row in rows}) == 2, 'Case invocations must be distinct')
    for name in ('corpus.fixture.json', 'outputs.json', 'resources.requested.json'):
        relative = 'native-result/benchmark/' + name
        require(read_file(roots[0], relative) == read_file(roots[1], relative),
                'Selected fixture/output/resource comparison differs: ' + name)
    report = {'schema_version': 1, 'study': 'R14 maintained worked comparison',
              'metric_unit': 'milliseconds', 'aggregation': 'raw per-invocation means',
              'cases': rows, 'limitations': LIMITATIONS,
              'runnable_files': catalog['runnable_files'],
              'replay_matrix': catalog['replay_matrix']}
    if catalog_path is not None:
        report['selection_sha256'] = catalog_sha256
    return report


def write_outputs(directory, report):
    """Create a standalone JSON, CSV and Markdown table in a new output directory."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    (directory / 'comparison.json').write_bytes(encode(report))
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=list(report['cases'][0]), lineterminator='\n')
    writer.writeheader()
    writer.writerows(report['cases'])
    (directory / 'comparison.csv').write_text(stream.getvalue(), encoding='utf-8')
    lines = ['| Case | Sent/processed/received | Processing mean (ms) | RTT mean (ms) | '
             'Preparation mean (ms) | Negative one-way exclusions |',
             '| --- | --- | ---: | ---: | ---: | ---: |']
    for row in report['cases']:
        lines.append(f"| {row['case']} | {row['sent']}/{row['processed']}/{row['received']} | "
                     f"{row['processing_mean_ms']:.6f} | {row['rtt_mean_ms']:.6f} | "
                     f"{row['preparation_mean_ms']:.6f} | {row['one_way_excluded']} |")
    lines.extend(['', 'One observed invocation per arm; each raw mean uses 53 samples. '
                  'Display rounds to six decimal milliseconds. See comparison.json for limits.'])
    (directory / 'comparison.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    """Accept operator paths as arguments; no evidence path is stored in the project."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('standard', type=Path, help='Preserved standard evidence root')
    parser.add_argument('verizon', type=Path, help='Preserved Verizon evidence root')
    parser.add_argument('output', type=Path, help='New output directory')
    parser.add_argument('--catalog', type=Path, help='External candidate catalog with new run pins')
    parser.add_argument('--catalog-sha256', help='SHA-256 of the exact external catalog bytes')
    args = parser.parse_args()
    if (args.catalog is None) != (args.catalog_sha256 is None):
        parser.error('--catalog and --catalog-sha256 must be supplied together')
    write_outputs(args.output, analyze(args.standard, args.verizon,
        catalog_path=args.catalog, catalog_sha256=args.catalog_sha256))


if __name__ == '__main__':
    main()
