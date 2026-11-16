"""Execute maintained translation through the existing owned MQTT lifecycle."""

# The concrete sibling procedures intentionally share this internal lifecycle.
# pylint: disable=protected-access

import ast
import hashlib
import json
from pathlib import Path
import re
import statistics
from types import SimpleNamespace

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.execution import publish_completion
from modules.benchmarks.result_bundle import load_result_bundle
from modules.runtime_dispatch import BenchmarkRuntime
from modules.benchmarks.image_classification import runtime as mqtt
from modules.benchmarks.text_translation.fixture import FIXTURE, PINS, expected_count


def planned_scope(experiment, plan):
    """Reject extra participants and backends before entering the common stock planner."""
    resources = experiment.infrastructure.resources
    if experiment.provider.descriptor.name != 'qemu':
        raise ValueError('Translation requires the QEMU provider')
    if (len(resources) != 3 or any(vm.tier == 'edge' for vm in resources)
        or sum(vm.tier == 'endpoint' for vm in resources) != 1
        or experiment.run.required_prior_phase is not None or experiment.run.prepare_for_resume):
        raise ValueError('Translation requires a fresh controller, cloud worker and endpoint')
    scope = mqtt._planned_scope(experiment, plan, procedure_id='text_translation')
    expected_count(scope[-1])
    if experiment.benchmark.config['image_pins'] != PINS:
        raise ValueError('Translation image pair differs from the predeclared expectation')
    return scope


def preflight(prepared):
    """Validate the concrete procedure before any guest or registry effects."""
    planned_scope(prepared.experiment, prepared.plan)


def _scope(experiment, plan, deployment, staged, forwards):
    owner, controller, worker, endpoints, declarations, options = planned_scope(experiment, plan)
    guests, images = mqtt._bound_images(experiment, plan, deployment, staged, forwards,
                                        owner, declarations)
    return mqtt._Scope(owner, guests[controller], guests[worker],
                       tuple(guests[vm_id] for vm_id in endpoints), options, images,
                       experiment.provider.config.get('guest_release', '20.04') == '22.04')


def _values(lines, label, expected, *, nonnegative=True):
    pattern = re.compile(r'\b'+re.escape(label)+r'\s*:\s*([+-]?[0-9]+)\s*$')
    values = [int(match.group(1)) for line in lines if (match := pattern.search(line))]
    if (len(values) != expected or sum(line.count(label) for line in lines) != expected
        or nonnegative and any(value < 0 for value in values)):
        raise ValueError('Missing, malformed or extra translation timing: '+label)
    return values


def text_metrics(worker, publishers, expected):
    """Compare exact ordered text/replies; expose raw finite points, without trimmed statistics."""
    if len(publishers) != 1 or not 1 <= expected <= len(FIXTURE['entries']):
        raise ValueError('Translation requires one publisher and the declared corpus prefix')
    entries = FIXTURE['entries'][:expected]
    wanted = [row['output'] for row in entries]
    outputs = [match.group(1) for line in worker
               if (match := re.search(r'\] Translated text: (.*)$', line))]
    if outputs != wanted:
        raise ValueError('Subscriber Dutch outputs differ from the predeclared corpus prefix')
    processing = _values(worker, 'Processing (ns)', expected)
    one_way = _values(worker, 'Latency (ns)', expected, nonnegative=False)
    mqtt._summary(worker, r'Finished, processed texts: ([0-9]+)\s*$', expected)
    vm_id, lines = next(iter(publishers.items()))
    inputs = [match.group(1) for line in lines
              if (match := re.search(r'\bSending text: (.*)$', line))]
    if inputs != [row['input'] for row in entries]:
        raise ValueError('Publisher inputs differ from the baked corpus prefix')
    replies = []
    for line in lines:
        match = re.search(r'(?:^|\s)(b[\'"].*)$', line)
        if match:
            try:
                raw = ast.literal_eval(match.group(1))
                if (not isinstance(raw, bytes) or len(raw) <= 20
                    or not re.fullmatch(b'[0-9]{20}', raw[-20:])):
                    raise ValueError('Invalid translation timestamp suffix')
                replies.append(raw[:-20].decode('utf-8'))
            except (ValueError, SyntaxError, UnicodeError) as error:
                raise ValueError('Malformed published translation reply') from error
    if replies != wanted:
        raise ValueError('Publisher Dutch replies differ from the predeclared outputs')
    latency = _values(lines, 'Latency (ns)', expected)
    preparation = _values(lines, 'Preparation and preprocessing (ns)', expected)
    _values(lines, 'Sending data (bytes)', expected)
    mqtt._summary(lines, r'Finished, sent ([0-9]+) texts\s*$', expected)
    mqtt._summary(lines, r'All ([0-9]+) texts have been received back\s*$', expected)
    return ({'subscriber.processed': expected,
             'subscriber.one_way_clock_skew_excluded': sum(value < 0 for value in one_way),
             f'publisher.{vm_id}.sent': expected, f'publisher.{vm_id}.received': expected},
            mqtt._finite({'subscriber.raw_processing_mean_ms': statistics.mean(processing)/1e6,
                          f'publisher.{vm_id}.raw_rtt_mean_ms': statistics.mean(latency)/1e6,
                          f'publisher.{vm_id}.raw_preparation_mean_ms':
                              statistics.mean(preparation)/1e6}),
            {'fixture_sha256': hashlib.sha256(canonical_json(FIXTURE)).hexdigest(),
             'observed_inputs': inputs, 'observed_outputs': outputs, 'observed_replies': replies,
             'limit': 'Ordered output agreement only; no accuracy or unique-message claim.'})


def _demand(options):
    return {'configured_frequency': options['frequency'],
            'frequency_hz_per_publisher': float(options['frequency'])/10,
            'duration_seconds': options['duration'], 'publisher_count': 1,
            'kind': 'configured_nominal_demand_not_observed_offer_rate'}


class _Run(mqtt._Run):
    procedure_id = 'text_translation'
    name_prefix = 'translation'
    benchmark_label = 'text-translation'

    @property
    def expected_count(self):
        return expected_count(self.scope.options)

    @property
    def cpu_threads(self):
        return 1

    @property
    def job(self):
        job = super().job
        for item in job['spec']['template']['spec']['containers'][0]['env']:
            if item['name'] == 'CPU_THREADS':
                item['value'] = '1'
        return job

    def requested_resources(self):
        record = super().requested_resources()
        record['kind'] = 'ContinuumTranslationRequestedResources'
        record['unit_policy']['source'] = (
            'Maintained translation module; new GiB allocation baseline')
        record['processing_children'] = 1
        return record

    def measurement_demand(self):
        return _demand(self.scope.options)

    def prepare(self):
        self.save('corpus.fixture.json', canonical_json(FIXTURE))
        super().prepare()

    def completion_metrics(self, worker_lines, publisher_lines):
        counts, metrics, outputs = text_metrics(worker_lines, publisher_lines, self.expected_count)
        self.save('outputs.json', canonical_json(outputs))
        return counts, metrics


def expected_roles(endpoints=()):
    """Keep text expectation/output obligations explicit, including early failure results."""
    return (*mqtt._expected_roles(endpoints), 'corpus.fixture.json', 'outputs.json')


# The runtime dispatcher supplies this established seven-argument interface.
# pylint: disable-next=too-many-positional-arguments
def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Use the maintained single-worker lifecycle and its independent teardown."""
    return mqtt._run_single(experiment, plan, deployment, runner, staged, forwards, directory,
                            scope_factory=_scope, run_factory=_Run, roles_factory=expected_roles,
                            procedure_id='text_translation')


def finalize_result(completion):
    """Publish text-specific obligations without borrowing classification dispatch."""
    return publish_completion(completion, procedure_id='text_translation',
                              expected_artifact_roles=expected_roles(),
                              missing_detail='Translation evidence is missing', label='Translation')


def reextract_result(directory):
    """Recheck moved, hash-bound native logs and reproduce output/count/timing artifacts."""
    root = Path(directory)
    receipt = load_result_bundle(root)
    if receipt['procedure_id'] != 'text_translation' or not receipt['acceptance']['passed']:
        raise ValueError('Expected a complete maintained translation result')
    if (len(receipt['observed_images']) != 2
        or {image['role'] for image in receipt['observed_images']} != set(PINS)
        or any(image['source_ref'] != PINS[image['role']]['source_ref']
               or image['config_digest'] != PINS[image['role']]['config_digest']
               for image in receipt['observed_images'])):
        raise ValueError('Translation result differs from the declared matched image pair')

    def read(role):
        record = receipt['artifacts'][role]
        raw = (root/record['path']).read_bytes()
        if (len(raw) != record['size']
            or 'sha256:'+hashlib.sha256(raw).hexdigest() != record['sha256']):
            raise ValueError('Translation artifact changed during re-extraction: '+role)
        return raw

    if read('corpus.fixture.json') != canonical_json(FIXTURE):
        raise ValueError('Translation result uses a different predeclared fixture')
    expected = expected_count(receipt['resolved_inputs'])
    _, worker = mqtt._cri_streams(read('subscriber.cri'))
    publishers = {int(role.split('.')[1]): read(role).decode('utf-8').splitlines()
                  for role in receipt['artifacts']
                  if re.fullmatch(r'publisher\.[1-9][0-9]*\.stdout', role)}
    required = expected_roles(tuple(SimpleNamespace(vm_id=vm_id)
                                   for vm_id in publishers))
    if not set(required) <= set(receipt['expected_artifact_roles']):
        raise ValueError('Translation result omits procedure artifact obligations')
    counts, metrics, outputs = text_metrics(worker, publishers, expected)
    if (counts != receipt['counts'] or read('outputs.json') != canonical_json(outputs)
        or any(receipt['metrics'].get(key) != value for key, value in metrics.items())):
        raise ValueError('Translation output/count/metric replay differs')
    metadata = json.loads(read('measurement.json'))
    demand = _demand(receipt['resolved_inputs'])
    if metadata['configured_demand'] != demand:
        raise ValueError('Translation timing demand differs from the resolved inputs')
    if metadata['expected_component_counts'] != {
        'subscriber': expected, **{f'publisher.{vm_id}': expected for vm_id in publishers}
    }:
        raise ValueError('Translation timing counts differ from the configured prefix')
    components = []
    observed_images = {(image['role'], image['vm_id']): image
                       for image in receipt['observed_images']}
    for binding in sorted(metadata['components'].values(),
                          key=lambda item: (item['role'] != 'subscriber', item['vm_id'])):
        role = ('subscriber.cri' if binding['role'] == 'subscriber'
                else f"publisher.{binding['vm_id']}.stdout")
        if binding['artifact'] != receipt['artifacts'][role]['path']:
            raise ValueError('Translation timing source differs from its artifact binding')
        if binding['image'] != observed_images.get((binding['role'], binding['vm_id'])):
            raise ValueError('Translation timing image differs from the observed image binding')
        components.append({key: binding[key] for key in
                           ('role', 'vm_id', 'container_id', 'image', 'artifact')})
        components[-1].update(format=binding['native_format'], raw=read(role))
    samples, replayed, _optional = mqtt.extract_measurements(
        components, metadata['expected_component_counts'],
        configured_demand=demand, procedure_id='text_translation')
    if samples != read('samples.csv') or replayed != metadata:
        raise ValueError('Translation marginal timing replay differs')
    return {'counts': counts, 'metrics': metrics, 'outputs': outputs,
            'marginal_records_complete': metadata['marginal_records_complete']}


RUNTIME = BenchmarkRuntime('text_translation', preflight, run_benchmark, finalize_result)
