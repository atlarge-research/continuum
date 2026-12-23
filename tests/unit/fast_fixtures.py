"""Load research analysis code and prepare synthetic FAST and CCGRID run evidence."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from modules.benchmarks import result_bundle
from modules.benchmarks.image_classification import measurements
from tests.unit.test_benchmark_result_bundle import _result
from tests.unit.workload_fixtures import pinned_classification


ROOT = Path(__file__).resolve().parents[2]


def load_project(name):
    """Load the file without requiring a Python package or executing its CLI."""
    path = ROOT / "projects" / name / "analysis.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def substitute_lock_on_hash(reader, path, replacement):
    """Replace the file after its digest is computed to expose a second, unbound read."""
    digest = reader.digest

    def substitute(raw):
        checksum = digest(raw)
        path.write_bytes(replacement)
        return checksum

    return mock.patch.object(reader, "digest", side_effect=substitute)


def scaling_documents(case_id):
    """Combine the shared FAST input with synthetic stock profiles and pinned images."""
    settings = json.loads(prepare_lock(pinned_classification()).serialized)['payload']['settings']
    baseline, environment, software = _intent(settings)
    name = case_id.replace('r02-f07-', 'r01-f05-')
    experiment = yaml.safe_load(load_project('fastcontinuum-2023').experiment_bytes(name))
    experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
    local = name.endswith('-local') or name == 'r01-f04-qemu-endpoint'
    edge = '-edge-' in name or name.endswith('-edge')
    environment.update(schema_version=1, kind='ContinuumEnvironment')
    environment['provider']['config'].update(
        cpu_pin=not name.startswith('r01-f04-'), guest_release='22.04',
        delete_on_exit=True, netperf=not local)
    software.update(schema_version=1, kind='ContinuumSoftware')
    modules = software['software']['modules']
    modules[-1]['assign_to'] = {'match': {'cluster': 'endpoint-1'}}
    pins = baseline['benchmark']['config']['image_pins']
    if local:
        software['software']['modules'] = [modules[-1]]
        pins = {'combined': pins['subscriber']}
    elif name.endswith('-mist'):
        modules[-1]['assign_to'] = {'match': {'tier': 'endpoint'}}
        software['software']['modules'] = [modules[-1]]
    else:
        modules[0]['type'] = 'kubeedge' if edge else 'kubernetes'
        modules[0]['assign_to'] = (
            {'any_of': [{'tier': 'cloud'}, {'tier': 'edge'}]} if edge
            else {'match': {'tier': 'cloud'}})
    experiment['benchmark']['config']['image_pins'] = pins
    return experiment, environment, software


def prepare_documents(root, documents):
    """Resolve the same three files as an operator-supplied study case."""
    for name, value in zip(('experiment', 'environment', 'software'), documents):
        (root / (name + '.yaml')).write_text(yaml.safe_dump(value), encoding='utf-8')
    return prepare_lock(resolve_experiment(root / 'experiment.yaml'))


def fixture(directory, *, run_id="pilot-01", subscriber_first=False, prepared=None,
            expected_counts=None):
    """Use the real bundle writer and native extractor, with fake log bytes only."""
    directory.mkdir(mode=0o700)
    run = _result()
    run["run_id"] = run_id
    artifacts = {}
    publisher = run["observed_images"][0]
    worker = 2 if prepared is not None else 1
    subscriber = dict(publisher, role="subscriber", vm_id=worker)
    run["observed_images"].append(subscriber)
    run["placements"].append({"role": "subscriber", "vm_id": worker,
                              "guest_name": "worker_user", "runtime_node": "workeruser"})
    run["resolved_inputs"] = {"frequency": 5, "duration": 2}
    if prepared is not None:
        lock = directory / "experiment_lock.json"
        lock.write_bytes(prepared.serialized)
        artifacts["experiment.lock"] = lock.name
        run["procedure_id"] = "image_classification"
        run["lock_sha256"] = "sha256:" + hashlib.sha256(prepared.serialized).hexdigest()
        options = prepared.experiment.benchmark.config
        run["resolved_inputs"] = {k: v for k, v in options.items() if k != "image_pins"}
        for image in run["observed_images"]:
            pin = options["image_pins"][image["role"]]
            leaf = pin["source_ref"].split("@")[1]
            image.update(source_ref=pin["source_ref"], manifest_digest=leaf,
                         staged_ref=image["staged_ref"].partition("@")[0] + "@" + leaf,
                         config_digest=pin["config_digest"], observed_image_id=pin["config_digest"])
    duration = run["resolved_inputs"]["duration"]
    count = duration * 5
    run["counts"] = {"publisher.3.sent": count, "publisher.3.received": count,
                     "subscriber.processed": count}
    stamps = [f"2026-01-01T00:{i // 300:02d}:{i // 5 % 60:02d}.{i % 5 * 2}Z"
              for i in range(count)]
    raw = {
        "publisher": b"".join(
            f"{stamp} Sending data (bytes): 100\n"
            f"{stamp} Preparation and preprocessing (ns): 5000000\n"
            f"{stamp} Latency (ns): 200000000\n".encode()
            for stamp in stamps),
        "subscriber": b"".join(
            f"{stamp} [ForkPoolWorker-1] Latency (ns): 40000000\n"
            f"{stamp} [ForkPoolWorker-1] Processing (ns): 100000000\n"
            f"{stamp} [ForkPoolWorker-1] Queue wait (ns): 10000000\n".encode()
            for stamp in stamps),
    }
    components = []
    images = run['observed_images']
    if subscriber_first:
        images = sorted(images, key=lambda image: image['role'] != 'subscriber')
    for image in images:
        role = image["role"]
        path = role + ".stdout"
        (directory / path).write_bytes(raw[role])
        artifacts[path] = path
        components.append({"role": role, "vm_id": image["vm_id"], "image": image,
                           "container_id": ("d" if role == "publisher" else "e") * 64,
                           "artifact": path,
                           "raw": raw[role], "format": "docker"})
    if expected_counts is None:
        expected_counts = {"subscriber": count, "publisher.3": count}
    samples, metadata, _ = measurements.extract(
        components, expected_counts, configured_demand={
            "frequency_hz_per_publisher": 5, "duration_seconds": duration,
            "publisher_count": 1, "kind": "configured_nominal_demand_not_observed_offer_rate"})
    (directory / "samples.csv").write_bytes(samples)
    (directory / "measurement.json").write_text(json.dumps(metadata, sort_keys=subscriber_first),
                                               encoding="utf-8")
    artifacts.update({"samples.csv": "samples.csv", "measurement.json": "measurement.json"})
    result_bundle.write_result_bundle(directory, result=run,
                                      expected_artifact_roles=tuple(artifacts),
                                      artifact_paths=artifacts)
    return run, metadata


def http_fixture(directory, change=None):
    """Use lightweight protocol records and the real portable writer, with no image assets."""
    from modules.benchmarks.knative_image_classification import contract, measurements as http
    from tests.unit.test_knative_classification_measurements import records
    from tests.unit.test_knative_protocol import fixture as input_fixture
    token, publisher, cid = '1' * 32, 'endpoint1', 'd' * 64
    directory.mkdir(mode=0o700)
    rows = records()
    for row in rows:
        row['run_id'] = token
    source = input_fixture()
    route, host = rows[0]['route'], rows[0]['host_header']
    raw = '\n'.join(json.dumps(row) for row in rows).encode()
    measured = http.extract(raw, fixture=source, run_id=token, publisher_id=publisher,
                            count=2, frequency_hz=5, route=route, host_header=host)
    counts, metrics = http.combine({3: measured}, endpoint_ids=(3,), count=2,
                                   controller_elapsed_ns=1000000000)
    run = _result()
    run.update(run_id=token, procedure_id=contract.PROCEDURE, counts=counts, metrics=metrics,
               resolved_inputs={'backend': 'knative', 'asset_manifest_sha256': source.manifest_sha256,
                                'count': 2, 'frequency_hz': 5, 'application_worker_cpu': 1,
                                'application_worker_memory': 1, 'application_endpoint_cpu': 0.5,
                                'application_endpoint_memory': 0.5})
    run['placements'][0].update(guest_name=publisher, runtime_node=publisher)
    image = run['observed_images'][0]
    command = ['--route', route, '--host-header', host, '--run-id', token,
               '--publisher-id', publisher, '--count', '2', '--frequency-hz', '5']
    container = {'Id': cid, 'Name': f'/knative-publisher-{token}-3',
                 'Image': image['observed_image_id'],
                 'Config': {'Image': image['staged_ref'], 'Cmd': command,
                            'Labels': contract.labels(token)},
                 'HostConfig': {'NetworkMode': 'host', 'NanoCpus': 500000000,
                                'CpuQuota': 0, 'CpuPeriod': 0, 'Memory': 536870912},
                 'State': {'Running': False, 'Status': 'exited', 'ExitCode': 0, 'OOMKilled': False}}
    documents = {'measurements.json': {'publishers': {'3': measured},
                                      'controller_elapsed_ns': 1000000000},
                 'publishers.json': {'controller_elapsed_ns': 1000000000,
                    'controller_window': 'before first start through last observed completion; includes RPCs',
                    'start_policy': 'all prepared, then sequential controller-issued starts',
                    'participants': [{'vm_id': 3, 'publisher_id': publisher, 'container_id': cid}]},
                 'service.final.json': {'metadata': {'name': 'image-classification',
                    'namespace': 'continuum-' + token, 'labels': contract.labels(token)},
                    'status': {'url': 'http://' + host}},
                 'publisher-3.created.json': copy.deepcopy(container),
                 'publisher-3.final.json': copy.deepcopy(container)}
    streams = {'publisher-3.stdout': raw, 'publisher-3.stderr': b''}
    if change is not None:
        change(run, documents, streams)
    artifacts = {}
    for role, value in {**{key: json.dumps(value).encode() for key, value in documents.items()},
                        **streams}.items():
        (directory / role).write_bytes(value)
        artifacts[role] = role
    result_bundle.write_result_bundle(directory, result=run, expected_artifact_roles=tuple(artifacts),
                                      artifact_paths=artifacts)
    return source


def _receipt(root, name, value):
    raw = json.dumps(value).encode()
    (root / name).write_bytes(raw)
    return {"path": name, "sha256": hashlib.sha256(raw).hexdigest()}


def _producer_receipts(root, images, flower):
    producers = {}
    assets = ROOT / "application/image_classification/src/assets"
    manifest_raw = (assets / "inputs.json").read_bytes() if flower else None
    manifest = json.loads(manifest_raw) if flower else {}
    if flower:
        (root / "asset-manifest.json").write_bytes(manifest_raw)
    for role in ("publisher", "subscriber"):
        names = ([f"src/images/ILSVRC2012_val_{i:08d}.JPEG" for i in range(1, 61)]
                 if role == "publisher" else ["src/model.tflite", "src/labels.txt"])
        names.append(f"src/{role}.py")
        files = {name: {"sha256": "e" * 64, "size": 1, "mode": "0644"} for name in names}
        expected = {"kind": "ContinuumClassificationBuildInputs", "schema_version": 1,
                    "role": role, "platform": "linux/amd64", "files": files,
                    "producer_git": {"revision": "f" * 40}}
        if flower:
            files.clear()
            files[f"src/{role}.py"] = {"sha256": "e" * 64, "size": 1, "mode": "0644"}
            files["src/classification-inputs.json"] = {
                "sha256": hashlib.sha256(manifest_raw).hexdigest(), "size": len(manifest_raw),
                "mode": "0644"}
            if role == "publisher":
                files.update({image["context_path"]: {"sha256": image["sha256"],
                    "size": image["bytes"], "mode": "0644"} for image in manifest["photos"]["images"]})
                notice = (assets / "flower60.NOTICE.txt").read_bytes()
                files["src/flower60.NOTICE.txt"] = {"sha256": hashlib.sha256(notice).hexdigest(),
                                                  "size": len(notice), "mode": "0644"}
            else:
                for source in manifest["model_labels"]["sources"]:
                    name = "model.tflite" if source["kind"] == "model" else "labels.txt"
                    files["src/" + name] = {"sha256": source["member_sha256"],
                                           "size": source["bytes"], "mode": "0644"}
            expected.update(input_set=manifest["input_set"],
                            asset_manifest_sha256=hashlib.sha256(manifest_raw).hexdigest())
        expected_ref = _receipt(root, role + "-expected.json", expected)
        image = next(image for image in images if image["role"] == role)
        observed = {"kind": "ContinuumClassificationBuildObservation", "schema_version": 1,
                    "role": role, "expected_sha256": expected_ref["sha256"], "status": "observed",
                    "image": {key: image[key]
                              for key in ("manifest_digest", "config_digest")}}
        if flower:
            observed.update(input_set=expected["input_set"],
                            asset_manifest_sha256=expected["asset_manifest_sha256"])
        producers[role] = {"expected": expected_ref,
                           "observed": _receipt(root, role + "-observed.json", observed),
                           "producer_revision": "f" * 40, "files": files}
        if flower:
            producers[role]["asset_manifest"] = {"path": "asset-manifest.json",
                                                  "sha256": expected["asset_manifest_sha256"]}
    return producers


def _licensed_inputs(root):
    publisher = _result()['observed_images'][0]
    images = [publisher, dict(publisher, role='subscriber', vm_id=2)]
    return {'producers': _producer_receipts(root, images, True)}, images


def selection_fixture(root, analysis, *, flower=False, run_id="pilot-01",
                      case_id="r01-f05-cloud-ep1", expected_counts=None):
    """Synthetic pinned inputs exercise admission; no actual producer/backend claim."""
    prepared = prepare_documents(root, scaling_documents(case_id))
    run, metadata = fixture(root / "bundle", run_id=run_id, prepared=prepared,
                            expected_counts=expected_counts)
    case = next(c for c in analysis.catalog()["cases"] if c["case"] == case_id)
    protocol = {"case": case["case"], "source_sha256": case["current_source_SHA256"],
                "decisions": case["required_decisions"],
                "worker_processes": int(run["resolved_inputs"]["application_worker_cpu"]),
                "configured_demand": metadata["configured_demand"],
                "expected_component_counts": metadata["expected_component_counts"],
                **{key: run[key] for key in ("resolved_inputs", "placements", "observed_images")}}
    producers = _producer_receipts(root, run["observed_images"], flower)
    result_sha = hashlib.sha256((root / "bundle/result.json").read_bytes()).hexdigest()
    evidence = {"run_id": run["run_id"], "result_sha256": result_sha,
                "lock_sha256": run["lock_sha256"], "protocol": protocol}
    chosen = {"protocol": protocol,
              "protocol_sha256": hashlib.sha256(json.dumps(
                  protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
              "repetitions": 1, "metrics": ["service_ms", "rtt_ms", "load_percent"],
              "runs": [{"directory": "bundle", "run_id": run["run_id"],
                        "result_sha256": result_sha,
                        "evidence": _receipt(root, "evidence.json", evidence),
                        "producers": producers}]}
    return {"schema_version": 1, "cases": {case["case"]: chosen}}, chosen


def repin_producer(root, run, role, change, observed_change=None):
    """Rewrite synthetic raw receipts consistently so admission negatives reach their target."""
    reference = run["producers"][role]
    expected_path = root / reference["expected"]["path"]
    expected = json.loads(expected_path.read_bytes())
    change(expected)
    expected_path.write_text(json.dumps(expected))
    reference["expected"]["sha256"] = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    reference["files"] = expected["files"]
    observed_path = root / reference["observed"]["path"]
    observed = json.loads(observed_path.read_bytes())
    observed["expected_sha256"] = reference["expected"]["sha256"]
    if observed_change:
        observed_change(observed)
    observed_path.write_text(json.dumps(observed))
    reference["observed"]["sha256"] = hashlib.sha256(observed_path.read_bytes()).hexdigest()


def http_producer_fixture(root):
    """Reuse lightweight licensed-input metadata, changing only the fixed HTTP recipe roles."""
    run, images = _licensed_inputs(root)
    prefix = 'src/application/image_classification/src/'
    for role, build_role, component in (
        ('publisher', 'http_publisher', 'knative_publisher.py'),
        ('subscriber', 'function', 'knative_function.py'),
    ):
        def change(expected, original=role, selected=build_role, program=component):
            expected['role'] = selected
            files = expected['files']
            files[prefix + program] = files.pop('src/' + original + '.py')
            files[prefix + 'knative_protocol.py'] = {'sha256': 'd' * 64, 'size': 1, 'mode': '0644'}
        repin_producer(root, run, role, change,
                       lambda observed, selected=build_role: observed.update(role=selected))
    run['producers']['function'] = run['producers'].pop('subscriber')
    for image in images:
        if image['role'] == 'subscriber':
            image['role'] = 'function'
    function = next(image for image in images if image['role'] == 'function')
    images.extend(dict(function, role=role) for role in ('queue-proxy', 'pause'))
    return run, images


def combined_producer_fixture(root):
    """Use only licensed-input fingerprints; no JPEGs or model bytes enter tests."""
    run, images = _licensed_inputs(root)
    subscriber = json.loads((root / run['producers']['subscriber']['expected']['path']).read_bytes())
    policy = json.loads((root / 'asset-manifest.json').read_bytes())
    def combine(expected):
        expected['role'] = 'combined'
        files = expected['files']
        program = files.pop('src/publisher.py')
        files.update(subscriber['files'])
        del files['src/subscriber.py']
        files['src/combined.py'] = program
        for notice in policy['model_labels']['notice_binding']['files']:
            files['src/notices/' + notice['path']] = {
                'sha256': notice['sha256'], 'size': notice['bytes'], 'mode': '0644'}
    repin_producer(root, run, 'publisher', combine,
                  lambda observed: observed.update(role='combined'))
    run['producers'] = {'combined': run['producers']['publisher']}
    image = dict(images[0], role='combined')
    return run, [image]


def local_selection_fixture(root, analysis, *, case_id='r01-f05-endpoint-local',
                            pin=None, emulation=None, memory=None, quota=0.5, token='b' * 32,
                            benchmark_id=None):
    """Create a real owned lifecycle bundle over fake transport, without host or binary inputs."""
    # Reuse the existing transport fixtures without coupling collection-time module imports.
    # pylint: disable=too-many-locals,import-outside-toplevel
    from modules.benchmarks.image_classification import paired_runtime, runtime, local_measurements
    from tests.unit import test_paired_image_classification as paired_fixture
    from tests.unit.test_local_image_classification import LocalDockerTranscript
    run, _images = combined_producer_fixture(root)
    if case_id.endswith('-endpoint-local') or case_id == 'r01-f04-qemu-endpoint':
        documents = scaling_documents(case_id)
    else:
        prepared = paired_fixture.prepared_pair(local=True)
        documents = _intent(json.loads(prepared.serialized)['payload']['settings'])
        for value, kind in zip(documents, ('Experiment', 'Environment', 'Software')):
            value.update(schema_version=1, kind='Continuum' + kind)
        documents[0]['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
        documents[0]['benchmark']['config'].update(
            application_endpoint_cpu=quota, application_endpoint_memory=quota)
        documents[1]['provider']['config']['cpu_pin'] = True
    experiment, environment, _software = documents
    provider = environment['provider']['config']
    network = experiment['infrastructure']['network']
    spec = experiment['infrastructure']['clusters'][0]['resources']['vms']['spec']
    provider.update(guest_release='22.04', netperf=False)
    if pin is not None:
        provider['cpu_pin'] = pin
    if emulation is not None:
        network['emulation'] = emulation
    if memory is not None:
        spec['memory_gb'] = memory
    spec['cpu_quota'] = quota
    if benchmark_id is not None:
        experiment['benchmark']['id'] = benchmark_id
    config = experiment['benchmark']['config']
    prepared = prepare_documents(root, documents)
    deployment, staged, forwards = paired_fixture.deployment_inputs(prepared)
    deployment.guest_release = '22.04'
    directory = root / token
    directory.mkdir(mode=0o700)
    transcript = LocalDockerTranscript(staged, count=config['frequency'] * config['duration'])
    with mock.patch.object(paired_runtime, 'capture', side_effect=transcript.capture):
        evidence = runtime.run_benchmark(prepared.experiment, prepared.plan, deployment,
                                         None, staged, forwards, directory)
    (directory / 'experiment_lock.json').write_bytes(prepared.serialized)
    completion = SimpleNamespace(run_id=str(UUID(token)), directory=directory,
        lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(), phase_completed='benchmark',
        benchmark=evidence, cleanup='verified', primary_failure=None, teardown_failure=None)
    runtime.finalize_result(completion)
    result, _metadata, _rows = local_measurements.read_measurements(directory)
    image, = result['observed_images']
    repin_producer(root, run, 'combined', lambda _expected: None,
        lambda observed: observed.update(image={key:image[key] for key in
                                                ('manifest_digest', 'config_digest')}))
    case = next(value for value in analysis.catalog()['cases'] if value['case'] == case_id)
    policy = {'vm_cores':spec['cores'], 'vm_memory_gib':float(spec['memory_gb']),
              'vm_cpu_quota':quota,
              'application_cpu_millicores':int(config['application_endpoint_cpu'] * 1000),
              'application_memory_bytes':int(config['application_endpoint_memory'] * 2**30),
              'cpu_pin':provider['cpu_pin'],
              'guest_release':'22.04', 'network_emulation':network['emulation'],
              'wireless_preset':network['wireless_preset'],
              'netperf':False, 'frequency_hz':config['frequency'],
              'duration_seconds':config['duration']}
    protocol = {'case':case_id, 'source_sha256':case['current_source_SHA256'],
                'decisions':case['required_decisions'], 'local_policy':policy,
                **{key:result[key] for key in ('resolved_inputs', 'placements', 'observed_images')}}
    raw = (directory / 'result.json').read_bytes()
    pinned_result = hashlib.sha256(raw).hexdigest()
    bound = {'run_id':result['run_id'], 'result_sha256':pinned_result,
             'lock_sha256':result['lock_sha256'], 'protocol':protocol}
    evidence_raw = json.dumps(bound).encode()
    (root / 'evidence.json').write_bytes(evidence_raw)
    selected = {'run_id':result['run_id'], 'directory':token, 'result_sha256':pinned_result,
                'producers':run['producers'],
                'evidence':{'path':'evidence.json',
                            'sha256':hashlib.sha256(evidence_raw).hexdigest()}}
    chosen = {'protocol':protocol, 'protocol_sha256':hashlib.sha256(json.dumps(
                  protocol,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
              'repetitions':1, 'metrics':['local_processing_ms','local_latency_ms'],
              'runs':[selected]}
    return {'schema_version':1, 'cases':{case_id:chosen}}, chosen, directory


def prefix_run(run, prefix):
    """Keep independent synthetic runs in distinct contained subdirectories."""
    result = copy.deepcopy(run)
    result["directory"] = prefix + "/" + result["directory"]
    result["evidence"]["path"] = prefix + "/" + result["evidence"]["path"]
    for reference in result["producers"].values():
        for key in ("expected", "observed", "asset_manifest"):
            if key in reference:
                reference[key]["path"] = prefix + "/" + reference[key]["path"]
    return result
