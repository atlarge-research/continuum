"""Choose FAST and CCGRID measurements and bind their classification inputs."""

# Exact integer types exclude booleans in build receipts.
# pylint: disable=unidiomatic-typecheck

import hashlib
import json
from pathlib import Path
import re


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


def contained(root, relative):
    """Keep operator-selected files below the selection, without following symlinks."""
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
    current = contained(root, reference["path"])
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
    if set(record) != {"sha256", "size", "mode"} or record["mode"] != "0644":
        raise ValueError("Invalid producer input file fingerprint")
    if (type(record["size"]) is not int or record["size"] < 1
        or not isinstance(record["sha256"], str)
        or not re.fullmatch("[0-9a-f]{64}", record["sha256"])):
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
    generations = {(value["input_set"], value["asset_manifest_sha256"])
                   for value in inputs.values()}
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


MODEL_METRICS = {
    'r02-f08-local': ('local_processing_ms', 'local_latency_ms'),
    'r02-f08-local-normalize': ('local_processing_ms',),
    'r02-f08-offload': ('service_ms', 'preparation_ms', 'rtt_ms'),
    'r02-f08-offload-normalize': ('service_ms', 'preparation_ms', 'payload_bytes'),
}


def figure_metrics(case):
    """Select the quantities used in the published comparison for each deployment."""
    if case['case'] in MODEL_METRICS:
        return MODEL_METRICS[case['case']]
    if case.get('backend') == 'local_combined':
        return 'local_processing_ms', 'local_latency_ms'
    if case.get('backend') == 'knative':
        return ('http_round_trip_ms', 'service_ms', 'endpoint_achieved_hz_mean',
                'controller_group_achieved_hz')
    if case['figure'] == 4:
        return 'rtt_ms', 'service_ms', 'queue_ms'
    measurements = {
        ('FAST', 5): ('rtt_ms', 'service_ms', 'load_percent'),
        ('CCGRID', 7): ('rtt_ms', 'service_ms', 'load_percent'),
        ('FAST', 6): ('rtt_ms', 'load_percent', 'queue_ms'),
        ('CCGRID', 6): ('rtt_ms', 'service_ms'),
    }
    return measurements[case['study'], case['figure']]


def file_bytes(root, relative):
    """Read one regular file from the private selection."""
    path = contained(root, relative)
    if not path.is_file():
        raise ValueError(f'Expected a regular file: {relative}')
    return path.read_bytes()


def direct_runs(root, selection, case):
    """Link trusted build receipts and run directories without a separate join file."""
    directories = selection['cases'][case['case']]
    if not isinstance(directories, list) or not directories:
        raise ValueError('Select a nonempty list of run directories')
    roles = {'combined': 'combined'} if case.get('backend') == 'local_combined' else {
        'publisher': 'publisher', 'subscriber': 'subscriber'}
    if case.get('backend') == 'knative':
        roles = {'publisher': 'http_publisher', 'function': 'function'}
    sources, references = {}, {}
    for role, name in roles.items():
        paths = selection['producers'][name]
        expected = file_bytes(root, paths['expected'])
        inputs = read_json(expected)
        sources[role] = {
            'expected': {'path': paths['expected'], 'sha256': digest(expected)},
            'observed': {'path': paths['observed'],
                         'sha256': digest(file_bytes(root, paths['observed']))},
            'asset_manifest': {'path': selection['asset_manifest'],
                               'sha256': inputs['asset_manifest_sha256']}}
        references[role] = {**sources[role], 'files': inputs['files'],
                            'producer_revision': inputs['producer_git']['revision']}
    runs = []
    for directory in directories:
        raw = file_bytes(contained(root, directory), 'result.json')
        result = read_json(raw)
        runs.append({'directory': directory, 'run_id': result['run_id'],
                     'result_sha256': digest(raw), 'producers': references,
                     'evidence': {'lock_sha256': result['lock_sha256'], 'producers': sources}})
    return runs
