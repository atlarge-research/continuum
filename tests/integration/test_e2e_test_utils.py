"""Unit tests for YAML-only e2e test utility helpers."""

import importlib.util
import hashlib
import json
import os
import tempfile
import unittest
from argparse import ArgumentParser
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest import mock

import yaml
from dataclasses import replace

from input.configuration import resume_contract, yaml_parser, yaml_io
from infrastructure.qemu import qemu
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from tests.unit import test_pilot_execution as pilot_fixture
from tests.unit import test_empty_runtime as empty_fixture
from tests.unit import test_benchmark_result_bundle as bundle_fixture
from modules.benchmarks.result_bundle import write_result_bundle


def _load_test_utils_module():
    module_path = Path(__file__).resolve().parents[2] / "scripts/test/support" / "e2e_utils.py"
    spec = importlib.util.spec_from_file_location("continuum_test_utils", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


test_utils = _load_test_utils_module()
NETWORK_RESULTS_TIMESTAMP = "2026-05-21_15:30:42"


class CanonicalRunnerEvidenceTests(unittest.TestCase):
    """Use real coordinator phase receipts to check the runner's offline evidence boundary."""

    def test_canonical_classification_reads_native_samples_and_keeps_clock_exclusions(self):
        from tests.unit.test_owned_plan import OwnedPlanTests
        from tests.unit.test_classification_measurements import component, worker
        from tests.unit.test_scoped_image_classification import _publisher_logs
        from modules.benchmarks.image_classification.measurements import extract
        fixture = OwnedPlanTests()
        fixture.setUp()
        experiment = fixture._pinned_experiment()
        experiment = replace(experiment, benchmark=replace(experiment.benchmark,
            config={**experiment.benchmark.config, 'frequency': 1, 'duration': 2}))
        prepared = prepare_lock(experiment)
        publishers = [vm.vm_id for vm in experiment.infrastructure.resources if vm.tier == 'endpoint']
        subscriber = worker((100, 100, 100, 100)).replace(b'Latency (ns): 100',
                                                       b'Latency (ns): -1', 2)
        components = [component('subscriber', subscriber, cri=True)]
        for vm_id in publishers:
            item = component('publisher', ('\n'.join(_publisher_logs())+'\n').encode(), vm_id=vm_id)
            item['artifact'] = f'benchmark/publisher.{vm_id}.stdout'
            components.append(item)
        demand = {'frequency_hz_per_publisher': 1, 'duration_seconds': 2,
                  'publisher_count': len(publishers),
                  'kind': 'configured_nominal_demand_not_observed_offer_rate'}
        samples, metadata, _ = extract(components, {'subscriber': 2*len(publishers),
            **{f'publisher.{vm}': 2 for vm in publishers}}, configured_demand=demand)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'benchmark').mkdir()
            receipt = {'observed_images': [c['image'] for c in components],
                       'metrics': {f'publisher.{vm}.latency_avg': .0015 for vm in publishers},
                       'artifacts': {}}
            for role, data in [('samples.csv', samples),
                               ('measurement.json', json.dumps(metadata, sort_keys=True).encode()),
                               *((c['artifact'], c['raw']) for c in components)]:
                path = role if role.startswith('benchmark/') else 'benchmark/'+role
                (directory / path).write_bytes(data)
                receipt['artifacts'][role] = {'path': path}
            test_utils._canonical_classification_metrics(directory, prepared, receipt, 600000.)
            configured = prepare_lock(replace(experiment, benchmark=replace(experiment.benchmark,
                config={**experiment.benchmark.config, 'duration': 30})))
            short_samples, short_metadata, _ = extract(components,
                {'subscriber': 30*len(publishers), **{f'publisher.{vm}': 30 for vm in publishers}},
                configured_demand={**demand, 'duration_seconds': 30})
            (directory / 'benchmark/samples.csv').write_bytes(short_samples)
            (directory / 'benchmark/measurement.json').write_text(json.dumps(short_metadata))
            with self.assertRaisesRegex(ValueError, 'configured raw count'):
                test_utils._canonical_classification_metrics(directory, configured, receipt, 600000.)
            malformed = [dict(item) for item in components]
            malformed[1]['raw'] = malformed[1]['raw'].replace(b'Sending data (bytes):',
                                                             b'Sending data (ns):', 1)
            unavailable_samples, unavailable_metadata, _ = extract(malformed,
                {'subscriber': 2*len(publishers), **{f'publisher.{vm}': 2 for vm in publishers}},
                configured_demand=demand)
            (directory / malformed[1]['artifact']).write_bytes(malformed[1]['raw'])
            (directory / 'benchmark/samples.csv').write_bytes(unavailable_samples)
            (directory / 'benchmark/measurement.json').write_text(json.dumps(unavailable_metadata))
            with self.assertRaisesRegex(ValueError, 'required native series is unavailable'):
                test_utils._canonical_classification_metrics(directory, prepared, receipt, 600000.)
            (directory / components[1]['artifact']).write_bytes(components[1]['raw'])
            (directory / 'benchmark/samples.csv').write_bytes(samples)
            (directory / 'benchmark/measurement.json').write_text(json.dumps(metadata))
            with self.assertRaisesRegex(ValueError, 'latency bound'):
                test_utils._canonical_classification_metrics(directory, prepared, receipt, .0001)
            receipt['metrics'][f'publisher.{publishers[0]}.latency_avg'] = 999
            with self.assertRaisesRegex(ValueError, 'differs from native'):
                test_utils._canonical_classification_metrics(directory, prepared, receipt, 600000.)
            (directory / 'benchmark/samples.csv').write_bytes(samples+b'corrupt')
            with self.assertRaisesRegex(ValueError, 'native extraction'):
                test_utils._canonical_classification_metrics(directory, prepared, receipt, 600000.)

    def test_canonical_network_rechecks_actual_native_producer_report(self):
        for tiers in (('cloud', 'endpoint'), ('cloud', 'edge', 'endpoint')):
            with self.subTest(tiers=tiers):
                self._check_network_report(tiers)

    def _check_network_report(self, tiers):
        from tests.unit.test_qemu_directed_links import QemuDirectedLinksTests
        from tests.unit.test_directed_links import _fixture, _network
        from modules.infrastructure.qemu import directed_links
        from dataclasses import asdict
        fixture = QemuDirectedLinksTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launch, deployment = fixture.launch(root, tiers=tiers)
            launch.config['qemu_netperf'] = True
            deployment.bindings = deployment.allocations
            fixture.transport(launch)
            transport = launch.owner.process.side_effect
            def probes(config, argv, **kwargs):
                if argv[0] == 'netperf':
                    return [(['1,90000,100000,1,2,3,4,5' if 'TCP_RR' in argv else '6.5'], [])]
                return transport(config, argv, **kwargs)
            launch.owner.process.side_effect = probes
            with mock.patch.object(directed_links, '_Netserver'):
                report_path = directed_links.apply(launch, deployment)
            report = json.loads(report_path.read_bytes())
            directory = report_path.parent
            (directory / 'deployment_state.json').write_text(json.dumps(
                {'guests': [asdict(guest) for guest in deployment.bindings]}))
            prepared = SimpleNamespace(experiment=SimpleNamespace(
                provider=SimpleNamespace(config={'netperf': True}),
                infrastructure=SimpleNamespace(network=_network(), resources=_fixture(tiers)[0])))
            test_utils.check_phase_network(directory, prepared)
            for key in ('schema_version', 'status', 'bindings', 'links', 'native_tc',
                        'effective_tc_fields', 'probes', 'observations', 'measurements'):
                changed = dict(report)
                changed[key] = [] if isinstance(report[key], list) else {}
                report_path.write_text(json.dumps(changed))
                with self.subTest(key=key), self.assertRaises((ValueError, KeyError)):
                    test_utils.check_phase_network(directory, prepared)
            for raw in (b'', b'{', b'\xff'):
                report_path.write_bytes(raw)
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    test_utils.check_phase_network(directory, prepared)
            report_path.unlink()
            with self.assertRaises(FileNotFoundError):
                test_utils.check_phase_network(directory, prepared)

    def test_standalone_network_and_monitoring_admit_only_equivalent_private_cases(self):
        """Check the real selections with controlled local tools and no live guests."""
        root = Path(__file__).resolve().parents[2]
        fixture = pilot_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.enterContext(mock.patch('modules.pilot_execution.RegctlTransport'))
        self.enterContext(mock.patch('modules.pilot_execution._read_flannel', return_value=b'fixture'))
        self.enterContext(mock.patch.object(yaml_io.Path, 'home', return_value=fixture.root))
        empty = fixture.root / '.continuum/configs/profiles/software/operational-none.yaml'
        empty.parent.mkdir(parents=True)
        empty.write_text(yaml.safe_dump({'kind': 'ContinuumSoftware', 'schema_version': 1,
                                         'software': {'modules': []}}))
        for case in (test_utils.NETWORK_CASE, test_utils.MONITORING_CASE):
            with self.subTest(case=case.name):
                network = case == test_utils.NETWORK_CASE
                selection = str(case)
                for manifest in (None, {}, {'experiments': {selection: {'experiment': selection}}}):
                    with self.assertRaisesRegex(ValueError, 'private experiment'):
                        test_utils.validate_canonical_admissions([selection], manifest)
                document = yaml.safe_load(case.read_bytes())
                profiles = root / 'configs/profiles'
                env = profiles / 'environment' / (document['use']['environment']+'.yaml')
                environment = yaml.safe_load(env.read_bytes())
                config = environment['provider']['config']
                names = ['guest_python_bundle', 'guest_python_manifest']
                if not network:
                    names += ['regctl', 'flannel_manifest']
                config.update(base_path=str(fixture.base), delete_on_exit=network,
                              tools={name: fixture.raw[name] for name in names})
                private_env = fixture.root / 'local-environment.yaml'
                private_env.write_text(yaml.safe_dump(environment))
                document['use']['environment'] = './'+private_env.name
                copy = fixture.root / case.name
                copy.write_text(yaml.safe_dump(document))
                manifest = {'experiments': {selection: {'experiment': str(copy)}}}
                test_utils.validate_canonical_admissions([selection], manifest,
                                                         base_path=str(fixture.base))
                if network:
                    config['netperf'] = False
                else:
                    config['delete_on_exit'] = True
                private_env.write_text(yaml.safe_dump(environment))
                reason = 'netperf' if network else 'retained guests'
                with self.assertRaisesRegex(ValueError, reason):
                    test_utils.validate_canonical_admissions([selection], manifest)
                if network:
                    continue
                config['delete_on_exit'] = False
                private_env.write_text(yaml.safe_dump(environment))
                public = profiles / 'software' / (document['use']['software']+'.yaml')
                software = yaml.safe_load(public.read_bytes())
                options = software['software']['modules'][0]['config']
                options['image_pins']['pause']['config_digest'] = 'sha256:'+'1'*64
                private = fixture.root / 'different-software.yaml'
                private.write_text(yaml.safe_dump(software))
                document['use']['software'] = './'+private.name
                copy.write_text(yaml.safe_dump(document))
                with self.assertRaisesRegex(ValueError, 'software protocol'):
                    test_utils.validate_canonical_admissions([selection], manifest)

    def test_six_operator_copies_preserve_selected_protocol_and_load_actual_runtimes(self):
        from tests.unit.test_owned_plan import pilot_pin_fixture
        from modules.runtime_dispatch import load_benchmark_runtime
        root = Path(__file__).resolve().parents[2]
        authority = pilot_fixture.PilotExecutionTests()
        authority.setUp()
        self.addCleanup(authority.doCleanups)
        self.enterContext(mock.patch('modules.pilot_execution.RegctlTransport'))
        self.enterContext(mock.patch('modules.pilot_execution._read_flannel', return_value=b'fixture'))
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            none = private / '.continuum/configs/profiles/software/operational-none.yaml'
            none.parent.mkdir(parents=True)
            none.write_text(yaml.safe_dump({'kind': 'ContinuumSoftware', 'schema_version': 1,
                                           'software': {'modules': []}}))
            cases = [*sorted((root / 'configs/experiments/smoke').glob('*.yaml')),
                     *sorted((root / 'configs/experiments/benchmark_smoke').glob('*.yaml'))]
            self.assertEqual(len(cases), 6)
            chain = {}
            policies = []
            fingerprints = []
            for index, case in enumerate(cases):
                with self.subTest(case=case.name):
                    document = yaml.safe_load(case.read_bytes())
                    environment = yaml.safe_load((root / 'configs/profiles/environment' /
                        (document['use']['environment']+'.yaml')).read_bytes())
                    environment['provider']['config']['base_path'] = str(authority.base)
                    tool_names = ('guest_python_bundle', 'guest_python_manifest')
                    if document['use']['software'] != 'operational-none':
                        tool_names += ('regctl', 'flannel_manifest')
                    environment['provider']['config']['tools'] = {
                        key: authority.raw[key] for key in tool_names}
                    software_name = document['use']['software']
                    software = (yaml.safe_load(none.read_bytes()) if software_name == 'operational-none'
                                else yaml.safe_load((root / 'configs/profiles/software' /
                                     (software_name+'.yaml')).read_bytes()))
                    for module in software['software']['modules']:
                        if module['type'] == 'kubernetes':
                            module['config']['image_pins'] = pilot_pin_fixture()[0]
                    for name, data in (('environment', environment), ('software', software)):
                        path = private / f'{index}-{name}.yaml'
                        path.write_text(yaml.safe_dump(data))
                        document['use'][name] = './'+path.name
                    if 'benchmark' in document:
                        document['benchmark']['config']['image_pins'] = {
                            role: {'source_ref': f'oci-archive:{private}/{role}.tar@sha256:'+manifest,
                                   'config_digest': 'sha256:'+config}
                            for role, manifest, config in (
                                ('publisher', '554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312',
                                 'c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f'),
                                ('subscriber', '144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62',
                                 '683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359'))}
                    copy = private / case.name
                    copy.write_text(yaml.safe_dump(document))
                    original_copy = copy.read_bytes()
                    original_software = (private / f'{index}-software.yaml').read_bytes()
                    manifest = {'experiments': {str(case): {'experiment': str(copy),
                                                          }}}
                    with mock.patch.object(yaml_io.Path, 'home', return_value=private):
                        binding = test_utils.canonical_case_mapping(str(case), manifest)
                    self.assertEqual(binding['selection_sha256'],
                                     'sha256:'+hashlib.sha256(case.read_bytes()).hexdigest())
                    prepared = prepare_lock(resolve_experiment(copy))
                    if case.parent.name == 'benchmark_smoke':
                        chain.update(manifest['experiments'])
                        policies.append(prepared.experiment.provider.config['delete_on_exit'])
                        fingerprints.append(prepared.resume_fingerprint)
                    if 'benchmark' in document:
                        self.assertEqual(load_benchmark_runtime(prepared, repo_root=root).procedure_id,
                                         'image_classification')
                        publisher = document['benchmark']['config']['image_pins']['publisher']
                        original = publisher['config_digest']
                        publisher['config_digest'] = 'sha256:'+'f'*64
                        copy.write_text(yaml.safe_dump(document))
                        with mock.patch.object(yaml_io.Path, 'home', return_value=private), \
                                self.assertRaisesRegex(ValueError, 'accepted immutable A3 pair'):
                            test_utils.canonical_case_mapping(str(case), manifest)
                        publisher['config_digest'] = original
                    else:
                        if software_name != 'operational-none':
                            software['software']['modules'][0]['config'].pop('image_pins')
                            (private / f'{index}-software.yaml').write_text(yaml.safe_dump(software))
                            with mock.patch.object(yaml_io.Path, 'home', return_value=private), \
                                    self.assertRaisesRegex(ValueError, 'stock and two Flannel pins'):
                                test_utils.canonical_case_mapping(str(case), manifest)
                    document['infrastructure']['clusters'][0]['resources']['vms']['spec']['cores'] += 1
                    copy.write_text(yaml.safe_dump(document))
                    with self.assertRaisesRegex(ValueError, 'protocol or resources'):
                        test_utils.canonical_case_mapping(str(case), manifest)
                    copy.write_bytes(original_copy)
                    (private / f'{index}-software.yaml').write_bytes(original_software)
            self.assertEqual(policies, [False, False, True])
            self.assertEqual(len(set(fingerprints)), 1)
            test_utils.validate_canonical_admissions(list(chain), {'experiments': chain})
            # A fully valid later admission for another empty base still cannot seed this chain.
            final = next(reversed(chain))
            copy = Path(chain[final]['experiment'])
            document = yaml.safe_load(copy.read_bytes())
            environment_path = private / document['use']['environment']
            environment = yaml.safe_load(environment_path.read_bytes())
            other_base = authority.root / 'other-admitted-base'
            other_base.mkdir(mode=0o711)
            environment['provider']['config']['base_path'] = str(other_base)
            environment_path.write_text(yaml.safe_dump(environment))
            admission_path = authority.root / 'other-admission.json'
            admission_path.write_text(json.dumps({**authority.raw, 'base_path': str(other_base)}))
            admission_path.chmod(0o600)
            # The changed composed environment alone must reject this chain.
            with self.assertRaisesRegex(ValueError, 'one compatible base and admission'):
                test_utils.validate_canonical_admissions(list(chain), {'experiments': chain})

    def test_explicit_manifest_is_closed_and_never_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'manifest.json'
            for document in ('{"include":[],"include":[]}', '{"unexpected":true}',
                             '{"admissions":{"case":{"admission":"/receipt"}}}',
                             '{"admissions":{"case":{"experiment":"relative",'
                             '"admission":"/receipt"}}}'):
                path.write_text(document)
                with self.subTest(document=document), self.assertRaises(ValueError):
                    test_utils.load_test_manifest(str(path))
            with self.assertRaises(OSError):
                test_utils.load_test_manifest(str(path.parent / 'missing.json'))

    def test_retained_producer_snapshot_binds_current_receipt_and_detects_corruption(self):
        fixture = pilot_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        # Use the actual three-leg coordinator fixture, including both retained producers.
        result = fixture.benchmark_continuation(producer='retained', produce_entries=True)
        _events, _root, _state, previous = fixture.continuation
        from input.configuration.resolved_lock import load_lock
        from modules.pilot_execution import read_retained_phase_result
        experiment, _plan = load_lock(previous / 'experiment_lock.json')
        prepared = prepare_lock(experiment)
        receipt = read_retained_phase_result(previous, prepared, run_id=previous.name)
        self.assertNotEqual(receipt['run_id'], json.loads(
            (previous / 'deployment_state.json').read_bytes())['deployment_id'])
        self.assertTrue(result.exists())
        (previous / 'deployment_state.json').write_bytes(b'{}\n')
        with self.assertRaises(ValueError):
            read_retained_phase_result(previous, prepared, run_id=previous.name)

    def test_current_phase_receipt_is_bound_to_exact_uuid_lock_and_teardown(self):
        """A copied same-lock result cannot satisfy another child invocation."""
        fixture = pilot_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        source = fixture.fresh_case(software=False, delete=True)
        prepared = prepare_lock(resolve_experiment(source))
        completed = fixture.invoke(installed_runtime=True, source=source)
        context = {'prepared': prepared, 'invocation': SimpleNamespace(evidence_root=fixture.evidence),
                   'run_id': completed.directory.name,
                   'lock_sha256': 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()}
        path = completed.directory/'phase_leg.json'
        success, reason, binding = test_utils.detect_canonical_success(str(path)+'\n', '', 0, context)
        self.assertTrue(success, reason)
        self.assertEqual(binding['receipt_sha256'],
                         'sha256:'+hashlib.sha256(path.read_bytes()).hexdigest())
        nonce = 'a0000000000040008000000000000001'
        copied = fixture.evidence/nonce
        shutil.copytree(completed.directory, copied)
        for output, changed in ((str(path)+'\n', {**context, 'run_id': nonce}),
                                (str(copied/'phase_leg.json')+'\n', {**context, 'run_id': nonce}),
                                (str(path)+'\n'+str(path)+'\n', context),
                                (str(path)+'\n', {**context, 'lock_sha256': 'sha256:'+'f'*64})):
            with self.subTest(output=output):
                self.assertFalse(test_utils.detect_canonical_success(output, '', 0, changed)[0])
        document = json.loads(path.read_bytes())
        document['deployment_teardown']['status'] = 'failed'
        path.write_text(json.dumps(document, sort_keys=True, separators=(',', ':'))+'\n')
        self.assertFalse(test_utils.detect_canonical_success(str(path)+'\n', '', 0, context)[0])
        failure = test_utils.detect_canonical_success('', 'primary error', 23, context)
        self.assertFalse(failure[0])
        self.assertIn('Exit code 23', failure[1])

    def test_portable_bundle_replays_lock_and_rejects_held_or_corrupt_evidence(self):
        """Generic bundle validation preserves held outcomes and raw artifact hashes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared = empty_fixture.prepared(root)
            nonce = 'a0000000000040008000000000000001'
            directory = root/nonce
            directory.mkdir(mode=0o700)
            (directory/'experiment_lock.json').write_bytes(prepared.serialized)
            (directory/'native.log').write_bytes(b'synthetic observation\n')
            result = bundle_fixture._result()
            result.update(run_id='a0000000-0000-4000-8000-000000000001', procedure_id='empty',
                          lock_sha256='sha256:'+hashlib.sha256(prepared.serialized).hexdigest())
            result['deployment_teardown'] = {'requested': False, 'status': 'not_requested',
                                               'detail': None}
            paths = {'experiment.lock': 'experiment_lock.json', 'native.log': 'native.log'}
            context = {'prepared': prepared, 'invocation': SimpleNamespace(evidence_root=root),
                       'run_id': nonce, 'lock_sha256': result['lock_sha256']}
            path = write_result_bundle(directory, result=result,
                                       expected_artifact_roles=tuple(paths), artifact_paths=paths)
            args = (str(path)+'\n', '', 0, context)
            self.assertTrue(test_utils.detect_canonical_success(*args)[0])
            result['outcome'] = {'status': 'missing_required_data', 'detail': 'clock held'}
            path.unlink()  # Replace this synthetic receipt to exercise held-outcome validation.
            write_result_bundle(directory, result=result,
                                expected_artifact_roles=tuple(paths), artifact_paths=paths)
            self.assertFalse(test_utils.detect_canonical_success(*args)[0])
            (directory/'native.log').write_bytes(b'changed bytes\n')
            self.assertFalse(test_utils.detect_canonical_success(*args)[0])


def _contract_section(details=None):
    return resume_contract.persisted_resume_contract_from_details(details or {"test": "contract"})


def _state_payload(
    phase_completed,
    contract=None,
    machine_data=None,
    created_at="2026-05-20T00:00:01+00:00",
):
    return {
        "schema_version": 2,
        "kind": "ContinuumState",
        "created_at": created_at,
        "phase_completed": phase_completed,
        "resume_contract": contract or _contract_section(),
        "machine_data": machine_data or [{"cloud_names": ["cloud0_test"]}],
    }


def _write_success_artifacts(
    root: Path,
    phase_completed,
    contract=None,
    machine_data=None,
    lock_created_at="2026-05-20T00:00:00+00:00",
    state_created_at="2026-05-20T00:00:01+00:00",
):
    continuum_dir = root / ".continuum"
    continuum_dir.mkdir(parents=True)
    contract = contract or _contract_section()
    (continuum_dir / "experiment_lock.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "kind": "ContinuumExperimentLock",
                "created_at": lock_created_at,
                "resume_contract": contract,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (continuum_dir / "state.json").write_text(
        json.dumps(
            _state_payload(
                phase_completed,
                contract=contract,
                machine_data=machine_data,
                created_at=state_created_at,
            )
        ),
        encoding="utf-8",
    )


def _network_result_entries(timestamp=NETWORK_RESULTS_TIMESTAMP):
    pair = {
        "source": "cloud",
        "target": "endpoint",
        "source_ssh": "cloud0@192.0.2.1",
        "target_ip": "10.0.0.2",
        "expected_latency_ms": 45.0,
        "expected_throughput_mbps": 7.21,
    }
    latency_command = [
        "netperf",
        "-H",
        pair["target_ip"],
        "-t",
        "TCP_RR",
        "--",
        "-O",
        "min_latency,mean_latency,max_latency,stddev_latency,"
        "transaction_rate,p50_latency,p90_latency,p99_latency",
    ]
    return [
        {
            "kind": "ContinuumNetperfRun",
            "schema_version": 1,
            "timestamp": timestamp,
            "planned_pairs": [pair],
        },
        {
            "kind": "ContinuumNetperfInvocation",
            "schema_version": 1,
            "timestamp": timestamp,
            **pair,
            "direction": "latency",
            "command": latency_command,
            "output": "1000,90000,100000,1000,25,85000,95000,100000",
            "error": "",
        },
        {
            "kind": "ContinuumNetperfInvocation",
            "schema_version": 1,
            "timestamp": timestamp,
            **pair,
            "direction": "throughput",
            "command": ["netperf", "-H", pair["target_ip"], "-t", "TCP_STREAM"],
            "output": "7.50",
            "error": "",
        },
    ]


def _write_network_results(root: Path, timestamp=NETWORK_RESULTS_TIMESTAMP, entries=None):
    results_dir = root / ".continuum" / "logs" / "network_validation"
    results_dir.mkdir(parents=True, exist_ok=True)
    results_path = results_dir / ("netperf_results_%s.ndjson" % (timestamp,))
    if entries is None:
        entries = _network_result_entries(timestamp)
    with results_path.open("w", encoding="utf-8") as filep:
        for entry in entries:
            filep.write(json.dumps(entry) + "\n")
    return results_path


def _run_log_stdout(timestamp=NETWORK_RESULTS_TIMESTAMP):
    return "Logging has been enabled. Writing to stdout and file %s_infra_only.log\n" % (
        timestamp,
    )


def _write_benchmark_metrics(root: Path, latency_value="12.5"):
    results_dir = root / ".continuum" / "logs" / "benchmark"
    results_dir.mkdir(parents=True, exist_ok=True)
    table_path = results_dir / "2026-05-21_15-30-42_classify_01_ENDPOINT_OUTPUT.csv"
    table_path.write_text(
        "endpoint_id,latency_avg (ms)\n0,%s\n" % (latency_value,),
        encoding="utf-8",
    )
    manifest_path = results_dir / "2026-05-21_15-30-42_classify_metrics_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "ContinuumBenchmarkMetrics",
                "timestamp": "2026-05-21_15:30:42",
                "stage_id": "classify",
                "stage_type": "image_classification",
                "tables": [
                    {
                        "label": "ENDPOINT OUTPUT",
                        "path": str(table_path),
                        "columns": ["endpoint_id", "latency_avg (ms)"],
                        "rows": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return manifest_path


class E2ETestUtilsYamlTests(unittest.TestCase):
    class _FakeHostIpSocket:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def connect(self, _target):
            return None

        def getsockname(self):
            return ("127.0.0.1", 5000)

    def setUp(self):
        self._socket_patcher = unittest.mock.patch(
            "input.configuration.runtime_module_loader.socket_lib.socket",
            side_effect=lambda *_args, **_kwargs: self._FakeHostIpSocket(),
        )
        self._socket_patcher.start()

    def tearDown(self):
        self._socket_patcher.stop()

    def _write_yaml(self, path: Path, payload: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as filep:
            yaml.safe_dump(payload, filep, sort_keys=False)

    def test_discover_config_files_only_returns_yaml(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "a.yaml").write_text("kind: ContinuumExperiment\n", encoding="utf-8")
            (root / "b.yml").write_text("kind: ContinuumExperiment\n", encoding="utf-8")
            (root / "legacy.cfg").write_text("[infrastructure]\n", encoding="utf-8")

            discovered = test_utils.discover_config_files([tempdir], [])
            self.assertIn(str(root / "a.yaml"), discovered)
            self.assertIn(str(root / "b.yml"), discovered)
            self.assertNotIn(str(root / "legacy.cfg"), discovered)

    def test_parse_config_simple_rejects_non_yaml(self):
        with tempfile.TemporaryDirectory() as tempdir:
            cfg_path = Path(tempdir) / "legacy.cfg"
            cfg_path.write_text("[infrastructure]\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                test_utils.parse_config_simple(str(cfg_path))

    def test_parse_yaml_experiment_resolves_profiles(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_yaml(
                root / "env.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumEnvironment",
                    "provider": {
                        "name": "qemu",
                        "config": {
                            "base_path": tempdir,
                            "cpu_pin": True,
                            "external_physical_machines": ["alice@node1"],
                            "ip": {"middle": 120, "middle_base": 99},
                        },
                    },
                },
            )
            self._write_yaml(
                root / "sw.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumSoftware",
                    "software": {
                        "modules": [
                            {
                                "id": "kubeedge-main",
                                "type": "kubeedge",
                                "assign_to": {"match": {"cluster": "cloud-1"}},
                                "config": {"kube_version": "v1.27.0"},
                            }
                        ]
                    },
                },
            )
            self._write_yaml(
                root / "exp.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumExperiment",
                    "use": {"environment": "env", "software": "sw"},
                    "run": {"targets": ["infrastructure", "software", "application"]},
                    "infrastructure": {
                        "clusters": [
                            {
                                "id": "cloud-1",
                                "tier": "cloud",
                                "resources": {"vms": {"count": 1, "spec": {"cores": 4}}},
                            },
                            {
                                "id": "edge-1",
                                "tier": "edge",
                                "resources": {"vms": {"count": 2, "spec": {"cores": 2}}},
                            },
                            {
                                "id": "endpoint-1",
                                "tier": "endpoint",
                                "resources": {"vms": {"count": 1, "spec": {"cores": 1}}},
                            },
                        ]
                    },
                    "benchmark": {
                        "pipeline": [
                            {
                                "id": "stage-1",
                                "type": "generator",
                                "assign_to": {"match": {"cluster": "cloud-1"}},
                                "tags": {"benchmark.role": "generator"},
                                "config": {},
                            }
                        ]
                    },
                },
            )

            parsed = test_utils.parse_config_simple(str(root / "exp.yaml"))
            self.assertEqual(parsed["infrastructure"]["provider"], "qemu")
            self.assertEqual(parsed["benchmark"]["resource_manager"], "kubeedge")
            self.assertFalse(parsed["infrastructure"]["infra_only"])
            self.assertEqual(parsed["infrastructure"]["middleIP"], 120)
            self.assertEqual(parsed["infrastructure"]["middleIP_base"], 99)
            self.assertEqual(parsed["infrastructure"]["external_physical_machines"], "alice@node1")

    def test_parse_yaml_lock_uses_normalized_config(self):
        with tempfile.TemporaryDirectory() as tempdir:
            lock_path = Path(tempdir) / "lock.yaml"
            self._write_yaml(
                lock_path,
                {
                    "schema_version": 1,
                    "kind": "ContinuumExperimentLock",
                    "normalized_config": {
                        "run": {"targets": ["software"]},
                        "infrastructure": {
                            "clusters": [
                                {
                                    "id": "cloud-1",
                                    "tier": "cloud",
                                    "resources": {"vms": {"count": 1, "spec": {"cores": 4}}},
                                }
                            ]
                        },
                        "provider": {"name": "qemu", "config": {"base_path": tempdir}},
                        "software": {
                            "modules": [
                                {
                                    "id": "k8s-main",
                                    "type": "kubernetes",
                                    "assign_to": {"match": {"cluster": "cloud-1"}},
                                    "config": {},
                                }
                            ]
                        },
                    },
                },
            )
            parsed = test_utils.parse_config_simple(str(lock_path))
            self.assertFalse(parsed["infrastructure"]["infra_only"])
            self.assertTrue(parsed["benchmark"]["resource_manager_only"])
            self.assertEqual(parsed["benchmark"]["resource_manager"], "kubernetes")

    def test_override_experiment_parameters_generates_lock_payload(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_yaml(
                root / "env.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumEnvironment",
                    "provider": {"name": "qemu", "config": {"base_path": tempdir}},
                },
            )
            self._write_yaml(
                root / "sw.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumSoftware",
                    "software": {
                        "modules": [
                            {
                                "id": "k8s-main",
                                "type": "kubernetes",
                                "assign_to": {"match": {"cluster": "cloud-1"}},
                                "config": {},
                            }
                        ]
                    },
                },
            )
            self._write_yaml(
                root / "exp.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumExperiment",
                    "use": {"environment": "env", "software": "sw"},
                    "run": {"targets": ["infrastructure", "software"]},
                    "infrastructure": {
                        "clusters": [
                            {
                                "id": "cloud-1",
                                "tier": "cloud",
                                "resources": {"vms": {"count": 1, "spec": {"cores": 4}}},
                            }
                        ]
                    },
                },
            )

            temp_path = test_utils.override_config_parameters(
                str(root / "exp.yaml"),
                base_path="/tmp/new-base/",
                middle_ip=111,
                middle_ip_base=96,
                external_physical_machines="alice@node1,bob@node2",
            )
            try:
                payload = yaml.safe_load(Path(temp_path).read_text(encoding="utf-8"))
                self.assertEqual(payload["kind"], "ContinuumExperimentLock")
                provider_cfg = payload["normalized_config"]["provider"]["config"]
                self.assertEqual(provider_cfg["base_path"], "/tmp/new-base")
                self.assertEqual(provider_cfg["ip"]["middle"], 111)
                self.assertEqual(provider_cfg["ip"]["middle_base"], 96)
                self.assertEqual(
                    provider_cfg["external_physical_machines"],
                    ["alice@node1", "bob@node2"],
                )
            finally:
                Path(temp_path).unlink(missing_ok=True)

    def test_override_experiment_parameters_emits_parser_valid_lock(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_yaml(
                root / "env.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumEnvironment",
                    "provider": {"name": "qemu", "config": {"base_path": tempdir}},
                },
            )
            self._write_yaml(
                root / "sw.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumSoftware",
                    "software": {
                        "modules": [
                            {
                                "id": "infra-only",
                                "type": "none",
                                "assign_to": {"match": {"cluster": "cloud-1"}},
                                "config": {},
                            }
                        ]
                    },
                },
            )
            self._write_yaml(
                root / "exp.yaml",
                {
                    "schema_version": 1,
                    "kind": "ContinuumExperiment",
                    "use": {"environment": "env", "software": "sw"},
                    "run": {"targets": ["infrastructure"]},
                    "infrastructure": {
                        "clusters": [
                            {
                                "id": "cloud-1",
                                "tier": "cloud",
                                "resources": {"vms": {"count": 1, "spec": {"cores": 2}}},
                            }
                        ]
                    },
                },
            )

            temp_path = test_utils.override_config_parameters(
                str(root / "exp.yaml"),
                base_path=str(root / "override-base"),
            )
            try:
                parsed = yaml_parser.start(ArgumentParser(prog="override-lock-parse"), temp_path)
                self.assertEqual(
                    parsed["infrastructure"]["base_path"],
                    str((root / "override-base").resolve()),
                )
            finally:
                Path(temp_path).unlink(missing_ok=True)

    def test_detect_success_requires_experiment_lock_and_state_phase(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "software")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": True,
                },
            }
            success, reason = test_utils.detect_success(
                stdout=(
                    "Logging has been enabled. Writing to stdout and file "
                    "/tmp/run/.continuum/logs/2026-05-21_15:30:42_cloud_kubernetes_classify.log\n"
                    "ssh cloud0@192.168.0.10 -i /tmp/test_key\n"
                ),
                stderr="",
                exit_code=0,
                config=config,
                success_config={},
            )

            self.assertTrue(success)
            self.assertIn("experiment_lock_written", reason)
            self.assertIn("state_phase=software", reason)
            self.assertIn("resume_contract_match", reason)

    def test_detect_success_requires_integer_lock_and_state_versions(self):
        """Reject malformed artifact versions with all lock/state checks enabled."""
        for artifact, valid_version in (("experiment_lock.yaml", 1), ("state.json", 2)):
            for label, version in (
                ("missing", None), ("null", None), ("string", str(valid_version)),
                ("boolean", True), ("float", float(valid_version)), ("unsupported", 99),
            ):
                with self.subTest(artifact=artifact, case=label):
                    with tempfile.TemporaryDirectory() as tempdir:
                        root = Path(tempdir)
                        _write_success_artifacts(root, "software")
                        config = {
                            "infrastructure": {"base_path": tempdir, "infra_only": False},
                            "benchmark": {"resource_manager_only": True},
                        }
                        criteria = {
                            "require_experiment_lock": True,
                            "require_state_file": True,
                            "require_state_phase": True,
                            "require_resume_contract": True,
                        }
                        args = {
                            "stdout": "ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                            "stderr": "", "exit_code": 0,
                            "config": config, "success_config": criteria,
                        }
                        self.assertTrue(test_utils.detect_success(**args)[0])
                        path = root / ".continuum" / artifact
                        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
                        if label == "missing":
                            del payload["schema_version"]
                        else:
                            payload["schema_version"] = version
                        if artifact.endswith(".json"):
                            path.write_text(json.dumps(payload), encoding="utf-8")
                        else:
                            self._write_yaml(path, payload)
                        success, reason = test_utils.detect_success(**args)
                        self.assertFalse(success)
                        self.assertIn("schema mismatch", reason)
                        self.assertEqual(
                            test_utils.classify_test_failure({
                                "success": False, "success_reason": reason,
                            }),
                            "state_schema_mismatch",
                        )

    def test_detect_success_accepts_application_phase(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "application")

            config = {
                "timestamp": "2026-05-21_15:30:42",
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={},
            )

            self.assertTrue(success)
            self.assertIn("state_phase=application", reason)

    def test_detect_success_requires_configured_benchmark_evidence(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "application")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            stdout = "\n".join(
                [
                    "ssh cloud0@192.168.0.10 -i /tmp/test_key",
                    "Benchmark has been finished, prepare results",
                    "ENDPOINT OUTPUT",
                    "latency_avg (ms)",
                ]
            )
            success, reason = test_utils.detect_success(
                stdout=stdout,
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_stdout_markers": [
                        "Benchmark has been finished, prepare results",
                        "ENDPOINT OUTPUT",
                        "latency_avg (ms)",
                    ],
                },
            )

            self.assertTrue(success)
            self.assertIn("benchmark_evidence_found", reason)

    def test_detect_success_rejects_missing_benchmark_evidence(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "application")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout=(
                    "ssh cloud0@192.168.0.10 -i /tmp/test_key\n"
                    "Benchmark has been finished, prepare results\n"
                ),
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_stdout_markers": [
                        "Benchmark has been finished, prepare results",
                        "ENDPOINT OUTPUT",
                        "latency_avg (ms)",
                    ],
                },
            )

            self.assertFalse(success)
            self.assertIn(
                "Benchmark evidence missing: ENDPOINT OUTPUT, latency_avg (ms)",
                reason,
            )

    def test_detect_success_requires_benchmark_metric_table_rows(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "application")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            stdout = "\n".join(
                [
                    "ssh cloud0@192.168.0.10 -i /tmp/test_key",
                    "[2026-05-21 path:1 - f() ] ENDPOINT OUTPUT",
                    "[2026-05-21 path:1 - f() ] endpoint_id  latency_avg (ms)",
                    "[2026-05-21 path:1 - f() ]           0             12.5",
                ]
            )
            success, reason = test_utils.detect_success(
                stdout=stdout,
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_stdout_metric_tables": [
                        {
                            "label": "ENDPOINT OUTPUT",
                            "columns": ["latency_avg (ms)"],
                            "min_rows": 1,
                        }
                    ],
                },
            )

            self.assertTrue(success)
            self.assertIn("benchmark_metric_tables_found", reason)

    def test_detect_success_rejects_benchmark_metric_table_without_rows(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "application")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            stdout = "\n".join(
                [
                    "ssh cloud0@192.168.0.10 -i /tmp/test_key",
                    "ENDPOINT OUTPUT",
                    "endpoint_id  latency_avg (ms)",
                ]
            )
            success, reason = test_utils.detect_success(
                stdout=stdout,
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_stdout_metric_tables": [
                        {
                            "label": "ENDPOINT OUTPUT",
                            "columns": ["latency_avg (ms)"],
                            "min_rows": 1,
                        }
                    ],
                },
            )

            self.assertFalse(success)
            self.assertIn("Benchmark metric evidence missing rows for ENDPOINT OUTPUT", reason)

    def test_detect_success_requires_benchmark_metric_artifacts(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(root, "application")
            manifest_path = _write_benchmark_metrics(root)

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_benchmark_metric_artifacts": [
                        {
                            "label": "ENDPOINT OUTPUT",
                            "columns": ["latency_avg (ms)"],
                            "numeric_columns": ["latency_avg (ms)"],
                            "min_rows": 1,
                            "stat_assertions": [
                                {
                                    "column": "latency_avg (ms)",
                                    "min": 0.0,
                                    "max": 100.0,
                                    "mean_min": 0.0,
                                    "mean_max": 100.0,
                                }
                            ],
                        }
                    ],
                },
            )

            self.assertTrue(success)
            self.assertIn("benchmark_metric_artifacts=%s" % (manifest_path,), reason)

    def test_detect_success_requires_integer_metric_manifest_version(self):
        """Reject wrong version types in otherwise successful benchmark evidence."""
        for label, version in (
            ("missing", None), ("null", None), ("string", "1"),
            ("boolean", True), ("float", 1.0), ("unsupported", 2),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tempdir:
                    root = Path(tempdir)
                    _write_success_artifacts(root, "application")
                    path = _write_benchmark_metrics(root)
                    args = {
                        "stdout": "ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                        "stderr": "", "exit_code": 0,
                        "config": {
                            "timestamp": "2026-05-21_15:30:42",
                            "infrastructure": {"base_path": tempdir, "infra_only": False},
                            "benchmark": {"resource_manager_only": False},
                        },
                        "success_config": {
                            "required_benchmark_metric_artifacts": [{
                                "label": "ENDPOINT OUTPUT",
                                "columns": ["latency_avg (ms)"],
                                "numeric_columns": ["latency_avg (ms)"],
                                "min_rows": 1,
                            }],
                        },
                    }
                    self.assertTrue(test_utils.detect_success(**args)[0])
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    if label == "missing":
                        del payload["schema_version"]
                    else:
                        payload["schema_version"] = version
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    success, reason = test_utils.detect_success(**args)
                    self.assertFalse(success)
                    self.assertIn("unsupported schema_version", reason)
                    self.assertEqual(
                        test_utils.classify_test_failure({
                            "success": False, "success_reason": reason,
                        }),
                        "invalid_benchmark_metric_artifact",
                    )

    def test_detect_success_rejects_invalid_benchmark_metric_artifact_value(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(root, "application")
            _write_benchmark_metrics(root, latency_value="not-a-number")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_benchmark_metric_artifacts": [
                        {
                            "label": "ENDPOINT OUTPUT",
                            "columns": ["latency_avg (ms)"],
                            "numeric_columns": ["latency_avg (ms)"],
                            "min_rows": 1,
                        }
                    ],
                },
            )

            self.assertFalse(success)
            self.assertIn("Benchmark metric artifact invalid", reason)

    def test_detect_success_rejects_benchmark_metric_artifact_stat_bounds(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(root, "application")
            _write_benchmark_metrics(root, latency_value="12.5")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "required_benchmark_metric_artifacts": [
                        {
                            "label": "ENDPOINT OUTPUT",
                            "columns": ["latency_avg (ms)"],
                            "numeric_columns": ["latency_avg (ms)"],
                            "min_rows": 1,
                            "stat_assertions": [
                                {
                                    "column": "latency_avg (ms)",
                                    "max": 10.0,
                                }
                            ],
                        }
                    ],
                },
            )

            self.assertFalse(success)
            self.assertIn("Benchmark metric artifact statistic failed", reason)

    def test_detect_success_skips_benchmark_evidence_for_non_application_leg(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "infrastructure")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="",
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "require_ssh_output": False,
                    "required_stdout_markers": [
                        "Benchmark has been finished, prepare results",
                    ],
                },
            )

            self.assertTrue(success)
            self.assertNotIn("benchmark_evidence_found", reason)

    def test_detect_success_validates_network_results_for_network_suite(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(root, "infrastructure")
            results_path = _write_network_results(root)

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout=_run_log_stdout(),
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "infra_only_override": {
                        "require_ssh_output": False,
                        "require_network_validation_results": True,
                    }
                },
            )

            self.assertTrue(success)
            self.assertIn("network_validation_results=%s" % (results_path,), reason)

    def test_detect_success_rejects_older_network_results_when_current_is_missing(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(root, "infrastructure")
            older_path = _write_network_results(root, timestamp="2026-05-20_15:30:42")
            current_path = older_path.parent / (
                "netperf_results_%s.ndjson" % (NETWORK_RESULTS_TIMESTAMP,)
            )

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout=_run_log_stdout(),
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "infra_only_override": {
                        "require_ssh_output": False,
                        "require_network_validation_results": True,
                    }
                },
            )

            self.assertFalse(success)
            self.assertIn("Network validation artifact missing", reason)
            self.assertIn(str(current_path), reason)
            self.assertNotIn(str(older_path), reason)

    def test_network_validation_fails_when_current_run_timestamp_is_unknown(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_network_results(root)
            config = {"infrastructure": {"base_path": tempdir}}

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("current run timestamp could not be determined", reason)

    def test_network_validation_prefers_explicit_config_timestamp(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            results_path = _write_network_results(root)
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(
                config,
                stdout=_run_log_stdout("2026-05-20_15:30:42"),
            )

            self.assertTrue(success)
            self.assertIn(str(results_path), reason)

    def test_network_validation_rejects_entry_with_missing_timestamp(self):
        with tempfile.TemporaryDirectory() as tempdir:
            entries = _network_result_entries()
            entries[0].pop("timestamp")
            _write_network_results(Path(tempdir), entries=entries)
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("Network validation artifact invalid", reason)
            self.assertIn("run header is missing fields: timestamp", reason)

    def test_network_validation_rejects_entry_with_wrong_timestamp(self):
        with tempfile.TemporaryDirectory() as tempdir:
            entries = _network_result_entries()
            entries[0]["timestamp"] = "2026-05-20_15:30:42"
            _write_network_results(Path(tempdir), entries=entries)
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("run header timestamp '2026-05-20_15:30:42'", reason)
            self.assertIn("current run timestamp %r" % (NETWORK_RESULTS_TIMESTAMP,), reason)

    def test_network_validation_rejects_mixed_current_and_stale_timestamps(self):
        with tempfile.TemporaryDirectory() as tempdir:
            entries = _network_result_entries()
            entries[2]["timestamp"] = "2026-05-20_15:30:42"
            _write_network_results(Path(tempdir), entries=entries)
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("record 3 invocation timestamp '2026-05-20_15:30:42'", reason)

    def test_network_validation_rejects_non_mapping_entry_clearly(self):
        with tempfile.TemporaryDirectory() as tempdir:
            entries = _network_result_entries()
            entries.append(["malformed"])
            _write_network_results(Path(tempdir), entries=entries)
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("record 4 invocation must be a mapping", reason)

    def test_network_validation_rejects_empty_current_run_artifact(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_network_results(Path(tempdir), entries=[])
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("no network result records found", reason)

    def test_network_validation_preserves_profile_failures(self):
        with tempfile.TemporaryDirectory() as tempdir:
            entries = _network_result_entries()
            entries[1]["output"] = "1000,140000,150000,1000,25,135000,145000,150000"
            entries[2]["output"] = "30.00"
            _write_network_results(Path(tempdir), entries=entries)
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("Network validation profile mismatch", reason)
            self.assertIn("latency", reason)
            self.assertIn("throughput", reason)

    def test_network_validation_classifies_malformed_json_as_invalid(self):
        with tempfile.TemporaryDirectory() as tempdir:
            results_path = _write_network_results(Path(tempdir))
            with results_path.open("a", encoding="utf-8") as filep:
                filep.write('{"broken":\n')
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("Network validation artifact invalid", reason)
            self.assertIn("line 4", reason)

    def test_network_validation_reports_exact_current_artifact_as_unreadable(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_network_results(Path(tempdir))
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }
            verifier = test_utils._load_verify_network_profiles()

            with mock.patch.object(verifier, "load_results", side_effect=OSError("denied")):
                success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("Network validation artifact unreadable", reason)
            self.assertIn("denied", reason)

    def test_network_validation_rejects_non_utf8_current_artifact_as_unreadable(self):
        with tempfile.TemporaryDirectory() as tempdir:
            results_path = _write_network_results(Path(tempdir))
            results_path.write_bytes(b"\xff")
            config = {
                "timestamp": NETWORK_RESULTS_TIMESTAMP,
                "infrastructure": {"base_path": tempdir},
            }

            success, reason = test_utils.verify_network_validation_results(config)

            self.assertFalse(success)
            self.assertIn("Network validation artifact unreadable", reason)
            self.assertIn("utf-8", reason)

    def test_detect_success_allows_successful_ansible_retry_noise(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "infrastructure")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="FAILED - RETRYING: [node]: Install package\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={"require_ssh_output": False},
            )

            self.assertTrue(success)
            self.assertIn("exit_code=0", reason)

    def test_detect_success_rejects_fatal_ansible_stdout(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "infrastructure")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="fatal: [node]: FAILED! => msg=boom\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={"require_ssh_output": False},
            )

            self.assertFalse(success)
            self.assertEqual(reason, "Ansible reported FAILED in stdout despite exit_code=0")

    def test_detect_success_rejects_missing_lock_file(self):
        with tempfile.TemporaryDirectory() as tempdir:
            continuum_dir = Path(tempdir) / ".continuum"
            continuum_dir.mkdir(parents=True)
            (continuum_dir / "state.json").write_text(
                json.dumps(_state_payload("infrastructure")),
                encoding="utf-8",
            )

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="",
                stderr="",
                exit_code=0,
                config=config,
                success_config={
                    "require_ssh_output": False,
                },
            )

            self.assertFalse(success)
            self.assertIn("Experiment lock file missing", reason)

    def test_detect_success_rejects_wrong_state_phase(self):
        with tempfile.TemporaryDirectory() as tempdir:
            _write_success_artifacts(Path(tempdir), "infrastructure")

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": False,
                },
                "benchmark": {
                    "resource_manager_only": True,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                stderr="",
                exit_code=0,
                config=config,
                success_config={},
            )

            self.assertFalse(success)
            self.assertIn("expected 'software'", reason)

    def test_detect_success_rejects_legacy_state_schema(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            continuum_dir = root / ".continuum"
            continuum_dir.mkdir(parents=True)
            contract = _contract_section()
            (continuum_dir / "experiment_lock.yaml").write_text(
                yaml.safe_dump(
                    {
                        "schema_version": 1,
                        "kind": "ContinuumExperimentLock",
                        "resume_contract": contract,
                    }
                ),
                encoding="utf-8",
            )
            (continuum_dir / "state.json").write_text(
                json.dumps({"phase_completed": "infrastructure"}),
                encoding="utf-8",
            )

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="",
                stderr="",
                exit_code=0,
                config=config,
                success_config={"require_ssh_output": False},
            )

            self.assertFalse(success)
            self.assertIn("State schema mismatch", reason)

    def test_detect_success_rejects_resume_contract_mismatch(self):
        with tempfile.TemporaryDirectory() as tempdir:
            lock_contract = _contract_section({"test": "lock"})
            state_contract = _contract_section({"test": "state"})
            root = Path(tempdir)
            continuum_dir = root / ".continuum"
            continuum_dir.mkdir(parents=True)
            (continuum_dir / "experiment_lock.yaml").write_text(
                yaml.safe_dump(
                    {
                        "schema_version": 1,
                        "kind": "ContinuumExperimentLock",
                        "resume_contract": lock_contract,
                    }
                ),
                encoding="utf-8",
            )
            (continuum_dir / "state.json").write_text(
                json.dumps(_state_payload("infrastructure", contract=state_contract)),
                encoding="utf-8",
            )

            config = {
                "infrastructure": {
                    "base_path": tempdir,
                    "infra_only": True,
                },
                "benchmark": {
                    "resource_manager_only": False,
                },
            }
            success, reason = test_utils.detect_success(
                stdout="",
                stderr="",
                exit_code=0,
                config=config,
                success_config={"require_ssh_output": False},
            )

            self.assertFalse(success)
            self.assertIn("Resume contract mismatch", reason)

    @staticmethod
    def _qemu_delete_config(base_path):
        return {
            "infrastructure": {
                "base_path": base_path,
                "delete_on_exit": True,
                "infra_only": False,
                "provider": "qemu",
            },
            "benchmark": {"resource_manager_only": False},
        }

    @staticmethod
    def _owner_state(name="local", is_local=True, domains=None):
        return {
            "name": name,
            "is_local": is_local,
            "cloud_controller_names": [],
            "cloud_names": domains or ["cloud0_test"],
            "edge_names": [],
            "endpoint_names": [],
            "base_names": [],
        }

    def test_qemu_delete_without_optional_flag_uses_state_machine_data(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            machine_data = [self._owner_state(domains=["cloud0_current"])]
            _write_success_artifacts(root, "application", machine_data=machine_data)
            config = self._qemu_delete_config(tempdir)
            state_payload = json.loads(
                (root / ".continuum" / "state.json").read_text(encoding="utf-8")
            )

            with mock.patch.object(
                test_utils,
                "verify_qemu_teardown",
                return_value=(True, "teardown_verified"),
            ) as verify_mock:
                success, reason = test_utils.detect_success(
                    stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                    stderr="",
                    exit_code=0,
                    config=config,
                    success_config={
                        "require_ssh_output": False,
                        "require_experiment_lock": False,
                        "require_state_file": False,
                        "require_state_phase": False,
                        "require_resume_contract": False,
                        "require_teardown": False,
                    },
                )

            self.assertTrue(success)
            self.assertIn("teardown_evidence_current_run", reason)
            self.assertIn("teardown_verified", reason)
            verify_mock.assert_called_once_with(config, state_payload)

    def test_qemu_delete_rejects_older_same_contract_state_from_previous_run(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(
                root,
                "application",
                machine_data=[self._owner_state()],
                lock_created_at="2026-05-20T00:00:02+00:00",
                state_created_at="2026-05-20T00:00:01+00:00",
            )
            config = self._qemu_delete_config(tempdir)

            with mock.patch.object(test_utils, "verify_qemu_teardown") as verify_mock:
                success, reason = test_utils.detect_success(
                    stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                    stderr="",
                    exit_code=0,
                    config=config,
                    success_config={},
                )

            self.assertFalse(success)
            self.assertIn("state.created_at predates", reason)
            verify_mock.assert_not_called()

    def test_qemu_delete_rejects_malformed_or_naive_evidence_timestamps(self):
        cases = (
            ("missing lock", None, "2026-05-20T00:00:01+00:00"),
            ("malformed lock", "not-a-timestamp", "2026-05-20T00:00:01+00:00"),
            ("naive lock", "2026-05-20T00:00:00", "2026-05-20T00:00:01+00:00"),
            ("missing state", "2026-05-20T00:00:00+00:00", None),
            ("malformed state", "2026-05-20T00:00:00+00:00", "not-a-timestamp"),
            ("naive state", "2026-05-20T00:00:00+00:00", "2026-05-20T00:00:01"),
        )
        for label, lock_created_at, state_created_at in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tempdir:
                root = Path(tempdir)
                _write_success_artifacts(
                    root,
                    "application",
                    machine_data=[self._owner_state()],
                    lock_created_at=lock_created_at,
                    state_created_at=state_created_at,
                )
                config = self._qemu_delete_config(tempdir)

                with mock.patch.object(test_utils, "verify_qemu_teardown") as verify_mock:
                    success, reason = test_utils.detect_success(
                        stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                        stderr="",
                        exit_code=0,
                        config=config,
                        success_config={},
                    )

                self.assertFalse(success)
                self.assertIn("timestamp", reason)
                verify_mock.assert_not_called()

    def test_qemu_delete_fails_when_expected_domain_remains(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(
                root,
                "application",
                machine_data=[self._owner_state()],
            )
            config = self._qemu_delete_config(tempdir)

            with mock.patch.object(
                test_utils.Machine,
                "process",
                return_value=[(["cloud0_test"], [])],
            ):
                success, reason = test_utils.detect_success(
                    stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                    stderr="",
                    exit_code=0,
                    config=config,
                    success_config={},
                )

            self.assertFalse(success)
            self.assertIn("VM domain(s) still present on local: cloud0_test", reason)

    def test_qemu_delete_passes_when_expected_domains_are_absent(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(
                root,
                "application",
                machine_data=[self._owner_state()],
            )
            config = self._qemu_delete_config(tempdir)

            with mock.patch.object(
                test_utils.Machine,
                "process",
                return_value=[([], [])],
            ):
                success, reason = test_utils.detect_success(
                    stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                    stderr="",
                    exit_code=0,
                    config=config,
                    success_config={"require_teardown": False},
                )

            self.assertTrue(success)
            self.assertIn("teardown_verified", reason)

    def test_non_qemu_delete_preserves_explicitly_disabled_artifact_criteria(self):
        criteria = {
            "require_ssh_output": False,
            "require_experiment_lock": False,
            "require_state_file": False,
            "require_state_phase": False,
            "require_resume_contract": False,
            "require_teardown": False,
        }
        for provider in ("aws", "gcp"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tempdir:
                config = self._qemu_delete_config(tempdir)
                config["infrastructure"]["provider"] = provider

                with mock.patch.object(test_utils, "verify_qemu_teardown") as verify_mock:
                    success, reason = test_utils.detect_success(
                        stdout="",
                        stderr="",
                        exit_code=0,
                        config=config,
                        success_config=criteria,
                    )

                self.assertTrue(success)
                self.assertEqual(reason, "Success: exit_code=0")
                verify_mock.assert_not_called()

    def test_explicit_require_teardown_behavior_remains_enabled(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(
                root,
                "application",
                machine_data=[self._owner_state()],
            )
            config = self._qemu_delete_config(tempdir)

            with mock.patch.object(
                test_utils,
                "verify_qemu_teardown",
                return_value=(True, "teardown_verified"),
            ) as verify_mock:
                success, reason = test_utils.detect_success(
                    stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                    stderr="",
                    exit_code=0,
                    config=config,
                    success_config={"require_teardown": True},
                )

            self.assertTrue(success)
            self.assertIn("teardown_verified", reason)
            verify_mock.assert_called_once()

    def test_retained_qemu_skips_teardown_verification(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            _write_success_artifacts(root, "application")
            config = self._qemu_delete_config(tempdir)
            config["infrastructure"]["delete_on_exit"] = False

            with mock.patch.object(test_utils, "verify_qemu_teardown") as verify_mock:
                success, reason = test_utils.detect_success(
                    stdout="ssh cloud0@192.168.0.10 -i /tmp/test_key\n",
                    stderr="",
                    exit_code=0,
                    config=config,
                    success_config={"require_teardown": False},
                )

            self.assertTrue(success)
            self.assertNotIn("teardown_verified", reason)
            verify_mock.assert_not_called()

    def test_qemu_teardown_verification_isolates_domains_by_physical_owner(self):
        config = self._qemu_delete_config("/tmp/not-used")
        state_payload = {
            "machine_data": [
                self._owner_state(domains=["local-domain"]),
                self._owner_state(
                    name="operator@external.invalid",
                    is_local=False,
                    domains=["external-domain"],
                ),
            ]
        }
        calls = []

        def owner_aware_result(machine, _config, command, timeout_seconds=None):
            calls.append((machine.name, command, timeout_seconds))
            if machine.is_local:
                return [(["external-domain"], [])]
            return [(["local-domain"], [])]

        with mock.patch.object(test_utils.Machine, "process_on_owner", autospec=True) as process_mock:
            process_mock.side_effect = owner_aware_result
            success, reason = test_utils.verify_qemu_teardown(config, state_payload)

        self.assertTrue(success)
        self.assertEqual(reason, "teardown_verified")
        self.assertEqual(
            calls,
            [
                ("local", ["virsh", "--connect", "qemu:///system", "list", "--all", "--name"],
                 30),
                (
                    "operator@external.invalid",
                    ["virsh", "--connect", "qemu:///system", "list", "--all", "--name"],
                    30,
                ),
            ],
        )

    def test_qemu_cleanup_and_verifier_use_system_inventory(self):
        """Exercise provider and verifier for both owner transports."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            virsh = root / "virsh"
            virsh.write_text(
                """#!/bin/sh
[ "$1" = --connect ] && [ "$2" = qemu:///system ] || exit 0
shift 2
case "$1" in
  list) case "$*" in *--name) cut -d" " -f2 "$DOMAINS";;
                      *) cut -d" " -f1 "$DOMAINS";; esac ;;
  dumpxml) n=$(awk -v id="$2" '$1 == id { print $2 }' "$DOMAINS")
    printf '<domain><name>%s</name><uuid>%s</uuid><devices>' "$n" "$2"
    printf '<disk type="file"><source file="%s/%s.qcow2"/><target dev="vda"/></disk>' "$IMAGES" "$n"
    printf '<disk type="file"><source file="%s/user_data_%s.img"/><target dev="vdb"/></disk>' "$IMAGES" "$n"
    printf '</devices></domain>' ;;
  domuuid) awk -v name="$2" '$2 == name { print $1 }' "$DOMAINS" ;;
  destroy) sed -i "/^$2 /d" "$DOMAINS" ;;
  *) exit 2 ;;
esac
""",
                encoding="utf-8",
            )
            ssh = root / "ssh"
            ssh.write_text(
                """#!/bin/sh
while [ "$1" = -o ]; do shift 2; done
[ "$1" = -- ] && [ "$2" = operator@external.invalid ] || exit 2
shift 2
exec /bin/sh -c "$*"
""",
                encoding="utf-8",
            )
            virsh.chmod(0o700)
            ssh.chmod(0o700)
            domains = root / "system-domains"
            config = dict(self._qemu_delete_config(tempdir), username="test")
            with mock.patch.dict(os.environ, {
                "PATH": os.pathsep.join((tempdir, os.defpath)),
                "DOMAINS": str(domains),
                "IMAGES": str(root / ".continuum" / "images"),
            }):
                for name, is_local in (("local", True), ("operator@external.invalid", False)):
                    with self.subTest(owner=name):
                        owner = test_utils.Machine(name, is_local)
                        owner.cloud_names = ["cloud0_test"]
                        state = {"machine_data": [self._owner_state(name=name, is_local=is_local)]}
                        unrelated = "00000000-0000-4000-8000-000000000002 unrelated_other\n"
                        domains.write_text(
                            "00000000-0000-4000-8000-000000000001 cloud0_test\n" + unrelated,
                            encoding="utf-8",
                        )
                        success, reason = test_utils.verify_qemu_teardown(config, state)
                        self.assertFalse(success, reason)
                        self.assertIn("cloud0_test", reason)
                        qemu.delete_vms(config, [owner])
                        self.assertEqual(domains.read_text(encoding="utf-8"), unrelated)
                        self.assertEqual(
                            test_utils.verify_qemu_teardown(config, state),
                            (True, "teardown_verified"),
                        )

    def test_qemu_teardown_rejects_malformed_non_local_owner_identities(self):
        malformed_names = (
            None,
            "",
            "   ",
            "external.invalid",
            "@external.invalid",
            "operator@",
            "operator@external.invalid@extra",
            "operator @external.invalid",
            "operator@external invalid",
        )
        config = self._qemu_delete_config("/tmp/not-used")
        for owner_name in malformed_names:
            with self.subTest(owner_name=owner_name):
                state_payload = {
                    "machine_data": [
                        self._owner_state(name=owner_name, is_local=False),
                    ]
                }
                with mock.patch.object(test_utils.Machine, "process") as process_mock:
                    success, reason = test_utils.verify_qemu_teardown(config, state_payload)

                self.assertFalse(success)
                self.assertIn("physical owner identity", reason)
                process_mock.assert_not_called()

    def test_qemu_teardown_contains_owner_constructor_failures(self):
        config = self._qemu_delete_config("/tmp/not-used")
        state_payload = {
            "machine_data": [
                self._owner_state(name="operator@external.invalid", is_local=False),
            ]
        }

        with mock.patch.object(
            test_utils,
            "Machine",
            side_effect=ValueError("constructor rejected owner"),
        ):
            success, reason = test_utils.verify_qemu_teardown(config, state_payload)

        self.assertFalse(success)
        self.assertIn("constructor rejected owner", reason)

    def test_classify_test_failure_uses_stable_buckets(self):
        self.assertEqual(
            test_utils.classify_test_failure(
                {"success": False, "timed_out": True, "error": "Test timed out after 90 minutes"}
            ),
            "timeout",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {"success": False, "error": "Experiment lock file missing: /tmp/x/.continuum/experiment_lock.yaml"}
            ),
            "missing_lock",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {"success": False, "success_reason": "No SSH output found (expected SSH commands)"}
            ),
            "missing_ssh",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": (
                        "Teardown verification failed: VM domain(s) still present: cloud0_test"
                    ),
                }
            ),
            "teardown_failure",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "State schema mismatch: expected schema_version 2",
                }
            ),
            "state_schema_mismatch",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Resume contract mismatch: lock a != state b",
                }
            ),
            "resume_contract_mismatch",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Benchmark evidence missing: ENDPOINT OUTPUT",
                }
            ),
            "missing_benchmark_evidence",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": (
                        "Benchmark metric evidence missing rows for ENDPOINT OUTPUT"
                    ),
                }
            ),
            "missing_benchmark_metric_evidence",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Benchmark metric artifact missing: no manifest",
                }
            ),
            "missing_benchmark_metric_artifact",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Benchmark metric artifact invalid: not numeric",
                }
            ),
            "invalid_benchmark_metric_artifact",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Benchmark metric artifact statistic failed: latency",
                }
            ),
            "invalid_benchmark_metric_artifact",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Network validation artifact missing: no results",
                }
            ),
            "missing_network_artifact",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": (
                        "Network validation artifact attribution mismatch: wrong timestamp"
                    ),
                }
            ),
            "network_artifact_attribution",
        )
        self.assertEqual(
            test_utils.classify_test_failure(
                {
                    "success": False,
                    "success_reason": "Network validation profile mismatch: latency",
                }
            ),
            "network_profile_mismatch",
        )
        self.assertIsNone(test_utils.classify_test_failure({"success": True}))

    def test_save_test_results_writes_per_test_artifacts(self):
        with tempfile.TemporaryDirectory() as tempdir:
            result_path = Path(
                test_utils.save_test_results(
                    [
                        {
                            "config_path": "configs/experiments/smoke/infra_one_vm.yaml",
                            "success": False,
                            "error": "Experiment lock file missing: /tmp/run/.continuum/experiment_lock.yaml",
                            "stdout": "stdout payload\n",
                            "stderr": "stderr payload\n",
                            "execution_time": 1.2,
                            "timed_out": False,
                        }
                    ],
                    tempdir,
                )
            )

            summary = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["failed"], 1)
            self.assertTrue(Path(summary["artifacts_dir"]).is_dir())

            stored_result = summary["results"][0]
            self.assertEqual(stored_result["failure_class"], "missing_lock")
            self.assertTrue(Path(stored_result["stdout_artifact"]).is_file())
            self.assertTrue(Path(stored_result["stderr_artifact"]).is_file())
            self.assertTrue(Path(stored_result["metadata_artifact"]).is_file())
            self.assertEqual(
                Path(stored_result["stdout_artifact"]).read_text(encoding="utf-8"),
                "stdout payload\n",
            )


if __name__ == "__main__":
    unittest.main()
