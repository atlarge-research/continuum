"""Compare standard and Verizon LTE translation runs from portable CLI results."""

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
from uuid import UUID

from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_lock import prepare_lock, replay_lock
from input.configuration.runtime_receipt import decode_json
from input.configuration.validation_utils import is_int
from input.configuration.yaml_io import load_yaml_source
from modules.benchmarks.image_classification.resources import allocations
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
    """Verify runnable files independently of the archived development runs."""
    catalog = json.loads((PROJECT / 'cases.json').read_bytes())
    for name, digest in catalog['runnable_files'].items():
        check_hash(PROJECT, name, digest)
    return catalog


def _check_lock(directory, case, result):
    """Allow local deployment paths and addresses while preserving the study settings."""
    raw = read_file(directory, 'experiment_lock.json')
    require(result['lock_sha256'] == 'sha256:' + hashlib.sha256(raw).hexdigest(),
            'Run differs from its experiment lock')
    document = decode_json(raw)
    actual, _ = replay_lock(document)
    experiment, _ = load_yaml_source(PROJECT / case['configuration'])
    software, _ = load_yaml_source(PROJECT / 'software.yaml')
    config = document['payload']['settings']['provider']['config']
    environment = {'provider': {'name': 'qemu', 'config': {
        **config, 'cpu_pin': True, 'netperf': False, 'delete_on_exit': True,
        'guest_release': '20.04', 'external_physical_machines': [],
    }}}
    expected = resolve_documents(experiment, environment, software, actual.sources)
    require(prepare_lock(expected).serialized == raw, 'Run differs from canonical study policy')
    options = dict(actual.benchmark.config)
    options.pop('image_pins')
    require(encode(result['resolved_inputs']) == encode(options),
            'Result differs from locked workload settings')
    return config['base_path']


def _run_host(directory, case, result):
    """Check the local host, traffic arm and requested application resources."""
    def artifact(role, path):
        record = result['artifacts'].get(role)
        require(record and record['path'] == path, 'Missing or misplaced artifact: ' + role)
        return decode_json(read_file(directory, path))

    workspace = _check_lock(directory, case, result)
    invocation = artifact('infrastructure.invocation', 'invocation.json')
    require(invocation['workspace'] == workspace and len(invocation['owners']) == 1,
            'Expected one local QEMU workspace')
    owner, = invocation['owners']
    machine = owner['machine_id']
    require(owner['owner_id'] == 'local' and isinstance(machine, str)
            and re.fullmatch('[a-f0-9]{32}', machine) and machine != '0' * 32,
            'Missing local host identity')
    resources = artifact('resources.requested.json', 'benchmark/resources.requested.json')
    children = resources.get('processing_children')
    requested = allocations(result['resolved_inputs'])
    require(is_int(children) and children == 1
            and encode(resources.get('allocations')) == encode(requested),
            'Translation resource policy differs')
    if case['network_emulation']:
        network = artifact('infrastructure.network_validation', 'network_validation.json')
        replay = artifact('infrastructure.replay_validation', 'replay_validation.json')
        require(network['status'] == replay['status'] == 'complete'
                and replay['inputs']['preset'] == case['wireless_preset']
                and replay['cleanup'] == 'verified', 'Verizon replay or cleanup incomplete')
    else:
        require('infrastructure.replay_validation' not in result['artifacts'],
                'Unexpected replay in standard run')
    return machine


def _read_run(directory, case):
    raw = read_file(directory, 'result.json')
    result = decode_json(raw)
    replayed = reextract_result(directory)
    run_id = result['run_id']
    require(isinstance(run_id, str) and str(UUID(run_id)) == run_id,
            'Expected a canonical run UUID')
    require(result['deployment_teardown']['status'] == 'succeeded',
            'Run requires successful deployment teardown')
    require(result['artifacts'].get('experiment.lock', {}).get('path') == 'experiment_lock.json',
            'Missing experiment lock artifact')
    machine = _run_host(directory, case, result)
    identity = {'run_id': run_id, 'lock_sha256': result['lock_sha256'].removeprefix('sha256:'),
                'result_sha256': hashlib.sha256(raw).hexdigest()}
    return _summary(directory, case['id'], identity, result, replayed), machine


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
    identity = {
        'source_commit': accepted['source_commit'], 'run_id': result['run_id'],
        'lock_sha256': accepted['lock_sha256'],
        'result_sha256': accepted['files']['native-result/result.json'],
        'source_archive_sha256': accepted['files']['source.tar'],
        'preservation_sha256': accepted['files'][accepted['preservation_file']],
        'reextract_sha256': accepted['files']['portable-reextract.json'],
    }
    return _summary(root / 'native-result', case_id, identity, result, replayed)


def _summary(directory, case_id, identity, result, replayed):
    for name in ('measurement.json', 'samples.csv', 'resources.requested.json',
                 'corpus.fixture.json', 'outputs.json'):
        require(result['artifacts'].get(name, {}).get('path') == 'benchmark/' + name,
                'Missing or misplaced translation artifact: ' + name)
    metadata = json.loads(read_file(directory, 'benchmark/measurement.json'))
    counts = replayed['counts']
    require(all(counts[key] == 53 for key in
                ('publisher.3.sent', 'subscriber.processed', 'publisher.3.received')),
            'Both selected arms require exactly 53 texts')
    sample_count = len(list(csv.DictReader(io.StringIO(
        read_file(directory, 'benchmark/samples.csv').decode('utf-8')))))
    require(sample_count == 265, 'Selected marginal timing row count differs')
    row = {
        'case': case_id, **identity,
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


def analyze(standard, verizon, *, runs=False):
    """Keep operator results distinct from the pinned worked example."""
    catalog = load_catalog()
    roots = (Path(standard).resolve(strict=True), Path(verizon).resolve(strict=True))
    pairs = zip(catalog['cases'], roots, strict=True)
    if runs:
        (first, host), (second, other) = (_read_run(root, case) for case, root in pairs)
        require(host == other, 'Run both arms on the same host')
        rows = [first, second]
    else:
        rows = [read_case(case['id'], root, case['accepted']) for case, root in pairs]
        roots = [root / 'native-result' for root in roots]
    require(len({row['run_id'] for row in rows}) == 2, 'Case invocations must be distinct')
    for name in ('corpus.fixture.json', 'outputs.json', 'resources.requested.json'):
        relative = 'benchmark/' + name
        require(read_file(roots[0], relative) == read_file(roots[1], relative),
                'Selected fixture/output/resource comparison differs: ' + name)
    return {
        'schema_version': 2 if runs else 1,
        'study': catalog['study'] if runs else 'R14 maintained worked comparison',
        'metric_unit': 'milliseconds', 'aggregation': 'raw per-invocation means',
        'cases': rows, 'limitations': LIMITATIONS,
        'runnable_files': catalog['runnable_files'], 'replay_matrix': catalog['replay_matrix'],
    }


def write_outputs(directory, report):
    """Create a standalone JSON, CSV and Markdown table in a new output directory."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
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
    parser.add_argument('standard', type=Path, help='Standard result directory')
    parser.add_argument('verizon', type=Path, help='Verizon LTE result directory')
    parser.add_argument('output', type=Path, help='New output directory')
    parser.add_argument('--runs', action='store_true',
                        help='Read two CLI invocation directories instead of the archived example')
    args = parser.parse_args()
    write_outputs(args.output, analyze(args.standard, args.verizon, runs=args.runs))


if __name__ == '__main__':
    main()
