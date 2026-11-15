"""Re-extract finite endpoint-local records without conflating MQTT or HTTP timings."""

# Keep each complete native record predicate visible as one contract.
# pylint: disable=too-many-boolean-expressions

import csv
import io
import json
import math
from pathlib import Path, PurePosixPath
import re
import statistics

from application.image_classification.src import knative_protocol as fixture_protocol
from modules.benchmarks.result_bundle import load_result_bundle


def fixture_path():
    """The existing reviewed source manifest; acquisition stays in the image workflow."""
    return Path(__file__).resolve().parents[3] / (
        'application/image_classification/src/assets/inputs.json')


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate local measurement field')
        result[key] = value
    return result


def _constant(value):
    raise ValueError(f'Nonfinite local measurement: {value}')


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63


def extract(raw, expected, fixture, binding):
    """Require every actual inference, its observed fixture cycle and raw local intervals."""
    if not _integer(expected) or not expected:
        raise ValueError('Invalid local finite request count')
    names = {PurePosixPath(sample.context_path).name for sample in fixture.samples}
    records, summaries, cycle = [], [], {}
    previous = ()
    for line in raw.decode('utf-8').splitlines():
        first, separator, body = line.partition(' ')
        if not (separator and 'T' in first and first.endswith('Z')):
            body = line
        summary = re.fullmatch(r'Finished, processed ([0-9]+) images', body)
        if summary:
            summaries.append(int(summary[1]))
        if not body.startswith('LOCAL_RESULT '):
            if 'LOCAL_RESULT' in body:
                raise ValueError('Malformed local result framing')
            continue
        row = json.loads(body.removeprefix('LOCAL_RESULT '), object_pairs_hook=_object,
                         parse_constant=_constant)
        if (not isinstance(row, dict) or set(row) != {
            'sequence', 'sample', 'predictions', 'generated_ns', 'processing_started_ns',
            'completed_ns', 'clock', 'scope'}
            or not _integer(row['sequence']) or row['sequence'] != len(records)
            or len(records) >= expected or not isinstance(row['sample'], str)
            or row['sample'] not in names or row['clock'] != 'time.time_ns'
            or row['scope'] != 'same_guest_processes'):
            raise ValueError('Local record identity, sequence or clock differs')
        offset = row['sequence'] % len(names)
        if offset not in cycle:
            if row['sample'] in cycle.values():
                raise ValueError('Local first cycle repeats a selected image')
            cycle[offset] = row['sample']
        elif cycle[offset] != row['sample']:
            raise ValueError('Local selected-image cycle changed')
        values = tuple(row[name] for name in ('generated_ns', 'processing_started_ns',
                                             'completed_ns'))
        if (not all(_integer(value) for value in values) or not values[0] <= values[1] <= values[2]
            or (previous and (values[0] < previous[0] or values[1] < previous[2]))):
            raise ValueError('Local wall-clock intervals are reversed or overlap processing')
        previous = values
        predictions = row['predictions']
        if not isinstance(predictions, list) or len(predictions) != 5:
            raise ValueError('Expected five local indexed predictions')
        indexes, last = set(), math.inf
        for prediction in predictions:
            if (not isinstance(prediction, dict) or set(prediction) != {'index', 'score', 'label'}
                or not _integer(prediction['index']) or prediction['index'] >= fixture.class_count
                or prediction['index'] in indexes
                or not isinstance(prediction['label'], str) or not prediction['label']
                or len(prediction['label']) > 1024
                or any(ord(char) < 32 for char in prediction['label'])
                or not isinstance(prediction['score'], (int, float))
                or isinstance(prediction['score'], bool) or not math.isfinite(prediction['score'])
                or not 0 <= prediction['score'] <= min(1, last)):
                raise ValueError('Invalid local indexed prediction')
            indexes.add(prediction['index'])
            last = prediction['score']
        records.append(row)
    if len(records) != expected or summaries != [expected]:
        raise ValueError('Local actual records or completion summary are incomplete')
    output = io.StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(('sequence', 'sample', 'processing_ns', 'latency_ns'))
    processing, latency = [], []
    for row in records:
        process_ns = row['completed_ns'] - row['processing_started_ns']
        latency_ns = row['completed_ns'] - row['generated_ns']
        processing.append(process_ns)
        latency.append(latency_ns)
        writer.writerow((row['sequence'], row['sample'], process_ns, latency_ns))
    metadata = {'kind': 'ContinuumLocalClassificationMeasurements', 'schema_version': 1,
                'binding': binding, 'requested': expected, 'processed': len(records),
                'input_set': fixture.input_set, 'manifest_sha256': fixture.manifest_sha256,
                'model_sha256': fixture.model_sha256, 'labels_sha256': fixture.labels_sha256,
                'observed_cycle': [cycle[index] for index in sorted(cycle)], 'records': records,
                'limits': 'Same-guest wall-clock intervals; observed unsorted image cycle. '
                'No prediction-reference, accuracy, historical-order, sustained-rate or '
                'scientific aggregation qualification.'}
    return output.getvalue().encode(), metadata, {
        'local.processing_ns.mean_untrimmed': statistics.fmean(processing),
        'local.latency_ns.mean_untrimmed': statistics.fmean(latency)}


def read_measurements(directory):
    """Reproduce exact local CSV/metadata after all portable artifact hashes verify."""
    root = Path(directory)
    result = load_result_bundle(root)
    if (result['procedure_id'] != 'image_classification' or not result['acceptance']['passed']
        or result['deployment_teardown']['status'] != 'succeeded'):
        raise ValueError('Incomplete local result bundle')
    def artifact(role):
        return root / result['artifacts'][role]['path']
    image, = result['observed_images']
    if image['role'] != 'combined':
        raise ValueError('Expected the separate local combined image family')
    native = json.loads(artifact('combined.inspect.json').read_bytes())
    if (not re.fullmatch(r'[a-f0-9]{64}', native['Id'])
        or native['Image'] != image['observed_image_id']
        or native['Config']['Image'] != image['staged_ref']):
        raise ValueError('Local native image binding differs')
    binding = {'vm_id': image['vm_id'], 'container_id': native['Id'], 'image': image,
               'artifact': result['artifacts']['combined.stdout']['path'], 'format': 'docker'}
    fixture = fixture_protocol.load_fixture(artifact('fixture.manifest.json'))
    expected = result['resolved_inputs']['frequency'] * result['resolved_inputs']['duration']
    samples, metadata, metrics = extract(artifact('combined.stdout').read_bytes(), expected,
                                          fixture, binding)
    if (samples != artifact('samples.csv').read_bytes()
        or metadata != json.loads(artifact('measurement.json').read_bytes())
        or result['counts'] != {'combined.requested': expected, 'combined.processed': expected}
        or any(result['metrics'].get(key) != value for key, value in metrics.items())):
        raise ValueError('Local measurements differ from exact native records')
    return result, metadata, list(csv.DictReader(io.StringIO(samples.decode())))
