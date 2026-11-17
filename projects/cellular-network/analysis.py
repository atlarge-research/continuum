"""Offline worked comparison of two explicitly accepted maintained translation runs."""

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path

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


def load_catalog():
    """Verify runnable file identities separately from historical accepted locks."""
    catalog = json.loads((PROJECT / 'cases.json').read_bytes())
    for name, digest in catalog['runnable_files'].items():
        check_hash(PROJECT, name, digest)
    return catalog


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


def analyze(standard, verizon):
    """Compare the two catalog-bound observations, without loading a model or starting guests."""
    catalog = load_catalog()
    roots = (Path(standard).resolve(), Path(verizon).resolve())
    rows = [read_case(case['id'], root, case['accepted'])
            for case, root in zip(catalog['cases'], roots)]
    require(len({row['run_id'] for row in rows}) == 2, 'Case invocations must be distinct')
    for name in ('corpus.fixture.json', 'outputs.json', 'resources.requested.json'):
        relative = 'native-result/benchmark/' + name
        require(read_file(roots[0], relative) == read_file(roots[1], relative),
                'Selected fixture/output/resource comparison differs: ' + name)
    return {'schema_version': 1, 'study': 'R14 maintained worked comparison',
            'metric_unit': 'milliseconds', 'aggregation': 'raw per-invocation means',
            'cases': rows, 'limitations': LIMITATIONS,
            'runnable_files': catalog['runnable_files'],
            'replay_matrix': catalog['replay_matrix']}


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
    args = parser.parse_args()
    write_outputs(args.output, analyze(args.standard, args.verizon))


if __name__ == '__main__':
    main()
