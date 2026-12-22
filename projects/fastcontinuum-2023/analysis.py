"""Offline FAST catalog and marginal analysis; never launches a benchmark."""
# Exact numeric types intentionally exclude JSON/Python booleans from measurements.
# pylint: disable=unidiomatic-typecheck

import argparse
import csv
from dataclasses import asdict
import hashlib
import importlib.util
import io
import json
import math
from ipaddress import IPv4Address
from pathlib import Path
import re
import statistics
from urllib.parse import urlsplit
from uuid import UUID

import yaml

from application.image_classification.src import knative_protocol as http_protocol
from input.configuration.resolved_lock import load_lock, replay_lock
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.execution import docker_image_matches, owned_docker_container_matches
from modules.benchmarks.image_classification.measurements import extract
from modules.benchmarks.image_classification import (
    local_measurements, local_runtime, paired_runtime, resources, runtime,
)
from modules.benchmarks.knative_image_classification import contract as http_contract
from modules.benchmarks.knative_image_classification import measurements as http_measurements
from modules.benchmarks.result_bundle import load_result_bundle


POLICY = "equal-weight component means; equal-weight run means; population std ddof=0"
METRICS = {"service_ms": "service", "queue_ms": "queue_wait",
           "rtt_ms": "source_stamp_reply", "one_way_ms": "one_way",
           "preparation_ms": "preparation", "payload_bytes": "payload"}
HTTP_METRICS = {'http_round_trip_ms', 'service_ms', 'endpoint_achieved_hz_mean',
                'controller_group_achieved_hz'}
LOCAL_METRICS = {'local_processing_ms':'processing_ns', 'local_latency_ms':'latency_ns'}


_INPUT_SPEC = importlib.util.spec_from_file_location(
    'fast_inputs', Path(__file__).with_name('inputs.py'))
_INPUTS = importlib.util.module_from_spec(_INPUT_SPEC)
_INPUT_SPEC.loader.exec_module(_INPUTS)


def experiment_bytes(identity):
    """Use the same canonical input for operator exports and lock verification."""
    if identity.startswith(('r01-f06-', 'r01-f07-')):
        return _INPUTS.render(identity)
    path = Path(__file__).with_name(identity + '.yaml')
    if identity.startswith('r02-f06-'):
        path = path.parents[1] / 'ccgrid-2023' / path.name
    return path.read_bytes()


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON key: {key}")
        value[key] = item
    return value


def read_json(raw):
    """Reject duplicate keys and nonfinite constants before trusting a receipt."""
    def reject(value):
        raise ValueError(f"Nonfinite JSON constant: {value}")
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=reject)


def digest(raw):
    """Return the raw hexadecimal SHA-256 convention used by producer receipts."""
    return hashlib.sha256(raw).hexdigest()


def catalog():
    """Load the checked-in source catalog, which confers no runtime authority."""
    return read_json(Path(__file__).with_name("cases.json").read_bytes())


def _number(value, *, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
        or value < 0 or (positive and value == 0)):
        raise ValueError("Expected finite nonnegative number (positive where required)")
    return value


def summarize(values, *, worker=False):
    """Historical marginal trim; worker values round ns to ms before sorting."""
    values = [_number(value) for value in values]
    ordered = sorted(round(value / 1e6, 4) if worker else value for value in values)
    retained = ordered[len(ordered) * 5 // 100:len(ordered) * 90 // 100]
    if not retained:
        raise ValueError("Incomplete series: empty historical trim")
    return {"raw_count": len(values), "retained_count": len(retained),
            "mean": statistics.mean(retained), "std_ddof0": statistics.pstdev(retained)}


def historical_residual(one_way_ms, service_ms, rtt_ms, preparation_ms):
    """Retain the old integer residuals without mislabelling a direct queue."""
    arrival, service, reply, preparation = map(
        _number, (one_way_ms, service_ms, rtt_ms, preparation_ms))
    reverse = reply - preparation - service - arrival
    return {"derived_queue_residual_ms": int(arrival - reverse),
            "derived_communication_residual_ms": int(2 * reverse),
            "qualification": "historical-derived unpaired independent minima; may be negative"}


def load_percent(service_ms, processes, frequency, publishers):
    """Demand / wall-service capacity estimate; neither CPU use nor achieved rate."""
    service_ms = _number(service_ms, positive=True)
    if (type(processes) is not int or processes < 1
        or type(publishers) is not int or publishers < 1):
        raise ValueError("Process and publisher counts must be positive integers")
    return 100 * _number(frequency, positive=True) * publishers / (
        1000 / service_ms * processes)


def aggregate_runs(runs, expected):
    """Run identities, not endpoint samples, define independent repetitions."""
    if type(expected) is not int or expected < 1 or len(runs) != expected:
        raise ValueError("Incomplete repetition group")
    identities = [identity for identity, _ in runs]
    if any(not isinstance(identity, str) or not identity for identity in identities):
        raise ValueError("Missing run identity")
    if len(set(identities)) != len(identities):
        raise ValueError("Duplicate run identity")
    values = [_number(value) for _, value in runs]
    return {"runs": expected, "mean": statistics.mean(values),
            "std_ddof0": statistics.pstdev(values)}


def read_measurements(directory):
    """Re-extract exact native bytes after the existing portable loader verifies them."""
    directory = Path(directory)
    result = load_result_bundle(directory)
    if not result["acceptance"]["passed"]:
        raise ValueError("Failed or incomplete result bundle")
    if result["deployment_teardown"]["status"] != "succeeded":
        raise ValueError("Deployment teardown is incomplete")
    artifacts = result["artifacts"]

    def artifact(role):
        return (directory / artifacts[role]["path"]).read_bytes()

    metadata = read_json(artifact("measurement.json"))
    components = []
    images = {(image["role"], image["vm_id"]): image for image in result["observed_images"]}
    for name, binding in metadata["components"].items():
        image = images[(binding["role"], binding["vm_id"])]
        if binding["image"] != image or binding["component"] != name:
            raise ValueError("Measurement native image binding differs")
        path = binding["artifact"]
        if path not in {record["path"] for record in artifacts.values()}:
            raise ValueError("Measurement native artifact is outside the result")
        components.append({key: binding[key] for key in
                           ("role", "vm_id", "container_id", "image", "artifact")})
        components[-1].update(raw=(directory / path).read_bytes(), format=binding["native_format"])
    if set(images) != {(c["role"], c["vm_id"]) for c in components}:
        raise ValueError("Native components do not cover observed images")
    stored_samples = artifact('samples.csv')
    stored_rows = list(csv.DictReader(io.StringIO(stored_samples.decode('utf-8'))))
    order = dict.fromkeys(row['component'] for row in stored_rows)
    indexed = dict(zip(metadata['components'], components))
    if set(order) - indexed.keys():
        raise ValueError('CSV component is outside the native bindings')
    # JSON object sorting cannot recover CSV block order; preserve the recorded order,
    # then verify every row against the exact native streams again.
    components = [indexed.pop(name) for name in order] + list(indexed.values())
    samples, regenerated, _ = extract(
        components, metadata["expected_component_counts"],
        configured_demand=metadata["configured_demand"])
    if regenerated != metadata or samples != stored_samples:
        raise ValueError("Parsed measurements differ from exact native re-extraction")
    return result, metadata, stored_rows


def _read_http_publisher(participant, *, result, fixture, images, placements, host, artifact):
    """Bind one raw stream to its exact native publisher, command and configured limits."""
    vm_id, cid = participant['vm_id'], participant['container_id']
    if (type(vm_id) is not int or not isinstance(cid, str)
        or re.fullmatch(r'[0-9a-f]{64}', cid) is None):
        raise ValueError('Invalid native HTTP participant identity')
    image, placement = images[vm_id], placements[vm_id]
    publisher = placement['guest_name']
    if participant['publisher_id'] != publisher:
        raise ValueError('HTTP participant differs from its placement')
    options, token = result['resolved_inputs'], UUID(result['run_id']).hex
    created = read_json(artifact(f'publisher-{vm_id}.created.json'))
    final = read_json(artifact(f'publisher-{vm_id}.final.json'))
    command = created['Config']['Cmd']
    if not isinstance(command, list) or len(command) != 12:
        raise ValueError('Native HTTP command has unexpected operands')
    route = command[1]
    url = urlsplit(route)
    # Preserve every explicit ingress operand; no route or port fallback.
    # pylint: disable-next=too-many-boolean-expressions
    if (url.scheme != 'http' or str(IPv4Address(url.hostname)) != url.hostname
        or url.netloc != f'{url.hostname}:31080' or url.path != '/classify'
        or url.query or url.fragment):
        raise ValueError('Native HTTP route differs from the selected ingress form')
    expected = ['--route', route, '--host-header', host, '--run-id', token,
                '--publisher-id', publisher, '--count', str(options['count']),
                '--frequency-hz', str(options['frequency_hz'])]
    allocation = resources.allocations(options)['publisher']
    for record in (created, final):
        if (not owned_docker_container_matches(record, cid, f'knative-publisher-{token}-{vm_id}',
                http_contract.labels(token), image['staged_ref'], image['observed_image_id'])
            or record['Config']['Cmd'] != expected
            or record['HostConfig']['NetworkMode'] != 'host'):
            raise ValueError('Native HTTP container identity or command differs')
        resources.docker_policy(record, allocation)
    state = final['State']
    # pylint: disable-next=too-many-boolean-expressions
    if (state['Running'] is not False or state['Status'] != 'exited'
        or type(state['ExitCode']) is not int or state['ExitCode'] != 0
        or state['OOMKilled'] is not False or artifact(f'publisher-{vm_id}.stderr')):
        raise ValueError('HTTP publisher lacks successful terminal state and empty stderr')
    measured = http_measurements.extract(artifact(f'publisher-{vm_id}.stdout'), fixture=fixture,
        run_id=token, publisher_id=publisher, count=options['count'],
        frequency_hz=options['frequency_hz'], route=route, host_header=host)
    return measured, route


def read_knative_measurements(directory):
    """Recompute native HTTP numerical observations; confer no whole-case qualification."""
    directory = Path(directory)
    result = load_result_bundle(directory)
    if (not result['acceptance']['passed'] or result['procedure_id'] != http_contract.PROCEDURE
        or result['deployment_teardown']['status'] != 'succeeded'):
        raise ValueError('Expected a complete, deleted Knative image result')
    fixture = http_protocol.load_fixture(
        Path(__file__).resolve().parents[2]
        / 'application/image_classification/src/assets/inputs.json')
    options = result['resolved_inputs']
    frequency = _number(options.get('frequency_hz'), positive=True)
    if (options.get('backend') != 'knative'
        or options.get('asset_manifest_sha256') != fixture.manifest_sha256
        or not .1 <= frequency <= 1000
        or type(options.get('count')) is not int or not 1 <= options['count'] <= 10000):
        raise ValueError('HTTP procedure, fixture or finite count differs')

    def artifact(role):
        if role not in result['artifacts'] or result['artifacts'][role]['size'] > 32 * 1024**2:
            raise ValueError(f'Missing or oversized HTTP artifact: {role}')
        return (directory / result['artifacts'][role]['path']).read_bytes()

    images = {image['vm_id']: image for image in result['observed_images']
              if image['role'] == 'publisher'}
    placements = {row['vm_id']: row for row in result['placements'] if row['role'] == 'publisher'}
    group = read_json(artifact('publishers.json'))
    participants = group['participants']
    ids = [row['vm_id'] for row in participants]
    # Every source of publisher identity must cover the same exact group.
    # pylint: disable-next=too-many-boolean-expressions
    if (not images or set(images) != set(placements) or len(set(ids)) != len(ids)
        or any(type(vm_id) is not int for vm_id in ids) or set(ids) != set(images)
        or len({row['guest_name'] for row in placements.values()}) != len(images)
        or len({row['container_id'] for row in participants}) != len(images)):
        raise ValueError('HTTP publisher image, placement and participant coverage differs')
    window = 'before first start through last observed completion; includes RPCs'
    if (group['controller_window'] != window
        or group['start_policy'] != 'all prepared, then sequential controller-issued starts'):
        raise ValueError('HTTP controller interval semantics differ')
    service = read_json(artifact('service.final.json'))
    token = UUID(result['run_id']).hex
    metadata = service['metadata']
    if (metadata['name'] != http_contract.SERVICE or metadata['namespace'] != 'continuum-' + token
        or any(metadata['labels'].get(key) != value
               for key, value in http_contract.labels(token).items())):
        raise ValueError('HTTP Service ownership differs from the invocation')
    host = http_contract.route_host(service['status']['url'])
    parsed = {row['vm_id']: _read_http_publisher(row, result=result, fixture=fixture,
        images=images, placements=placements, host=host, artifact=artifact) for row in participants}
    if len({route for _measurement, route in parsed.values()}) != 1:
        raise ValueError('HTTP publishers selected different ingress routes')
    measured = {key: value[0] for key, value in parsed.items()}
    elapsed = group['controller_elapsed_ns']
    counts, metrics = http_measurements.combine(measured, endpoint_ids=tuple(sorted(images)),
                                                count=options['count'],
                                                controller_elapsed_ns=elapsed)
    observed = {'publishers': {str(key): value for key, value in measured.items()},
                'controller_elapsed_ns': elapsed}
    stored = read_json(artifact('measurements.json'))
    if (json.dumps(stored, sort_keys=True) != json.dumps(observed, sort_keys=True)
        or result['counts'] != counts
        or result['metrics'] != metrics):
        raise ValueError('Stored HTTP measurements, counts or metrics differ from native streams')
    return result, observed


def metric_values(metadata, rows, metric, *, clock_evidence=None):
    """Independent component means, with availability evaluated per metric."""
    if metric not in METRICS:
        raise ValueError(f"Unknown metric: {metric}")
    if metric == "one_way_ms" and not clock_evidence:
        raise ValueError("One-way data require bound cross-host clock evidence")
    label = METRICS[metric]
    names = [name for name in metadata["series"] if name.endswith("." + label)]
    if not names or any(not metadata["series"][name]["complete"] for name in names):
        raise ValueError(f"Metric incomplete: {metric}")
    values = []
    for name in names:
        component = name[:-(len(label) + 1)]
        selected = [row for row in rows if row["component"] == component
                    and row["metric"] == label
                    and row["retained_by_historical_trim"] == "True"]
        if not selected:
            raise ValueError(f"Metric incomplete: {name}")
        key = "historical_value" if label in {"service", "one_way"} else "raw_value"
        mean = statistics.mean(_number(float(row[key])) for row in selected)
        if label not in {"service", "one_way", "payload"}:
            mean /= 1e6
        values.append(mean)
    return values


def _contained(root, relative):
    path = Path(relative)
    if (not isinstance(relative, str) or path.is_absolute() or ".." in path.parts
        or not path.parts or path.as_posix() != relative):
        raise ValueError("Selected path must be relative and contained")
    current = Path(root).absolute()
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Selected path symlinks are forbidden")
    return current


def _pinned_bytes(root, reference, *, max_bytes=None):
    current = _contained(root, reference["path"])
    if not current.is_file():
        raise ValueError("Receipt is not a regular file")
    with current.open("rb") as stream:
        raw = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError("Selected receipt exceeds its byte bound")
    if digest(raw) != reference["sha256"]:
        raise ValueError("Receipt SHA-256 differs")
    return raw


def pinned_json(root, reference):
    """A selection pins every external receipt; paths must be regular, never links."""
    return read_json(_pinned_bytes(root, reference))


def _input_file(files, name):
    record = files[name]
    if (set(record) != {"sha256", "size", "mode"} or record["mode"] != "0644"
        or type(record["size"]) is not int or record["size"] < 1
        or not isinstance(record["sha256"], str) or len(record["sha256"]) != 64
        or set(record["sha256"]) - set("0123456789abcdef")):
        raise ValueError("Invalid producer input file fingerprint")
    return {"sha256": record["sha256"], "size": record["size"]}


def _producer_inputs(root, reference, expected, observed, role, *, program_path=None):
    """Admit the copied raw manifest for flower inputs or preserve explicit historical identity."""
    files = expected["files"]
    if "input_set" not in expected:
        if (observed.get("input_set", "historical-unversioned") != "historical-unversioned"
            or "asset_manifest_sha256" in expected or "asset_manifest_sha256" in observed
            or "asset_manifest" in reference):
            raise ValueError("Contradictory historical producer input identity")
        identity, manifest_sha = "historical-imagenet60-unversioned", None
        required = ({f"src/images/ILSVRC2012_val_{i:08d}.JPEG" for i in range(1, 61)}
                    if role == "publisher" else {"src/model.tflite", "src/labels.txt"})
        if not required <= set(files):
            raise ValueError("Producer model/data/source inventory is incomplete")
        if role == "publisher" and {
            name for name in files if name.startswith("src/images/")
        } != required:
            raise ValueError("Historical producer photo inventory differs")
    else:
        assets = Path(__file__).resolve().parents[2] / "application/image_classification/src/assets"
        policy_raw = (assets / "inputs.json").read_bytes()
        policy = read_json(policy_raw)
        identity, manifest_sha = policy["input_set"], digest(policy_raw)
        if (identity != "tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1"
            or expected["input_set"] != identity or observed.get("input_set") != identity
            or expected.get("asset_manifest_sha256") != manifest_sha
            or observed.get("asset_manifest_sha256") != manifest_sha):
            raise ValueError("Unknown or contradictory versioned producer input identity")
        raw = _pinned_bytes(root, reference["asset_manifest"], max_bytes=len(policy_raw))
        fingerprint = _input_file(files, "src/classification-inputs.json")
        if (raw != policy_raw or reference["asset_manifest"]["sha256"] != manifest_sha
            or fingerprint != {"sha256": manifest_sha, "size": len(raw)}):
            raise ValueError("Producer raw asset manifest differs")
        if role == "publisher":
            images = policy["photos"]["images"]
            required = {image["context_path"] for image in images}
            if (len(images) != 60 or len(required) != 60
                or {name for name in files if name.startswith("src/images/")} != required):
                raise ValueError("Producer flower photo inventory differs")
            for image in images:
                if _input_file(files, image["context_path"]) != {
                    "sha256": image["sha256"], "size": image["bytes"],
                }:
                    raise ValueError("Producer flower photo fingerprint differs")
            notice = (assets / "flower60.NOTICE.txt").read_bytes()
            if _input_file(files, "src/flower60.NOTICE.txt") != {
                "sha256": digest(notice), "size": len(notice),
            }:
                raise ValueError("Producer flower notice differs")
        else:
            required = {"src/model.tflite", "src/labels.txt"}
            for source in policy["model_labels"]["sources"]:
                name = "model.tflite" if source["kind"] == "model" else "labels.txt"
                if _input_file(files, "src/" + name) != {
                    "sha256": source["member_sha256"], "size": source["bytes"],
                }:
                    raise ValueError("Producer model/label fingerprint differs")
    return {"input_set": identity, "asset_manifest_sha256": manifest_sha,
            "data": {name: _input_file(files, name) for name in sorted(required)},
            "program": _input_file(files, program_path or f"src/{role}.py"),
            "notice": _input_file(files, "src/flower60.NOTICE.txt")
            if role == "publisher" and manifest_sha is not None else None}


def _combined_producer_inputs(root, reference, expected, observed):
    """Require the versioned photo/model union and both packaged notice families."""
    if 'input_set' not in expected:
        raise ValueError('Combined producers require versioned licensed inputs')
    assets = Path(__file__).resolve().parents[2] / 'application/image_classification/src/assets'
    policy = read_json((assets / 'inputs.json').read_bytes())
    notice_files = policy['model_labels']['notice_binding']['files']
    required = {'src/combined.py', 'src/model.tflite', 'src/labels.txt',
                'src/flower60.NOTICE.txt',
                *('src/notices/' + notice['path'] for notice in notice_files)}
    if not required <= set(expected['files']):
        raise ValueError('Combined program, model or notice inventory is incomplete')
    photos = _producer_inputs(root, reference, expected, observed, 'publisher',
                              program_path='src/combined.py')
    model = _producer_inputs(root, reference, expected, observed, 'subscriber',
                             program_path='src/combined.py')
    notices = {'src/flower60.NOTICE.txt': photos['notice']}
    for notice in notice_files:
        name = 'src/notices/' + notice['path']
        raw = (assets / notice['path']).read_bytes()
        pin = {'sha256': notice['sha256'], 'size': notice['bytes']}
        if ({'sha256': digest(raw), 'size': len(raw)} != pin
            or _input_file(expected['files'], name) != pin):
            raise ValueError('Combined model/label notice fingerprint differs')
        notices[name] = pin
    return {'input_set': photos['input_set'],
            'asset_manifest_sha256': photos['asset_manifest_sha256'],
            'data': {**photos['data'], **model['data']},
            'program': photos['program'], 'notices': notices}


def producer_binding(root, references, observed_images):
    """Bind fixed workload recipes; backend queue/pause images retain separate qualification."""
    # Receipt admission is one conjunctive identity check, not fallback alternatives.
    # pylint: disable=too-many-boolean-expressions
    roles = {image['role'] for image in observed_images}
    http = 'function' in roles
    combined = roles == {'combined'}
    allowed = ({'combined'} if combined else
               {'function', 'publisher', 'queue-proxy', 'pause'} if http else
               {'publisher', 'subscriber'})
    if not roles <= allowed:
        raise ValueError('Unknown or mixed classification producer families')
    if combined and len(observed_images) != 1:
        raise ValueError('Combined producer requires exactly one native image')
    workload_roles = {'function', 'publisher'} if http else allowed
    images = [image for image in observed_images if image['role'] in workload_roles]
    if (set(references) != {image['role'] for image in images}
        or http and set(references) != workload_roles):
        raise ValueError("Missing producer source/model/data receipt")
    inputs = {}
    for role, reference in references.items():
        if role not in workload_roles:
            raise ValueError("Unsupported classification producer role")
        build_role = 'http_publisher' if http and role == 'publisher' else role
        expected = pinned_json(root, reference["expected"])
        observed = pinned_json(root, reference["observed"])
        if (expected["kind"] != "ContinuumClassificationBuildInputs"
            or observed["kind"] != "ContinuumClassificationBuildObservation"
            or expected["schema_version"] != 1 or observed["schema_version"] != 1
            or type(expected["schema_version"]) is not int
            or type(observed["schema_version"]) is not int
            or expected["role"] != build_role or observed["role"] != build_role
            or expected["platform"] != "linux/amd64"
            or observed["status"] != "observed"
            or observed["expected_sha256"] != reference["expected"]["sha256"]
            or expected["producer_git"]["revision"] != reference["producer_revision"]
            or expected["files"] != reference["files"]):
            raise ValueError("Producer source/model/data receipt differs")
        if combined:
            inputs[role] = _combined_producer_inputs(root, reference, expected, observed)
        elif http:
            prefix = 'src/application/image_classification/src/'
            program = prefix + ('knative_function.py' if role == 'function'
                                 else 'knative_publisher.py')
            protocol = prefix + 'knative_protocol.py'
            if ('input_set' not in expected or program not in expected['files']
                or protocol not in expected['files']):
                raise ValueError('HTTP producers require versioned inputs and packaged sources')
            asset_role = 'subscriber' if role == 'function' else 'publisher'
            inputs[role] = _producer_inputs(root, reference, expected, observed, asset_role,
                                             program_path=program)
            inputs[role]['protocol'] = _input_file(expected['files'], protocol)
        else:
            inputs[role] = _producer_inputs(root, reference, expected, observed, role)
        for image in (image for image in images if image["role"] == role):
            if any(observed["image"][key] != image[key]
                   for key in ("manifest_digest", "config_digest")):
                raise ValueError("Producer image differs from observed leaf/config")
    generations = {(value["input_set"], value["asset_manifest_sha256"]) for value in inputs.values()}
    if len(generations) != 1:
        raise ValueError("incompatible_workload_input_cohort: producer generations differ")
    identity, manifest_sha = next(iter(generations))
    return {"input_set": identity, "asset_manifest_sha256": manifest_sha,
            "producers": inputs}


def workload_data(identity):
    """Compare admitted photo/model fingerprints while retaining family provenance elsewhere."""
    producers = identity['producers']
    if set(producers) == {'combined'}:
        data = producers['combined']['data']
    elif set(producers) == {'publisher', 'subscriber'}:
        data = {**producers['publisher']['data'], **producers['subscriber']['data']}
    else:
        raise ValueError('Endpoint scaling producer family differs')
    return {'input_set': identity['input_set'],
            'asset_manifest_sha256': identity['asset_manifest_sha256'], 'data': data}


def _case_lock(directory, result):
    """Replay the same bytes whose digest is bound to the selected run."""
    if 'experiment.lock' not in result['artifacts']:
        raise ValueError('Selected case requires its experiment lock')
    path = _contained(directory, result['artifacts']['experiment.lock']['path'])
    raw = path.read_bytes()
    if 'sha256:' + digest(raw) != result['lock_sha256']:
        raise ValueError('Case lock SHA-256 differs')
    return replay_lock(decode_json(raw.decode('utf-8')), label=str(path))


def _local_case_settings(directory, result, case, selected):
    """Replay declared local policy and each literal source setting without physical promotion."""
    # Keep the complete fixed ownership/policy predicates visible, as in the native executor.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    if _uses_configured_lock(case):
        experiment, plan = _configured_case_lock(directory, result, case, None)
    else:
        experiment, plan = _case_lock(directory, result)
    run, provider = experiment.run, experiment.provider
    if (run.targets != ('infrastructure', 'software', 'benchmark')
        or run.prepare_for_resume or run.required_prior_phase is not None
        or provider.descriptor.name != 'qemu' or provider.config.get('delete_on_exit') is not True):
        raise ValueError('Local case requires a fresh complete deleted QEMU deployment')
    _, vm_id, declarations, options = local_runtime.planned_scope(experiment, plan)
    vm, = experiment.infrastructure.resources
    network = experiment.infrastructure.network
    allocation = resources.paired_allocations(options)['publisher']
    policy = {'vm_cores':vm.spec.cores, 'vm_memory_gib':vm.spec.memory_gb,
        'vm_cpu_quota':vm.spec.cpu_quota, 'cpu_pin':provider.config['cpu_pin'],
        'application_cpu_millicores':allocation['cpu_millicores'],
        'application_memory_bytes':allocation['memory_bytes'],
        'guest_release':provider.config.get('guest_release', '20.04'),
        'network_emulation':network.emulation, 'wireless_preset':network.wireless_preset,
        'netperf':provider.config.get('netperf', True), 'frequency_hz':options['frequency'],
        'duration_seconds':options['duration']}
    if canonical_json(selected) != canonical_json(policy) or network.overrides:
        raise ValueError('Local declared policy differs from the closed lock')
    source = case['source_declarations']['infrastructure']
    if (source.get('provider','qemu') != 'qemu'
        or int(source.get('endpoint_nodes','1')) != 1
        or any(int(source.get(name,'0')) for name in ('cloud_nodes','edge_nodes'))):
        raise ValueError('Local source topology differs')
    for name, key, convert in (
        ('endpoint_cores','vm_cores',int), ('endpoint_memory','vm_memory_gib',float),
        ('endpoint_quota','vm_cpu_quota',float),
        ('cpu_pin','cpu_pin',{'True':True,'False':False}.__getitem__),
        ('network_emulation','network_emulation',{'True':True,'False':False}.__getitem__),
        ('netperf','netperf',{'True':True,'False':False}.__getitem__),
        ('wireless_network_preset','wireless_preset',str),
    ):
        if name in source and policy[key] != convert(source[name]):
            raise ValueError('Local source policy differs: ' + name)
    if (case['target']['workers'] != 0 or case['target']['publishers'] != 1
        or options['frequency'] != case['target']['frequency_hz']):
        raise ValueError('Local source topology/frequency differs')
    image, = result['observed_images']
    declared = declarations['combined']
    if (image['role'] != 'combined' or image['vm_id'] != vm_id
        or image['source_ref'] != declared.source_ref
        or image['manifest_digest'] != declared.source_digest
        or image['config_digest'] != declared.expected_config_digest
        or result['resolved_inputs'] != options):
        raise ValueError('Local native image/settings differ from the closed lock')
    def artifact(role):
        return read_json(_contained(directory, result['artifacts'][role]['path']).read_bytes())
    native_image, = artifact('combined.image.json')
    if (not docker_image_matches(native_image, image['staged_ref'], image['manifest_digest'],
                                 image['config_digest'])
        or native_image['Id'] != image['observed_image_id']
        or native_image.get('Config',{}).get('Volumes')):
        raise ValueError('Local native image inspection differs')
    final = artifact('combined.inspect.json')
    token = UUID(result['run_id']).hex
    environment = {'CPU_THREADS':str(max(1,int(options['application_endpoint_cpu']))),
                   'FREQUENCY':str(options['frequency']), 'DURATION':str(options['duration'])}
    labels = {'continuum.io/run':token, 'continuum.io/benchmark':'image-classification',
              'continuum.io/vm-id':str(vm_id), 'continuum.io/role':'combined'}
    for record in (artifact('combined.created.json'), final):
        if not owned_docker_container_matches(record, final['Id'],
            f'classification-local-{token}-{vm_id}',labels,image['staged_ref'],
            image['observed_image_id']):
            raise ValueError('Local native container ownership differs')
        resources.docker_policy(record, allocation)
        host, config = record['HostConfig'], record['Config']
        pairs = [value.partition('=') for value in config['Env']]
        if (host['NetworkMode'] != 'none' or host['RestartPolicy']['Name'] != 'no'
            or host['Privileged'] is not False or host['Binds'] not in (None, [])
            or record['Mounts'] or config['Tty'] is not False
            or type(record['RestartCount']) is not int or record['RestartCount'] != 0
            or config.get('Entrypoint') not in (None, [])
            or config.get('Cmd') != ['python3','-u','combined.py']
            or config.get('WorkingDir') != '/function'
            or len({key for key, _equal, _value in pairs}) != len(pairs)
            or any(not equal for _key, equal, _value in pairs)
            or not environment.items() <= dict((key,value) for key,_equal,value in pairs).items()):
            raise ValueError('Local native command/environment/execution policy differs')
    state = final['State']
    if (state['Status'] != 'exited' or state['Running'] is not False
        or type(state['ExitCode']) is not int or state['ExitCode'] != 0
        or state['OOMKilled'] is not False or state['Error']):
        raise ValueError('Local native terminal state differs')


def _local_observations(metadata, rows, metrics, inputs):
    series = {name:summarize([int(row[column]) for row in rows],worker=True)
              for name,column in LOCAL_METRICS.items()}
    return {'metrics':{name:series[name]['mean'] for name in metrics}, 'unavailable':{},
            'series':{'combined':series}, 'input_identity':inputs,
            'recorder_windows':{'combined':{'clock':'time.time_ns','scope':'same_guest_processes',
                'first_generated_ns':metadata['records'][0]['generated_ns'],
                'last_completed_ns':metadata['records'][-1]['completed_ns']}},
            'limitations':[metadata['limits'], 'Configured policy replay; whole-case physical '
                           'qualification remains held. Local metrics form a separate family.']}


def _http_case_settings(directory, result, case):
    """Replay exact configured study inputs; native effective policy remains a held gate."""
    path = _contained(directory, result['artifacts']['experiment.lock']['path'])
    if 'sha256:' + digest(path.read_bytes()) != result['lock_sha256']:
        raise ValueError('HTTP case lock SHA-256 differs')
    experiment, plan = load_lock(path)
    run, provider = experiment.run, experiment.provider
    if (run.targets != ('infrastructure', 'software', 'benchmark')
        or run.prepare_for_resume or run.required_prior_phase is not None):
        raise ValueError('HTTP case requires a fresh complete deleted QEMU deployment')
    if (provider.descriptor.name != 'qemu'
        or provider.config.get('guest_release') != '22.04'
        or provider.config.get('netperf') is not True
        or provider.config.get('delete_on_exit') is not True):
        raise ValueError('HTTP case requires a fresh complete deleted QEMU deployment')
    network = experiment.infrastructure.network
    if (not network.emulation or network.wireless_preset != '4g'
        or network.overrides or network.endpoint_pairs):
        raise ValueError('HTTP case selected network differs')
    scope = http_contract.planned_scope(experiment, plan)
    target = case['target']
    expected = {scope.controller_id: (target['controller_vcpus'],
                                     target['controller_memory_gib'], 1)}
    if len(scope.worker_ids) != 1 or len(scope.endpoint_ids) != target['publishers']:
        raise ValueError('HTTP case selected topology differs')
    expected.update({vm_id: (target['worker_vcpus'], target['worker_memory_gib'], 1)
                     for vm_id in scope.worker_ids})
    expected.update({vm_id: (target['endpoint_vcpus'], target['endpoint_memory_gib'],
                             target['endpoint_vm_cpu_quota']) for vm_id in scope.endpoint_ids})
    actual = {vm.vm_id: (vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota)
              for vm in experiment.infrastructure.resources}
    if actual != expected:
        raise ValueError('HTTP case selected VM budget differs')
    options = experiment.benchmark.config
    required = {'count': 150, 'frequency_hz': 5, 'threads': 1, 'min_scale': 1, 'max_scale': 5,
                'application_worker_cpu': target['function_cpu'],
                'application_worker_memory': target['function_memory_gib'],
                'application_endpoint_cpu': target['publisher_cpu'],
                'application_endpoint_memory': target['publisher_memory_gib']}
    if any(options.get(key) != value for key, value in required.items()):
        raise ValueError('HTTP case selected request, scaling or allocation settings differ')
    numeric = {key: value for key, value in options.items() if key != 'image_pins'}
    if any(type(result['resolved_inputs'].get(key)) not in (int, float)
           or result['resolved_inputs'][key] != value for key, value in numeric.items()):
        raise ValueError('HTTP result settings differ from the replayed study lock')
    phase, = (row for row in plan.phases if row.phase == 'benchmark')
    declarations = {image.role: image for image in phase.images}
    for role, ids in (('function', set(scope.worker_ids)), ('publisher', set(scope.endpoint_ids))):
        for field in ('observed_images', 'placements'):
            if {row['vm_id'] for row in result[field] if row['role'] == role} != ids:
                raise ValueError('HTTP result workload VM roles differ from its lock')
        declaration = declarations[role]
        for image in (row for row in result['observed_images'] if row['role'] == role):
            if (image['source_ref'] != declaration.source_ref
                or image['manifest_digest'] != declaration.source_manifest_digest
                or image['config_digest'] != declaration.expected_config_digest
                or image['vm_id'] not in declaration.target_vm_ids):
                raise ValueError('HTTP workload image differs from its replayed lock declaration')


def _http_observations(metadata, metrics, inputs):
    """Trim raw local intervals per endpoint; never pool endpoint and controller windows."""
    if set(metrics) - HTTP_METRICS:
        raise ValueError('Unknown HTTP metric family')
    publishers = metadata['publishers']
    series, windows, values = {}, {}, {}
    for vm_id, measured in publishers.items():
        series[vm_id] = {}
        for metric, field in (('http_round_trip_ms', 'round_trip_ns'),
                              ('service_ms', 'service_duration_ns')):
            summary = summarize(measured[field])
            # Keep full precision until after rank trimming; these are raw nanoseconds.
            series[vm_id][metric] = {**summary, 'mean': summary['mean'] / 1e6,
                                    'std_ddof0': summary['std_ddof0'] / 1e6}
        windows[vm_id] = {key: measured[key] for key in ('elapsed_ns', 'achieved_rate_hz')}
    for metric in metrics:
        if metric == 'endpoint_achieved_hz_mean':
            values[metric] = statistics.mean(row['achieved_rate_hz']
                                             for row in publishers.values())
        elif metric == 'controller_group_achieved_hz':
            values[metric] = sum(row['matched'] for row in publishers.values()) * 1e9 / (
                metadata['controller_elapsed_ns'])
        else:
            values[metric] = statistics.mean(row[metric]['mean'] for row in series.values())
    windows['controller_group'] = {'elapsed_ns': metadata['controller_elapsed_ns'],
        'semantics': 'before first start through last observed completion; includes RPCs'}
    return {'metrics': values, 'unavailable': {}, 'series': series, 'input_identity': inputs,
            'recorder_windows': windows, 'limitations': [
                'Sequential controller-issued starts; endpoint and controller windows differ.',
                'One fresh deployment; between-run uncertainty unavailable.',
                'Numerical completeness does not qualify effective resources, links or backend.']}


def _endpoint_scaling(case):
    return (case.get('study'), case.get('figure')) in {('FAST', 5), ('CCGRID', 7)}


def _uses_configured_lock(case):
    return _endpoint_scaling(case) or (case.get('study'), case.get('figure')) in {
        ('FAST', 4), ('FAST', 6), ('CCGRID', 6)}


def _processes_match(protocol, options):
    processes = protocol.get('worker_processes')
    return type(processes) is int and processes == max(1, int(options['application_worker_cpu']))


def _configured_case_lock(directory, result, case, protocol):
    """Check the selected YAML policy, independently of physical qualification."""
    # pylint: disable=too-many-locals,too-many-boolean-expressions,protected-access
    scaling = _endpoint_scaling(case)
    local = case.get('backend') == 'local_combined'
    deployment = case['study'] == 'CCGRID' and case['figure'] == 6
    label = 'Endpoint scaling' if scaling else f"Figure {case['figure']}"
    identity = case['case'].replace('r02-f07-', 'r01-f05-')
    experiment, plan = _case_lock(directory, result)
    selected = yaml.safe_load(experiment_bytes(identity))
    run, provider = experiment.run, experiment.provider
    wanted = selected['infrastructure']['network']
    if (provider.descriptor.name != 'qemu'
        or any(provider.config.get(key) != value for key, value in {
            'guest_release': '22.04', 'delete_on_exit': True,
            'cpu_pin': scaling or (case['study'] == 'FAST' and case['figure'] == 6),
            'netperf': wanted['emulation'] and not (local or deployment)}.items())
        or run.targets != ('infrastructure', 'software', 'benchmark')
        or run.prepare_for_resume or run.required_prior_phase is not None
        or run.registry_refresh != selected['run']['registry_refresh']
        or experiment.benchmark is None or experiment.benchmark.id != identity
        or result['procedure_id'] != 'image_classification'):
        raise ValueError(f'{label} source requires its configured fresh Jammy QEMU case')
    target = selected['benchmark']['assign_to']['match']['cluster']
    storage = {'storage_read_mbps': 0, 'storage_write_mbps': 0}
    expected = [(cluster['id'] == target, cluster['tier'], {**storage, **vms['spec']})
                for cluster in selected['infrastructure']['clusters']
                for vms in [cluster['resources']['vms']]
                for _ in range(vms['count'])]
    actual = [(vm.vm_id in experiment.benchmark.assigned_vm_ids, vm.tier, asdict(vm.spec))
              for vm in experiment.infrastructure.resources]
    network = experiment.infrastructure.network
    options = {key: value for key, value in experiment.benchmark.config.items()
               if key != 'image_pins'}
    if (actual != expected or options != selected['benchmark']['config']
        or canonical_json(result['resolved_inputs']) != canonical_json(options)
        or network.emulation != wanted['emulation']
        or network.wireless_preset != wanted['wireless_preset']
        or dict(network.overrides) != wanted['overrides']
        or [asdict(pair) for pair in network.endpoint_pairs] != wanted.get('endpoint_pairs', [])):
        raise ValueError(f'{label} source VM, application or network policy differs')
    if local:
        return experiment, plan
    if network.endpoint_pairs:
        _, groups, declarations, _ = paired_runtime.planned_pairs(experiment, plan)
        processes = paired_runtime.worker_processes(options)
    else:
        _, _, groups, declarations, _ = runtime._planned_groups(experiment, plan)
        processes = max(1, int(options['application_worker_cpu']))
    if not scaling and (type(protocol.get('worker_processes')) is not int
                        or protocol['worker_processes'] != len(groups) * processes):
        raise ValueError(f'{label} configured interpreter count differs')
    images = result['observed_images']
    if (len(images) != sum(len(image.target_vm_ids) for image in declarations.values())
        or {image['role'] for image in images} != set(declarations)):
        raise ValueError(f'{label} native image roles/counts differ')
    for role, declared in declarations.items():
        observed = [image for image in images if image['role'] == role]
        if (len(observed) != len(declared.target_vm_ids)
            or {image['vm_id'] for image in observed} != set(declared.target_vm_ids)):
            raise ValueError(f'{label} native image participants differ')
        if any(image['source_ref'] != declared.source_ref
               or image['manifest_digest'] != declared.source_digest
               or image['config_digest'] != declared.expected_config_digest for image in observed):
            raise ValueError(f'{label} native image declaration differs')
    return experiment, plan


def _check_run_inputs(result, protocol, case):
    """Keep deployment-dependent registry paths and ports out of the three-run protocol."""
    for key in ('resolved_inputs', 'placements', 'observed_images'):
        selected = canonical_json(protocol[key])
        if canonical_json(result[key]) == selected:
            continue
        if key == 'observed_images' and (case.get('study'), case.get('figure')) == ('CCGRID', 6):
            fields = ('role', 'vm_id', 'manifest_digest', 'config_digest')
            images = [{field: image[field] for field in fields} for image in result[key]]
            if canonical_json(images) == selected:
                continue
        raise ValueError(f'Selected protocol differs: {key}')


def _run(root, selection, protocol, metrics, case):
    if case.get('backend') == 'knative' and set(metrics) - HTTP_METRICS:
        raise ValueError('Unknown HTTP metric family')
    local = case.get('backend') == 'local_combined'
    if local and set(metrics) - set(LOCAL_METRICS):
        raise ValueError('Unknown local metric family')
    # Every independent field must agree with source and native observation counts.
    # pylint: disable=too-many-boolean-expressions
    directory = _contained(root, selection["directory"])
    if digest((directory / "result.json").read_bytes()) != selection["result_sha256"]:
        raise ValueError("Selected result SHA-256 differs")
    http = case.get('backend') == 'knative'
    rows = ()
    if local:
        result, metadata, rows = local_measurements.read_measurements(directory)
    elif http:
        result, metadata = read_knative_measurements(directory)
    else:
        result, metadata, rows = read_measurements(directory)
    if result["run_id"] != selection["run_id"]:
        raise ValueError("Selected run identity differs")
    evidence = pinned_json(root, selection["evidence"])
    if (evidence["run_id"] != result["run_id"]
        or evidence["result_sha256"] != selection["result_sha256"]
        or evidence["lock_sha256"] != result["lock_sha256"]
        or canonical_json(evidence["protocol"]) != canonical_json(protocol)):
        raise ValueError("Case/protocol/run/lock evidence differs")
    _check_run_inputs(result, protocol, case)
    configured = _uses_configured_lock(case)
    if configured:
        placements = result["placements"]
        if (len({row["runtime_node"] for row in placements}) != len(placements)
            or any(row["runtime_node"] != row["guest_name"].replace("_", "")
                   for row in placements)):
            raise ValueError("Guest names must map to distinct matching runtime nodes")
    if local:
        _local_case_settings(directory, result, case, protocol['local_policy'])
        inputs = producer_binding(root,selection['producers'],result['observed_images'])
        return _local_observations(metadata,rows,metrics,inputs)
    if http:
        if protocol['selected_protocol'] != case['selected_protocol']:
            raise ValueError('Selected HTTP study protocol differs')
        _http_case_settings(directory, result, case)
        inputs = producer_binding(root, selection['producers'], result['observed_images'])
        return _http_observations(metadata, metrics, inputs)
    expected = metadata["expected_component_counts"]
    if canonical_json(expected) != canonical_json(protocol["expected_component_counts"]):
        raise ValueError("Count protocol differs")
    demand = metadata["configured_demand"]
    if not isinstance(demand, dict) or canonical_json(demand) != canonical_json(
            protocol["configured_demand"]):
        raise ValueError("Nominal demand protocol unavailable or differs")
    if (demand.get("kind") != "configured_nominal_demand_not_observed_offer_rate"
        or type(demand.get("publisher_count")) is not int):
        raise ValueError("Invalid nominal publisher demand")
    frequency = demand["frequency_hz_per_publisher"]
    duration = demand["duration_seconds"]
    publishers = [image for image in result["observed_images"] if image["role"] == "publisher"]
    workers = [image for image in result["observed_images"] if image["role"] == "subscriber"]
    if (type(frequency) is not int or frequency < 1
        or type(duration) is not int or duration < 1
        or demand["publisher_count"] != len(publishers)
        or frequency != case["target"]["frequency_hz"]
        or len(publishers) != case["target"]["publishers"]
        or len(workers) != case["target"]["workers"]
        or result["resolved_inputs"].get("frequency") != frequency
        or result["resolved_inputs"].get("duration") != duration):
        raise ValueError("Source case topology/frequency/duration differs")
    authenticated = None
    if configured:
        authenticated = _configured_case_lock(directory, result, case, protocol)
    elif 'experiment.lock' in result['artifacts']:
        authenticated = _case_lock(directory, result)
    if authenticated is not None and not configured:
        experiment, plan = authenticated
        options = experiment.benchmark.config
        field = 'application_worker_processes'
        if field in options or field in result['resolved_inputs']:
            _, pairs, _, _ = paired_runtime.planned_pairs(experiment, plan)
            if (field not in options or type(result['resolved_inputs'].get(field)) is not int
                or result['resolved_inputs'][field] != options[field]
                or type(protocol.get('worker_processes')) is not int
                or protocol['worker_processes'] != len(pairs) *
                    paired_runtime.worker_processes(options)):
                raise ValueError('Explicit paired worker process total differs from closed lock')
    elif authenticated is None and 'application_worker_processes' in result['resolved_inputs']:
        raise ValueError('Explicit paired worker processes require an authenticated closed lock')
    count = frequency * duration
    worker_counts = {'subscriber': count * len(publishers)}
    if len(workers) > 1:
        if len(publishers) % len(workers):
            raise ValueError('Publisher count does not form equal worker groups')
        per_worker = len(publishers) // len(workers)
        worker_ids = sorted(image['vm_id'] for image in workers)
        publisher_ids = sorted(image['vm_id'] for image in publishers)
        groups = read_json((directory / result['artifacts']['groups.json']['path']).read_bytes())
        exact_groups = [{'worker_vm_id': vm_id,
                         'publisher_vm_ids': publisher_ids[index * per_worker:(index + 1) * per_worker]}
                        for index, vm_id in enumerate(worker_ids)]
        if authenticated is None:
            raise ValueError('Grouped case requires its experiment lock')
        experiment, plan = authenticated
        paired = any(vm.tier == 'endpoint' and vm.vm_id in experiment.benchmark.assigned_vm_ids
                     for vm in experiment.infrastructure.resources)
        if paired:
            if groups.get('backend') != 'paired_endpoint_docker':
                raise ValueError('Paired native backend differs from the closed lock')
            _, pairs, declarations, _ = paired_runtime.planned_pairs(experiment, plan)
            if (sorted(worker for worker, _ in pairs) != worker_ids
                or sorted(publisher for _, publisher in pairs) != publisher_ids):
                raise ValueError('Paired native participants differ from the closed lock')
            for image in (*workers, *publishers):
                declared = declarations[image['role']]
                if (image['manifest_digest'] != declared.source_digest
                    or image['config_digest'] != declared.expected_config_digest):
                    raise ValueError('Paired native image differs from the closed lock')
            exact_groups = [{'worker_vm_id': worker, 'publisher_vm_ids': [publisher]}
                            for worker, publisher in pairs]
        elif groups.get('backend') is not None:
            raise ValueError('Cloud group backend differs from the closed lock')
        if (type(groups['schema_version']) is not int or groups['schema_version'] != 1
            or json.dumps(groups['groups'], sort_keys=True) !=
                json.dumps(exact_groups, sort_keys=True)
            or groups['start_policy'] !=
                'all brokers ready, then sequential publisher starts before any wait'):
            raise ValueError('Native worker group mapping differs from the selected topology')
        worker_counts = {f'subscriber.{vm_id}': count * per_worker for vm_id in worker_ids}
        if any(result['counts'].get(name + '.processed') != expected_count
               for name, expected_count in worker_counts.items()):
            raise ValueError('Native per-worker completion counts differ')
    exact_counts = {**worker_counts,
                    **{f"publisher.{image['vm_id']}": count for image in publishers}}
    if expected != exact_counts:
        raise ValueError("Native count expectations differ from nominal demand/duration")
    if (result["counts"].get("subscriber.processed") != count * len(publishers)
        or any(result["counts"].get(f"publisher.{image['vm_id']}.{direction}") != count
               for image in publishers for direction in ("sent", "received"))):
        raise ValueError("Functional completion counts differ")
    inputs = producer_binding(root, selection["producers"], result["observed_images"])
    values, unavailable = {}, {}
    for metric in metrics:
        try:
            # No current procedure receipt establishes appropriate cross-host clocks.
            # A new physical admission contract is required before accepting one-way data.
            if metric == "load_percent":
                if _endpoint_scaling(case) and not _processes_match(
                        protocol, result['resolved_inputs']):
                    raise ValueError('Endpoint scaling interpreter count differs from the lock')
                service = statistics.mean(metric_values(metadata, rows, "service_ms"))
                values[metric] = load_percent(
                    service, protocol["worker_processes"], demand["frequency_hz_per_publisher"],
                    demand["publisher_count"])
            else:
                values[metric] = statistics.mean(metric_values(metadata, rows, metric))
        except ValueError as exc:
            unavailable[metric] = str(exc)
    return {"metrics": values, "unavailable": unavailable, "series": metadata["series"],
            "input_identity": inputs,
            "recorder_windows": {name: binding["recorder_windows"]
                                 for name, binding in metadata["components"].items()
                                 if "recorder_windows" in binding},
            "limitations": metadata["limitations"]}


def analyze(selection, root, *, case_catalog=None):
    """Account for every case; never turn missing or unsupported data into zero."""
    case_catalog = catalog() if case_catalog is None else case_catalog
    known = {case["case"]: case for case in case_catalog["cases"]}
    if selection["schema_version"] != 1:
        raise ValueError("Unknown selection schema")
    if set(selection["cases"]) - set(known):
        raise ValueError("Unknown selected cases")
    report = {"schema_version": 1, "study": case_catalog["study"], "policy": POLICY,
              "catalog_sha256": digest(json.dumps(case_catalog, sort_keys=True).encode()),
              "cases": []}
    seen, cohorts = set(), {}
    for identity, case in known.items():
        record = {"case": identity, "figure": case["figure"], "status": "missing",
                  "reasons": ["case_not_selected"], "metrics": {}}
        family = ('local_combined' if case.get('backend') == 'local_combined' else
                  'http' if case.get('backend') == 'knative' else 'mqtt')
        record['measurement_family'] = family
        report["cases"].append(record)
        if identity not in selection["cases"]:
            continue
        chosen = selection["cases"][identity]
        record.update(status="incomplete", reasons=[])
        try:
            protocol = chosen["protocol"]
            canonical = json.dumps(protocol, sort_keys=True, separators=(",", ":")).encode()
            if digest(canonical) != chosen["protocol_sha256"]:
                raise ValueError("Protocol SHA-256 differs")
            if (protocol["case"] != identity
                or protocol["source_sha256"] != case["current_source_SHA256"]
                or protocol["decisions"] != case["required_decisions"]):
                raise ValueError("Case/source/explicit override policy differs")
            repetitions = chosen["repetitions"]
            if case.get('backend') == 'knative' and repetitions != 1:
                raise ValueError('HTTP study selects one fresh deployment per cell')
            if case.get("published_runs", repetitions) != repetitions:
                raise ValueError("Published repetition count differs")
            runs = chosen["runs"]
            aggregate_runs([(run["run_id"], 0) for run in runs], repetitions)
            ids = {run["run_id"] for run in runs}
            if ids & seen:
                raise ValueError("Duplicate run identity across cases")
            seen.update(ids)
            metrics = chosen["metrics"]
            allowed = (set(LOCAL_METRICS) if family == 'local_combined' else
                       HTTP_METRICS if family == 'http' else set(METRICS) | {'load_percent'})
            if (not metrics or len(set(metrics)) != len(metrics) or set(metrics) - allowed):
                raise ValueError("Unknown, missing or duplicate selected metrics")
            values = [(run["run_id"], _run(root, run, protocol, metrics, case)) for run in runs]
            if _endpoint_scaling(case):
                matched = family == 'local_combined' or _processes_match(
                    protocol, protocol['resolved_inputs'])
                record['configured_case_lock_replayed'] = matched
                if not matched:
                    record['reasons'].append('scaling_interpreter_count_differs')
            elif _uses_configured_lock(case):
                record['configured_case_lock_replayed'] = True
            record["selected_runs"] = [{key: run[key] for key in
                                        ("run_id", "directory", "result_sha256", "evidence")}
                                       for run in runs]
            record["protocol_sha256"] = chosen["protocol_sha256"]
            record['protocol'] = protocol
            record['run_metrics'] = {run_id: value['metrics'] for run_id, value in values}
            record["native_series"] = {run_id: value["series"] for run_id, value in values}
            record["recorder_windows"] = {run_id: value["recorder_windows"]
                                          for run_id, value in values}
            record['limitations'] = {run_id: value['limitations'] for run_id, value in values}
            record["input_identities"] = {run_id: value["input_identity"] for run_id, value in values}
            identities = {json.dumps(value["input_identity"], sort_keys=True, separators=(",", ":"))
                          for _run_id, value in values}
            for _run_id, value in values:
                key = json.dumps(value["input_identity"], sort_keys=True, separators=(",", ":"))
                cohorts.setdefault(family, {})[key] = value["input_identity"]
            if len(identities) != 1:
                raise ValueError("incompatible_workload_input_cohort: repetitions differ")
            record["input_identity"] = values[0][1]["input_identity"]
            record["unavailable_metrics"] = {
                metric: [run_id for run_id, value in values if metric in value["unavailable"]]
                for metric in metrics if any(metric in value["unavailable"] for _, value in values)}
            record["metric_unavailable_reasons"] = {
                run_id: value["unavailable"] for run_id, value in values if value["unavailable"]}
            record["metrics"] = {
                metric: aggregate_runs([(run_id, value["metrics"][metric])
                                        for run_id, value in values], repetitions)
                for metric in metrics if metric not in record["unavailable_metrics"]}
            if case.get('backend') == 'knative':
                record['between_run_variance'] = case['selected_protocol']['between_run_variance']
                for value in record['metrics'].values():
                    value['std_ddof0'] = None
            elif family == 'local_combined':
                record['between_run_variance'] = ('unavailable from one selected deployment'
                    if repetitions == 1 else 'population std across explicitly selected runs')
                if repetitions == 1:
                    for value in record['metrics'].values():
                        value['std_ddof0'] = None
            record["observations_complete"] = (not record["unavailable_metrics"]
                and record.get('configured_case_lock_replayed', True))
            if record["unavailable_metrics"]:
                record["reasons"].append("selected_metrics_incomplete")
            # The current procedure does not qualify these entire paper cases.
            # Unreviewed opaque external proofs cannot override this catalog gate.
            if not case["runtime_ready"]:
                record["reasons"].append(
                    "whole_case_backend_and_effective_policy_qualification_held")
            elif record["observations_complete"]:
                record["status"] = "complete"
        except (ValueError, KeyError, TypeError, OSError) as exc:
            record["reasons"].append(str(exc))
    report['input_cohorts'] = {}
    for family in {row['measurement_family'] for row in report['cases']
                   if row['case'] in selection['cases']}:
        group = cohorts.get(family, {})
        records = [row for row in report['cases'] if row['measurement_family'] == family
                   and row['case'] in selection['cases']]
        incompatible = len(group) > 1 or any(
            'incompatible_workload_input_cohort' in reason
            for row in records for reason in row['reasons'])
        if incompatible:
            for record in records:
                record.update(status='incomplete', metrics={}, observations_complete=False)
                record['reasons'].append('incompatible_workload_input_cohort')
            cohort = {'status': 'incompatible', 'identities': list(group.values())}
        else:
            cohort = next(iter(group.values()), None)
        report['input_cohorts'][family] = cohort
    report['input_cohort'] = (next(iter(report['input_cohorts'].values()))
                              if len(report['input_cohorts']) == 1 else None)
    return report


def _write_artifact_pair(output_dir, artifacts):
    """Write a pair exclusively in a fresh directory, rolling back failed writes."""
    output_dir = Path(output_dir)
    output_dir.mkdir()
    created = []
    try:
        for name, content in artifacts:
            path = output_dir / name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(content)
    except OSError:
        for path in created:
            path.unlink()
        output_dir.rmdir()
        raise


def _latency_components(metrics, *, local, separate_queue):
    """Derive signed residuals from the available marginal means in one deployment."""
    try:
        if local:
            total = _number(metrics['local_latency_ms'])
            processing = _number(metrics['local_processing_ms'])
            return {'communication': 0, 'queue': total - processing, 'processing': processing,
                    'end_to_end': total}
        total, processing = _number(metrics['rtt_ms']), _number(metrics['service_ms'])
        components = {'communication': total - processing, 'processing': processing,
                      'end_to_end': total}
        if separate_queue:
            components['queue'] = _number(metrics['queue_ms'])
            components['communication'] -= components['queue']
        return components
    except KeyError as error:
        raise ValueError(f'Missing latency component {error}') from error


def _breakdown_rows(report, case_catalog):
    """Use one estimate per run, with each paper's selected components and repetition rule."""
    fast = case_catalog['study'] == 'FAST'
    number = 4 if fast else 6
    records = {row['case']: row for row in report['cases'] if row['figure'] == number}
    sources = [case for case in case_catalog['cases'] if case['figure'] == number]
    if report['study'] != case_catalog['study'] or len(sources) != 4 or (
            set(records) != {source['case'] for source in sources}):
        raise ValueError('Latency breakdown requires the four selected QEMU cases')
    cohorts = report['input_cohorts']
    rows = []
    for source in sources:
        row = records[source['case']]
        family = source.get('backend', 'mqtt')
        cohort = cohorts.get(family)
        if not cohort or cohort.get('status') == 'incompatible':
            raise ValueError(f"Missing or incompatible {family} inputs")
        if (not row.get('observations_complete') or not row.get('configured_case_lock_replayed')
            or row['measurement_family'] != family or row['input_identity'] != cohort):
            raise ValueError(f"Incomplete latency observations for {source['case']}")
        runs = []
        for selected in row['selected_runs']:
            run_id = selected['run_id']
            values = _latency_components(row['run_metrics'][run_id],
                                         local=family == 'local_combined', separate_queue=fast)
            runs.append({'run_id': run_id, 'result_sha256': selected['result_sha256'],
                         'ms': values})
        if not runs or len(runs) != source.get('published_runs', len(runs)):
            raise ValueError(f"Incomplete repetitions for {source['case']}")
        series = {key: [run['ms'][key] for run in runs] for key in runs[0]['ms']}
        rows.append({
            'case': source['case'], 'protocol_sha256': row['protocol_sha256'], 'runs': runs,
            'mean_ms': {key: statistics.mean(v) for key, v in series.items()},
            'std_ms': {key: statistics.pstdev(v) if len(v) > 1 else None
                       for key, v in series.items()}})
    if fast and workload_data(cohorts['mqtt']) != workload_data(cohorts['local_combined']):
        raise ValueError('Latency breakdown photo/model fingerprints differ')
    return rows


def render_breakdown(report, output_dir, *, case_catalog=None):
    """Render the QEMU latency breakdown for FAST Figure 4 or CCGRID Figure 6."""
    # pylint: disable=import-outside-toplevel,too-many-locals
    from matplotlib.backends.backend_pdf import FigureCanvasPdf
    from matplotlib.figure import Figure
    rows = _breakdown_rows(report, catalog() if case_catalog is None else case_catalog)
    fast = report['study'] == 'FAST'
    number = 4 if fast else 6
    prefix = 'r01-f04-qemu-' if fast else 'r02-f06-'
    labels = [r['case'].removeprefix(prefix).capitalize() for r in rows]
    components = ['processing', 'communication']
    if fast:
        components.append('queue')
    note = ('Communication is an RTT residual including reply overhead'
            + ('. Local queue is a residual.' if fast else ' and queueing.'))
    figure = Figure(figsize=(8, 4.8))
    FigureCanvasPdf(figure)
    axis = figure.add_subplot(111)
    colors = ['#26547c', '#d58322', '#298477']
    for index, key in enumerate([*components, 'end_to_end']):
        x = [i + (index - len(components) / 2) * 0.21 for i in range(len(rows))]
        means = [row['mean_ms'][key] for row in rows]
        errors = None if fast else [row['std_ms'][key] for row in rows]
        if key == 'end_to_end':
            axis.errorbar(x, means, yerr=errors, fmt='D', color='#252525', capsize=3,
                          label='End-to-end')
        else:
            axis.bar(x, means, width=0.2, color=colors[index], label=key.capitalize(),
                     yerr=errors, capsize=3)
    axis.set_xticks(range(len(labels)), labels)
    axis.set_ylabel('Time (ms)')
    axis.axhline(0, color='#666666', linewidth=0.6)
    axis.set_title('Image classification on QEMU' + ('' if fast else ' · Mean ± SD of three runs'))
    axis.legend(loc='lower center', bbox_to_anchor=(0.5, 1.08), ncol=4, frameon=False)
    figure.text(0.5, 0.025, note, ha='center', fontsize=9)
    figure.tight_layout(rect=(0, 0.06, 1, 1))
    pdf = io.BytesIO()
    figure.savefig(pdf, format='pdf')
    data = {'study': report['study'], 'figure': number, 'cases': rows, 'method': note, 'ddof': 0}
    _write_artifact_pair(output_dir, [
        (f'figure{number}.pdf', pdf.getvalue()),
        (f'figure{number}-values.json', json.dumps(data, indent=2, allow_nan=False).encode())])


def render_endpoint_scaling(report, output_dir, *, case_catalog=None):
    """Plot nine admitted development load/latency cases without joining timing families."""
    # pylint: disable=too-many-locals,too-many-boolean-expressions,import-outside-toplevel
    case_catalog = catalog() if case_catalog is None else case_catalog
    figure_id = 5 if case_catalog['study'] == 'FAST' else 7
    sources = {row['case']: row for row in case_catalog['cases']
               if row['figure'] == figure_id and row.get('backend') != 'knative'}
    records = [row for row in report['cases'] if row['case'] in sources]
    if len(sources) != 9 or len(records) != 9 or {r['case'] for r in records} != set(sources):
        raise ValueError('Endpoint scaling requires the exact nine cloud/edge/local cases')
    cohorts = report['input_cohorts']
    families = ('mqtt', 'local_combined')
    if any(not cohorts.get(family) or cohorts[family].get('status') == 'incompatible'
           for family in families):
        raise ValueError('Endpoint scaling requires one admitted cohort per timing family')
    if workload_data(cohorts['mqtt']) != workload_data(cohorts['local_combined']):
        raise ValueError('Endpoint scaling photo/model fingerprints differ across families')
    rows, seen = [], set()
    for record in records:
        identity, family = record['case'], record['measurement_family']
        source, protocol = sources[identity], record['protocol']
        local = source.get('backend') == 'local_combined'
        expected_family = 'local_combined' if local else 'mqtt'
        canonical = json.dumps(protocol, sort_keys=True, separators=(',', ':')).encode()
        if (record.get('configured_case_lock_replayed') is not True
            or record.get('observations_complete') is not True or family != expected_family
            or record['input_identity'] != cohorts[family]
            or digest(canonical) != record['protocol_sha256']
            or protocol['case'] != identity
            or protocol['source_sha256'] != source['current_source_SHA256']
            or protocol['decisions'] != source['required_decisions']
            or not record.get('selected_runs') or not record.get('limitations')
            or record.get('status') not in ('complete', 'incomplete')):
            raise ValueError('Endpoint scaling requires complete source/protocol provenance')
        if local:
            policy = protocol['local_policy']
            frequency = _number(policy['frequency_hz'], positive=True)
            if (max(1, int(policy['application_cpu_millicores'] / 1000)) != 1
                or frequency != source['target']['frequency_hz']
                or policy['vm_cores'] != int(source['source_declarations'][
                    'infrastructure']['endpoint_cores'])
                or policy['vm_cpu_quota'] != float(source['source_declarations'][
                    'infrastructure']['endpoint_quota'])):
                raise ValueError('Endpoint scaling requires replayed one-interpreter local policy')
        else:
            inputs = protocol['resolved_inputs']
            expected_processes = max(1, int(inputs['application_worker_cpu'])) * source['target'][
                'workers']
            if (type(protocol['worker_processes']) is not int
                or protocol['worker_processes'] != expected_processes):
                raise ValueError('Endpoint scaling interpreter count differs from configured CPU')
        per_run = []
        selected_ids = {run['run_id'] for run in record['selected_runs']}
        if any(set(record[key]) != selected_ids for key in
               ('run_metrics', 'input_identities', 'limitations', 'native_series')):
            raise ValueError('Endpoint scaling per-run provenance coverage differs')
        for run in record['selected_runs']:
            run_id = run['run_id']
            if (not all(run.get(key) for key in
                        ('run_id', 'directory', 'result_sha256', 'evidence'))
                or run_id in seen or record['input_identities'][run_id] != cohorts[family]
                or run_id not in record['limitations']):
                raise ValueError('Endpoint scaling requires distinct provenance-bound runs')
            seen.add(run_id)
            measured = record['run_metrics'][run_id]
            if local:
                processing = _number(record['native_series'][run_id]['combined'][
                    'local_processing_ms']['mean'], positive=True)
                load = 100 * frequency * processing / 1000
                latency = measured['local_latency_ms']
            else:
                load, latency = measured['load_percent'], measured['rtt_ms']
            per_run.append({'run_id': run_id, 'load_percent': _number(load, positive=True),
                            'latency_ms': _number(latency, positive=True)})
        load = aggregate_runs([(row['run_id'], row['load_percent']) for row in per_run],
                              len(per_run))
        latency = aggregate_runs([(row['run_id'], row['latency_ms']) for row in per_run],
                                 len(per_run))
        latency_metric = 'local_latency_ms' if local else 'rtt_ms'
        if (record['metrics'][latency_metric]['runs'] != len(per_run)
            or _number(record['metrics'][latency_metric]['mean'], positive=True) != latency['mean']
            or (not local and record['metrics']['load_percent']['mean'] != load['mean'])):
            raise ValueError('Endpoint scaling equal-run aggregates differ')
        rows.append({'case': identity, 'group': 'local' if local else
                     'cloud' if '-cloud-' in identity else 'edge',
                     'publishers': source['target']['publishers'], 'load_percent': load,
                     'latency_ms': latency, 'per_run': per_run,
                     'timing_family': family, 'latency_metric': latency_metric,
                     'source': source, 'analysis': record})
    qualification = ('Development endpoint scaling observations; '
                     'scientific qualification remains held.')
    sidecar = {'schema_version': 1, 'figure': figure_id, 'study': case_catalog['study'],
        'qualification': qualification, 'policy': report['policy'],
        'catalog_sha256': report['catalog_sha256'], 'input_cohorts': cohorts,
        'chart': {'x': 'endpoint count grouped by cloud, edge and local',
                  'left_y': 'load percent bars', 'right_y': 'latency ms lines, log scale',
                  'connections': 'within each deployment group only'},
        'load_definition': 'Managed load_percent uses configured interpreter counts, unlike the '
            'historical nominal VM-core denominator. Local load is per-run '
            '100 * frequency_hz * processing_ms / 1000 for one replayed interpreter. '
            'Neither is measured CPU utilization.',
        'timing_limit': 'Managed MQTT round trip and local combined latency are distinct timing '
            'families; no timing equivalence is asserted.',
        'selection_limit': 'CCGRID archived driver plotted seven cases; this explicitly selected '
            'development view includes all nine cloud/edge 1/2/4/8 and endpoint-local cases.',
        'saturation_references_percent': [100, 200, 300], 'rows': rows}
    serialized = json.dumps(sidecar, indent=2, allow_nan=False) + '\n'
    from matplotlib.backends.backend_pdf import FigureCanvasPdf
    from matplotlib.figure import Figure
    figure = Figure(figsize=(7, 5))
    FigureCanvasPdf(figure)
    axis = figure.add_subplot(111)
    latency_axis = axis.twinx()
    positions, labels = [], []
    for group, marker in (('cloud', 'o'), ('edge', 's'), ('local', '^')):
        selected = sorted((row for row in rows if row['group'] == group),
                          key=lambda row: row['publishers'])
        offset = {'cloud': 0, 'edge': 5, 'local': 10}[group]
        group_positions = [offset + index for index in range(len(selected))]
        positions.extend(group_positions)
        labels.extend(str(row['publishers']) + '\n' + group for row in selected)
        axis.bar(group_positions, [row['load_percent']['mean'] for row in selected],
                 alpha=.45, label=group + ' load')
        latency_axis.plot(group_positions, [row['latency_ms']['mean'] for row in selected],
                          marker=marker, color='black', label=group + ' latency')
    for saturation in (100, 200, 300):
        axis.axhline(saturation, color='gray', linestyle=':', linewidth=.8)
    latency_axis.set_yscale('log')
    latency_axis.set_ylabel('Latency (ms, log scale)')
    axis.set_xticks(positions, labels=labels)
    axis.set(xlabel='Endpoints per deployment group', ylabel='Configured service load (%)',
             title=case_catalog['study'] + ' — development endpoint scaling')
    axis.legend(loc='upper left', fontsize=8)
    latency_axis.legend(loc='upper right', fontsize=8)
    figure.text(.5, .02, 'Scientific qualification held. Local and MQTT timing families differ.\n'
                'Managed load uses interpreters; local load uses one replayed interpreter.',
                ha='center', fontsize=8)
    figure.subplots_adjust(bottom=.26, right=.86)
    pdf = io.BytesIO()
    figure.savefig(pdf, format='pdf', metadata={'Subject': qualification})
    _write_artifact_pair(output_dir, (
        ('EndpointScaling_load_development.pdf', pdf.getvalue()),
        ('EndpointScaling_load_development.json', serialized.encode('utf-8'))))


def render_figure6(report, output_dir):
    """Render the 55 admitted delay/paired-budget cells with scientific holds intact."""
    # pylint: disable=too-many-locals,too-many-boolean-expressions,import-outside-toplevel
    expected = {f'r01-f06-lat{delay:03d}-cpu{cpu:03d}': (delay, cpu / 100)
                for delay in range(0, 101, 10) for cpu in (50, 100, 200, 400, 800)}
    records = [row for row in report['cases'] if row['figure'] == 6]
    if len(records) != 55 or {row['case'] for row in records} != set(expected):
        raise ValueError('Figure 6 requires the exact 55 delay/CPU cells')
    cohort = report.get('input_cohorts', {}).get('mqtt')
    if not cohort or cohort.get('status') == 'incompatible':
        raise ValueError('Figure 6 requires one compatible admitted MQTT producer cohort')
    sources = {row['case']: row for row in catalog()['cases'] if row['figure'] == 6}
    rows, seen = [], set()
    for record in sorted(records, key=lambda row: expected[row['case']][::-1]):
        identity = record['case']
        source, protocol = sources[identity], record['protocol']
        canonical = json.dumps(protocol, sort_keys=True, separators=(',', ':')).encode()
        if (record.get('configured_case_lock_replayed') is not True
            or record.get('measurement_family') != 'mqtt' or record['input_identity'] != cohort
            or digest(canonical) != record['protocol_sha256'] or protocol['case'] != identity
            or protocol['source_sha256'] != source['current_source_SHA256']
            or protocol['decisions'] != source['required_decisions']
            or not record.get('selected_runs') or not record.get('limitations')):
            raise ValueError('Figure 6 requires native configured-lock and source provenance')
        run_ids = {run['run_id'] for run in record['selected_runs']}
        if any(set(record[key]) != run_ids for key in
               ('run_metrics', 'input_identities', 'limitations', 'native_series')):
            raise ValueError('Figure 6 per-run provenance coverage differs')
        values = []
        for run in record['selected_runs']:
            run_id = run['run_id']
            if (not all(run.get(key) for key in
                        ('run_id', 'directory', 'result_sha256', 'evidence'))
                or run_id in seen or record['input_identities'][run_id] != cohort):
                raise ValueError('Figure 6 requires distinct provenance-bound runs')
            seen.add(run_id)
            values.append((run_id, _number(record['run_metrics'][run_id]['rtt_ms'], positive=True)))
        metric = aggregate_runs(values, len(values))
        if (record['metrics']['rtt_ms']['mean'] != metric['mean']
            or record['metrics']['rtt_ms']['runs'] != len(values)):
            raise ValueError('Figure 6 RTT aggregate differs from complete selected runs')
        delay, cpu = expected[identity]
        rows.append({'case': identity, 'configured_delay_ms': delay,
                     'application_cpu': cpu, 'application_memory_gib': cpu,
                     'rtt_ms': metric, 'per_run_rtt_ms': dict(values),
                     'source': source, 'analysis': record})
    qualification = 'Development delay/CPU observations; scientific qualification remains held.'
    sidecar = {'schema_version': 1, 'study': 'FAST', 'figure': 6,
        'qualification': qualification, 'policy': report['policy'],
        'catalog_sha256': report['catalog_sha256'], 'input_cohort': cohort,
        'axes': {'x': 'configured cloud-endpoint delay (ms)', 'y': 'MQTT RTT (ms, log scale)'},
        'limits': 'CPU and memory vary together in paired CPU/GiB budgets; '
            'these observations do not isolate a CPU-only effect. Configured policy replay '
            'does not qualify effective VM/container resources, directed links or backend. '
            'Load and selected queue values remain in analysis provenance; queue availability '
            'does not gate this RTT artifact.', 'rows': rows}
    serialized = json.dumps(sidecar, indent=2, allow_nan=False) + '\n'
    from matplotlib.backends.backend_pdf import FigureCanvasPdf
    from matplotlib.figure import Figure
    figure = Figure(figsize=(7, 5))
    FigureCanvasPdf(figure)
    axis = figure.add_subplot(111)
    for cpu in (.5, 1, 2, 4, 8):
        series = [row for row in rows if row['application_cpu'] == cpu]
        axis.plot([row['configured_delay_ms'] for row in series],
                  [row['rtt_ms']['mean'] for row in series], marker='o',
                  label=f'{cpu:g} CPU / {cpu:g} GiB')
    axis.set_yscale('log')
    axis.set(xlabel=sidecar['axes']['x'], ylabel=sidecar['axes']['y'],
             title='FAST Figure 6 — development delay/CPU observations')
    axis.set_xticks(list(range(0, 101, 10)))
    axis.legend(fontsize=8)
    figure.text(.5, .02, 'Scientific qualification held. CPU/GiB budgets vary together.\n'
                'Zero-delay emulation off; nonzero delay uses the selected 4g overrides.',
                ha='center', fontsize=8)
    figure.subplots_adjust(bottom=.22)
    pdf = io.BytesIO()
    figure.savefig(pdf, format='pdf', metadata={'Subject': qualification})
    _write_artifact_pair(output_dir, (
        ('LatencyCPUVariation_development.pdf', pdf.getvalue()),
        ('LatencyCPUVariation_development.json', serialized.encode('utf-8'))))


def render_figure7(report, output_dir):
    """Render complete HTTP numerical observations without changing qualification gates."""
    expected = {f'r01-f07-knative-ep{ep}-cpu{cpu}': (ep, cpu)
                for cpu in (2, 4, 8) for ep in (1, 2, 4, 8)}
    records = [row for row in report['cases'] if row['figure'] == 7]
    if len(records) != 12 or {row['case'] for row in records} != set(expected):
        raise ValueError('Figure 7 requires the exact twelve selected Knative cells')
    cohort = report.get('input_cohorts', {}).get('http')
    if not cohort or cohort.get('status') == 'incompatible':
        raise ValueError('Figure 7 requires one compatible HTTP input cohort')
    sources = {row['case']: row for row in catalog()['cases'] if row['figure'] == 7}
    rows, run_ids = [], set()
    for record in sorted(records, key=lambda row: expected[row['case']][::-1]):
        identity = record['case']
        metric = record['metrics'].get('http_round_trip_ms', {})
        runs = record.get('selected_runs', [])
        complete = (record.get('observations_complete') is True
                    and record.get('measurement_family') == 'http'
                    and record.get('input_identity') == cohort)
        one_run = (type(metric.get('runs')) is int and metric['runs'] == 1
                   and len(runs) == 1 and bool(runs[0].get('run_id')))
        if not complete or not one_run or runs[0]['run_id'] in run_ids:
            raise ValueError(f'Figure 7 requires one complete compatible HTTP run: {identity}')
        value = _number(metric.get('mean'), positive=True)
        run_ids.add(runs[0]['run_id'])
        endpoints, cpu = expected[identity]
        source = sources[identity]
        rows.append({'case': identity, 'endpoints_per_worker': endpoints, 'worker_vcpus': cpu,
                     'http_round_trip_ms': value,
                     'analysis': {key: record[key] for key in (
                         'status', 'reasons', 'observations_complete', 'selected_runs',
                         'protocol_sha256', 'between_run_variance')},
                     'source': source['source'],
                     'historical_source_SHA256': source['historical_source_SHA256'],
                     'current_source_SHA256': source['current_source_SHA256'],
                     'target': source['target'], 'selected_protocol': source['selected_protocol'],
                     'held_gates': source['held_gates'],
                     'required_decisions': source['required_decisions']})
    qualification = ('Development observations with scientific qualification pending. Knative replaces '
                     'OpenFaaS and flower60 replaces historical ImageNet inputs. '
                     'One deployment per cell leaves between-run uncertainty unavailable.')
    table = {'schema_version': 1, 'figure': 7, 'metric': 'http_round_trip_ms', 'units': 'ms',
             'qualification': qualification, 'input_cohort': cohort, 'policy': report['policy'],
             'catalog_sha256': report['catalog_sha256'], 'rows': rows}
    # Validate serializability before creating any output, including nested source records.
    table_json = json.dumps(table, indent=2, allow_nan=False) + '\n'
    # Use the existing matplotlib dependency directly, with no display/backend side effects.
    # pylint: disable=import-outside-toplevel
    from matplotlib.backends.backend_pdf import FigureCanvasPdf
    from matplotlib.figure import Figure
    figure = Figure(figsize=(7, 4.8))
    FigureCanvasPdf(figure)
    axis = figure.add_subplot(111)
    for cpu in (2, 4, 8):
        series = [row for row in rows if row['worker_vcpus'] == cpu]
        axis.plot([row['endpoints_per_worker'] for row in series],
                  [row['http_round_trip_ms'] for row in series],
                  marker='o', label=f'{cpu} worker vCPUs')
    axis.set_xscale('log', base=2)
    axis.set_xticks([1, 2, 4, 8], labels=['1', '2', '4', '8'])
    axis.set_xlabel('Endpoints per worker')
    axis.set_ylabel('HTTP round trip (ms)')
    axis.set_title('FAST Figure 7 — development observations')
    axis.legend()
    figure.text(.5, .02, 'Scientific qualification pending. Knative and flower60 inputs.\n'
                'One deployment per cell. Between-run uncertainty unavailable.',
                ha='center', fontsize=9)
    figure.subplots_adjust(bottom=.24)
    pdf = io.BytesIO()
    figure.savefig(pdf, format='pdf', metadata={'Subject': qualification})
    _write_artifact_pair(output_dir, (('figure7.pdf', pdf.getvalue()),
                                     ('figure7-values.json', table_json.encode('utf-8'))))


def main(argv=None, *, case_catalog=None):
    """Write an offline completeness report; no benchmark or package side effects."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    renders = parser.add_mutually_exclusive_group()
    renders.add_argument('--figure4-dir', type=Path,
                         help='fresh directory for the four QEMU latency breakdowns')
    renders.add_argument('--figure6-dir', type=Path,
                         help='fresh directory for development latency/CPU PDF and provenance')
    renders.add_argument('--figure7-dir', type=Path,
                        help='fresh directory for development Figure 7 PDF and source/value table')
    renders.add_argument('--endpoint-scaling-dir', type=Path,
                        help='fresh directory for development endpoint scaling PDF and provenance')
    args = parser.parse_args(argv)
    selected = read_json(args.selection.read_bytes())
    report = analyze(selected, args.selection.parent, case_catalog=case_catalog)
    if args.figure4_dir is not None:
        check_render_paths(args.output, (args.figure4_dir,))
        render_breakdown(report, args.figure4_dir, case_catalog=case_catalog)
    if args.figure6_dir is not None:
        check_render_paths(args.output, (args.figure6_dir,))
        render_figure6(report, args.figure6_dir)
    if args.endpoint_scaling_dir is not None:
        check_render_paths(args.output, (args.endpoint_scaling_dir, args.figure7_dir))
        render_endpoint_scaling(report, args.endpoint_scaling_dir, case_catalog=case_catalog)
    if args.figure7_dir is not None:
        report_path = args.output.resolve()
        figure_path = args.figure7_dir.resolve()
        if report_path in (figure_path, figure_path / 'figure7.pdf',
                           figure_path / 'figure7-values.json'):
            raise ValueError('The report path conflicts with Figure 7 outputs')
        if args.output.exists():
            raise FileExistsError(args.output)
        render_figure7(report, args.figure7_dir)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return 0 if all(case["status"] == "complete" for case in report["cases"]) else 2


def check_render_paths(report, directories):
    """Reject report/render overlap and existing outputs before creating artifacts."""
    paths = [Path(report).resolve()] + [Path(path).resolve() for path in directories
                                      if path is not None]
    if any(first == second or first in second.parents or second in first.parents
           for index, first in enumerate(paths) for second in paths[index + 1:]):
        raise ValueError('The report path or render directories conflict')
    for path in paths:
        if path.exists():
            raise FileExistsError(path)


if __name__ == "__main__":
    raise SystemExit(main())
