"""Test composed selection, native runner evidence and result persistence offline."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from infrastructure.machine import Machine
from infrastructure.qemu import qemu
from input.configuration import yaml_io
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.result_bundle import write_result_bundle
from modules.infrastructure.qemu.phase_attempt import _private_bytes
from scripts.test.support import e2e_utils as test_utils, result_files
from tests.unit import test_benchmark_result_bundle as bundle_fixture
from tests.unit import test_empty_runtime as empty_fixture
from tests.unit.pilot_fixtures import pilot_case
from tests.unit.workload_fixtures import pilot_pin_fixture, pinned_classification


class CanonicalRunnerEvidenceTests(unittest.TestCase):
    """Use real coordinator phase receipts to check the runner's offline evidence boundary."""

    def test_canonical_classification_reads_native_samples_and_keeps_clock_exclusions(self):
        from tests.unit.test_classification_measurements import component, worker
        from tests.unit.test_scoped_image_classification import _publisher_logs
        from modules.benchmarks.image_classification.measurements import extract
        experiment = pinned_classification()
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
        fixture = pilot_case(self)
        self.enterContext(mock.patch('modules.pilot_execution._read_flannel', return_value=b'fixture'))
        self.enterContext(mock.patch.object(yaml_io.Path, 'home', return_value=fixture.root))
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
                              tools=fixture.tools(*names))
                private_env = fixture.root / 'local-environment.yaml'
                private_env.write_text(yaml.safe_dump(environment))
                document['use']['environment'] = './'+private_env.name
                copy = fixture.root / case.name
                copy.write_text(yaml.safe_dump(document))
                manifest = {'experiments': {selection: {'experiment': str(copy)}}}
                test_utils.validate_canonical_admissions([selection], manifest,
                                                         base_path=str(fixture.base))
                test_utils.resolve_canonical_case(selection, manifest)
                if network:
                    config['netperf'] = False
                else:
                    config['delete_on_exit'] = True
                private_env.write_text(yaml.safe_dump(environment))
                reason = 'netperf' if network else 'retained guests'
                with self.assertRaisesRegex(ValueError, reason):
                    test_utils.validate_canonical_admissions([selection], manifest)
                with self.subTest(replay=reason), self.assertRaisesRegex(ValueError, reason):
                    test_utils.resolve_canonical_case(selection, manifest)
                if network:
                    continue
                # A v2 record retains its original teardown policy on readback.
                test_utils.resolve_canonical_case(selection, manifest, historical=True)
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
                with self.assertRaisesRegex(ValueError, 'software protocol'):
                    test_utils.resolve_canonical_case(selection, manifest)

    def _reject_altered_operational_images(self, selection, manifest, profile):
        original = profile.read_bytes()
        software = yaml.safe_load(original)
        options = software['software']['modules'][0]['config']
        options['image_pins']['pause'] = pilot_pin_fixture()[0]['pause']
        profile.write_text(yaml.safe_dump(software))
        for launch in (True, False):
            with (self.subTest(launch=launch),
                  self.assertRaisesRegex(ValueError, 'software protocol')):
                test_utils.resolve_canonical_case(selection, manifest, for_launch=launch)
        del options['image_pins'], options['flannel_manifest_sha256']
        profile.write_text(yaml.safe_dump(software))
        with self.assertRaisesRegex(ValueError, 'software protocol'):
            test_utils.resolve_canonical_case(selection, manifest)
        with self.assertRaisesRegex(ValueError, 'stock and two Flannel pins'):
            test_utils.resolve_canonical_case(selection, manifest, historical=True)
        profile.write_bytes(original)

    def test_six_operator_copies_preserve_selected_protocol_and_load_actual_runtimes(self):
        from modules.runtime_dispatch import load_benchmark_runtime
        root = Path(__file__).resolve().parents[2]
        authority = pilot_case(self)
        self.enterContext(mock.patch('modules.pilot_execution._read_flannel', return_value=b'fixture'))
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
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
                    software_name = document['use']['software']
                    if software_name != 'none':
                        tool_names += ('regctl', 'flannel_manifest')
                        environment['provider']['config']['registry_port'] = 15300
                    environment['provider']['config']['tools'] = authority.tools(*tool_names)
                    source = root / 'configs/profiles/software' / (software_name+'.yaml')
                    software = yaml.safe_load(source.read_bytes())
                    for name, data in (('environment', environment), ('software', software)):
                        path = private / f'{index}-{name}.yaml'
                        path.write_text(yaml.safe_dump(data))
                        document['use'][name] = './'+path.name
                    if 'benchmark' in document:
                        for pin in document['benchmark']['config']['image_pins'].values():
                            pin['source_ref'] = pin['source_ref'].replace(
                                '/REPLACE_WITH_PRIVATE_INPUT/', f'{private}/',
                            )
                    copy = private / case.name
                    copy.write_text(yaml.safe_dump(document))
                    original_copy = copy.read_bytes()
                    manifest = {'experiments': {str(case): {'experiment': str(copy),
                                                          }}}
                    with mock.patch.object(yaml_io.Path, 'home', return_value=private):
                        binding, prepared = test_utils.resolve_canonical_case(str(case), manifest)
                        launched, child = test_utils.resolve_canonical_case(
                            str(case), manifest, for_launch=True
                        )
                        self.assertEqual(launched, binding)
                        self.assertEqual(child.serialized, prepared.serialized)
                        if software_name == 'none':
                            environment['provider']['config']['registry_port'] = 15300
                            profile = private / f'{index}-environment.yaml'
                            profile.write_text(yaml.safe_dump(environment))
                            with self.assertRaisesRegex(ValueError, 'provider/resource'):
                                test_utils.resolve_canonical_case(str(case), manifest)
                            del environment['provider']['config']['registry_port']
                            profile.write_text(yaml.safe_dump(environment))
                        else:
                            self._reject_altered_operational_images(
                                str(case), manifest, private / f'{index}-software.yaml'
                            )
                    self.assertEqual(binding['selection_sha256'],
                                     'sha256:'+hashlib.sha256(case.read_bytes()).hexdigest())
                    self.assertEqual(prepared.serialized,
                                     prepare_lock(resolve_experiment(copy)).serialized)
                    if case.parent.name == 'benchmark_smoke':
                        chain.update(manifest['experiments'])
                        policies.append(prepared.experiment.provider.config['delete_on_exit'])
                        fingerprints.append(prepared.resume_fingerprint)
                    if 'benchmark' in document:
                        self.assertEqual(load_benchmark_runtime(prepared, repo_root=root).procedure_id,
                                         'image_classification')
                        self._reject_other_mqtt_images(str(case), manifest, copy)
                    document['infrastructure']['clusters'][0]['resources']['vms']['spec']['cores'] += 1
                    copy.write_text(yaml.safe_dump(document))
                    with mock.patch.object(yaml_io.Path, 'home', return_value=private), \
                            self.assertRaisesRegex(ValueError, 'protocol or resources'):
                        test_utils.resolve_canonical_case(str(case), manifest)
                    copy.write_bytes(original_copy)
            self.assertEqual(policies, [False, False, True])
            self.assertEqual(len(set(fingerprints)), 1)
            authority.prepare_python.reset_mock()
            test_utils.validate_canonical_admissions(list(chain), {'experiments': chain})
            self.assertEqual(authority.prepare_python.call_count, len(chain))
            # A later leg must keep the original port and workspace.
            final = next(reversed(chain))
            copy = Path(chain[final]['experiment'])
            document = yaml.safe_load(copy.read_bytes())
            environment_path = private / document['use']['environment']
            environment = yaml.safe_load(environment_path.read_bytes())
            environment['provider']['config']['registry_port'] = 15301
            environment_path.write_text(yaml.safe_dump(environment))
            with self.assertRaisesRegex(ValueError, 'one compatible base and admission'):
                test_utils.validate_canonical_admissions(list(chain), {'experiments': chain})
            environment['provider']['config']['registry_port'] = 15300
            other_base = authority.root / 'other-admitted-base'
            other_base.mkdir(mode=0o711)
            environment['provider']['config']['base_path'] = str(other_base)
            environment_path.write_text(yaml.safe_dump(environment))
            with self.assertRaisesRegex(ValueError, 'one compatible base and admission'):
                test_utils.validate_canonical_admissions(list(chain), {'experiments': chain})

    def _reject_other_mqtt_images(self, selection, manifest, copy):
        document = yaml.safe_load(copy.read_bytes())
        pins = document['benchmark']['config']['image_pins']
        for role, pin in pins.items():
            source = pin['source_ref']
            for field, altered in (
                ('source_ref', source.partition('@')[0] + '@sha256:' + 'f' * 64),
                ('config_digest', 'sha256:' + 'e' * 64),
                ('source_ref', source.replace(str(copy.parent), '/REPLACE_WITH_PRIVATE_INPUT')),
                ('source_ref', 'example.org/other/image@' + source.partition('@')[2]),
            ):
                with mock.patch.dict(pin, {field: altered}):
                    copy.write_text(yaml.safe_dump(document))
                for launch in (True, False):
                    with (self.subTest(role=role, value=altered, launch=launch),
                          self.assertRaisesRegex(ValueError, 'operational classification')):
                        test_utils.resolve_canonical_case(selection, manifest, for_launch=launch)

    def test_preflight_checks_tools_even_without_a_private_mapping(self):
        """An unchanged input still needs its required files before the first child."""
        fixture = pilot_case(self)
        selection = str(fixture.fresh_case())
        test_utils.validate_canonical_admissions([selection], None)
        fixture.python_bundle.unlink()
        test_utils.resolve_canonical_case(selection, None)
        with self.assertRaises(FileNotFoundError):
            test_utils.validate_canonical_admissions([selection], None)

    def test_private_registry_port_is_not_a_shared_or_explicit_port_override(self):
        """Only current operational image cases may supply a free, unspecified port."""
        fixture = pilot_case(self)
        selection = fixture.ordinary_endpoint('docker.io/library/busybox@sha256:'+'a'*64)
        public = yaml.safe_load(selection.read_bytes())
        environment = yaml.safe_load(Path(public['use']['environment']).read_bytes())
        actual = selection.with_name('operator.yaml')
        manifest = {'experiments': {str(selection): {'experiment': str(actual)}}}

        def profile(path, **changes):
            provider = environment['provider']
            data = {**provider, 'config': {**provider['config'], **changes}}
            config = path.with_name(path.stem+'-environment.yaml')
            config.write_text(yaml.safe_dump({**environment, 'provider': data}))
            public['use']['environment'] = str(config)
            path.write_text(yaml.safe_dump(public))

        def check(**options):
            binding, _ = test_utils.resolve_canonical_case(str(selection), manifest, **options)
            return binding

        profile(selection)
        profile(actual, registry_port=15300)
        with self.assertRaisesRegex(ValueError, 'provider/resource'):
            check()
        with mock.patch.dict(test_utils.OPERATIONAL_CASES, fixture=(str(selection),)):
            for launch in (True, False):
                self.assertEqual(check(for_launch=launch)['experiment'], str(actual))
            with self.assertRaisesRegex(ValueError, 'provider/resource'):
                check(historical=True)
            profile(selection, registry_port=5000)
            with self.assertRaisesRegex(ValueError, 'provider/resource'):
                check()
            profile(selection, registry_namespace='continuum/course')
            profile(actual, registry_namespace='continuum/course', registry_port=15300)
            with self.assertRaisesRegex(ValueError, 'provider/resource'):
                check()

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

    def _reject_replaced_receipt(self, path, prepared, failed):
        """A child must not pass with the digest of a different failed receipt."""
        original = path.read_bytes()
        pinned = canonical_json(failed) + b'\n'
        path.write_bytes(pinned)

        def replace_after_read(target):
            raw = _private_bytes(target)
            if target == path:
                path.write_bytes(original)
            return raw

        context = {'prepared': prepared, 'run_id': path.parent.name,
                   'evidence_root': path.parent.parent,
                   'lock_sha256': 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()}
        with mock.patch('modules.infrastructure.qemu.phase_attempt._private_bytes',
                        replace_after_read):
            success, reason, binding = test_utils.detect_canonical_success(
                str(path)+'\n', '', 0, context
            )
        self.assertFalse(success, reason)
        self.assertEqual(binding['receipt_sha256'], 'sha256:'+hashlib.sha256(pinned).hexdigest())

    def test_retained_producer_snapshot_binds_current_receipt_and_detects_corruption(self):
        fixture = pilot_case(self)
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
        leg = previous / 'retained_leg.json'
        self._reject_replaced_receipt(
            leg, prepared, {**receipt, "temporary_resource_cleanup": "failed"}
        )
        original = leg.read_bytes()
        pin = receipt['deployment_state']
        pin['size'] = float(pin['size'])
        leg.write_bytes(canonical_json(receipt)+b'\n')
        with self.assertRaises(ValueError):
            read_retained_phase_result(previous, prepared, run_id=previous.name)
        leg.write_bytes(original)
        (previous / 'deployment_state.json').write_bytes(b'{}\n')
        with self.assertRaises(ValueError):
            read_retained_phase_result(previous, prepared, run_id=previous.name)

    def _fresh_phase(self):
        fixture = pilot_case(self)
        source = fixture.fresh_case(software=False, delete=True)
        prepared = prepare_lock(resolve_experiment(source))
        completed = fixture.invoke(installed_runtime=True, source=source)
        context = {'prepared': prepared, 'evidence_root': fixture.evidence,
                   'run_id': completed.directory.name,
                   'lock_sha256': 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()}
        return completed.directory / 'phase_leg.json', context

    def test_current_phase_receipt_is_bound_to_exact_uuid_lock_and_teardown(self):
        """A copied same-lock result cannot satisfy another child invocation."""
        path, context = self._fresh_phase()
        success, reason, binding = test_utils.detect_canonical_success(str(path)+'\n', '', 0, context)
        self.assertTrue(success, reason)
        self.assertEqual(binding['receipt_sha256'],
                         'sha256:'+hashlib.sha256(path.read_bytes()).hexdigest())
        nonce = 'a0000000000040008000000000000001'
        copied = context["evidence_root"] / nonce
        shutil.copytree(path.parent, copied)
        for output, changed in ((str(path)+'\n', {**context, 'run_id': nonce}),
                                (str(copied/'phase_leg.json')+'\n', {**context, 'run_id': nonce}),
                                (str(path)+'\n'+str(path)+'\n', context),
                                (str(path)+'\n', {**context, 'lock_sha256': 'sha256:'+'f'*64})):
            with self.subTest(output=output):
                self.assertFalse(test_utils.detect_canonical_success(output, '', 0, changed)[0])
        document = json.loads(path.read_bytes())
        document['deployment_teardown']['status'] = 'failed'
        self._reject_replaced_receipt(path, context['prepared'], document)
        path.write_text(json.dumps(document, sort_keys=True, separators=(',', ':'))+'\n')
        self.assertFalse(test_utils.detect_canonical_success(str(path)+'\n', '', 0, context)[0])
        failure = test_utils.detect_canonical_success('', 'primary error', 23, context)
        self.assertFalse(failure[0])
        self.assertIn('Exit code 23', failure[1])

    def test_zero_exit_requires_an_explicit_consistent_phase_outcome(self):
        """A missing failure field or a failed writer's marker cannot attest success."""
        path, context = self._fresh_phase()
        document = json.loads(path.read_bytes())
        missing = document.copy()
        del missing['primary_failure_type']
        pin = document['deployment_state']
        for field, receipt in (
            ('failure', missing),
            ('network', {**document, 'network_validation_missing': True}),
            ('replay', {**document, 'replay_validation_missing': True}),
            ('state size', {**document, 'deployment_state': {**pin, 'size': float(pin['size'])}}),
        ):
            with self.subTest(field=field):
                path.write_bytes(canonical_json(receipt)+b'\n')
                passed, _, _ = test_utils.detect_canonical_success(str(path)+'\n', '', 0, context)
                self.assertFalse(passed)

    def test_zero_exit_and_valid_receipt_cannot_override_failed_hosts_on_either_stream(self):
        """Inspect every play even when the last recap is clean."""
        path, context = self._fresh_phase()
        clean = "PLAY RECAP *****\nnode : ok=2 changed=1 unreachable=0 failed=0 rescued=1\n"
        for stream in ("stdout", "stderr"):
            for message, passed in (
                ("FAILED - RETRYING: [node]: Install package", True),
                ("node : ok=2 changed=1 failed=0", True),
                ("fatal: [node]: FAILED! => msg=boom", False),
                ("fatal: [node]: UNREACHABLE! => msg=timeout", False),
                ("node : ok=1 changed=0 failed=1", False),
                ("other : ok=1 changed=0 unreachable=1 failed=0", False),
                ("other : ok=1 changed=0 unreachable=0 failed=12", False),
                ("other : ok=1 changed=0 \033[31munreachable=2\033[0m failed=0", False),
            ):
                with self.subTest(stream=stream, message=message):
                    streams = {"stdout": "", "stderr": ""}
                    streams[stream] = message + "\n" + clean
                    status, detail, binding = test_utils.detect_canonical_success(
                        streams["stdout"] + f"{path}\n", streams["stderr"], 0, context
                    )
                    self.assertEqual(status, passed, detail)
                    self.assertIn("receipt_sha256", binding)
                    if not passed:
                        self.assertIn(stream, detail)
                        self.assertEqual(test_utils.classify_test_failure(
                            {"success_reason": detail}), "ansible_failure")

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
            context = {'prepared': prepared, 'evidence_root': root,
                       'run_id': nonce, 'lock_sha256': result['lock_sha256']}
            path = write_result_bundle(directory, result=result,
                                       expected_artifact_roles=tuple(paths), artifact_paths=paths)
            args = (str(path)+'\n', '', 0, context)
            self.assertTrue(test_utils.detect_canonical_success(*args)[0])
            valid = json.loads(path.read_bytes())
            path.write_text(json.dumps(valid, indent=2))
            self.assertTrue(test_utils.detect_canonical_success(*args)[0])
            held = {'status': 'missing_required_data', 'detail': 'clock held'}
            self._reject_replaced_receipt(path, prepared, {**valid, 'outcome': held})
            (directory/'native.log').write_bytes(b'changed bytes\n')
            self.assertFalse(test_utils.detect_canonical_success(*args)[0])
            (directory/'native.log').write_bytes(b'synthetic observation\n')

            # Recompute the manifest for a different lock, still claiming the expected one.
            lock = directory/'experiment_lock.json'
            lock.write_bytes(prepared.serialized + b' ')
            path.unlink()
            write_result_bundle(directory, result=result,
                                expected_artifact_roles=tuple(paths), artifact_paths=paths)
            passed, reason, _ = test_utils.detect_canonical_success(*args)
            self.assertFalse(passed, reason)
            self.assertIn('lock artifact', reason)
            lock.write_bytes(prepared.serialized)

            result['outcome'] = held
            path.unlink()  # Replace this synthetic receipt to exercise held-outcome validation.
            write_result_bundle(directory, result=result,
                                expected_artifact_roles=tuple(paths), artifact_paths=paths)
            self.assertFalse(test_utils.detect_canonical_success(*args)[0])


class RunnerUtilityTests(unittest.TestCase):
    """Cover actual suite discovery, provider cleanup and persisted summaries."""

    def test_discover_config_files_only_returns_yaml(self):
        """Keep original path strings, ordered once, with both sets of exclusions applied."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            child = root / "branch"
            child.mkdir()
            for name in ("b.yml", "a.yaml", "legacy.cfg", "skip.yaml", "template.yaml"):
                (child / name).touch()
            (root / "outside.yaml").touch()
            manifest = {
                "include": [str(child / "*.yaml"), "b.yml", "legacy.cfg"],
                "exclude": [str(child / "skip.yaml")],
            }
            discover = test_utils.discover_config_files
            expected = [str(child / "a.yaml"), str(child / "b.yml")]
            self.assertEqual(discover([tempdir, str(child)], ["template.yaml"], manifest), expected)
            self.assertEqual(discover([str(child)], ["skip.yaml", "template.yaml"]), expected)

    def test_provider_filter_resolves_composed_inputs_and_their_private_mappings(self):
        """Keep valid private mappings and surface broken selections before any launch."""
        fixture = pilot_case(self)
        source = fixture.fresh_case()
        cases = fixture.root / "cases"
        cases.mkdir()
        public = cases / "public.yaml"
        public.write_bytes(source.read_bytes())
        paths = [str(cases)]
        # Saved bindings preserve the operator locator, including its original spelling.
        locator = f"{source.parent}/./{source.name}"
        manifest = {"experiments": {str(public): {"experiment": locator}}}
        for historical in (True, False):
            binding, _ = test_utils.resolve_canonical_case(
                str(public), manifest, historical=historical
            )
            self.assertEqual(binding["experiment"], locator)
            self.assertEqual(binding["selection_path"], str(public))
            self.assertEqual(binding["experiment_sha256"],
                             "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest())
        with mock.patch.object(test_utils, "load_yaml_source", return_value=({}, "0" * 64)):
            with self.assertRaisesRegex(ValueError, "changed during case selection"):
                test_utils.resolve_canonical_case(str(public), manifest)
        for mapping in (None, manifest):
            with self.subTest(mapping=mapping):
                self.assertEqual(test_utils.discover_config_files(
                    paths, [], manifest=mapping, provider="qemu"), [str(public)])
                self.assertEqual(test_utils.discover_config_files(
                    paths, [], manifest=mapping, provider="aws"), [])
        document = yaml.safe_load(source.read_bytes())
        document["infrastructure"]["clusters"][0]["resources"]["vms"]["spec"]["cores"] += 1
        source.write_text(yaml.safe_dump(document))
        with self.assertRaisesRegex(ValueError, "protocol or resources"):
            test_utils.discover_config_files(paths, [], manifest=manifest, provider="qemu")

        invalid = cases / "invalid.yaml"
        invalid.write_text("kind: ContinuumExperimentLock\n")
        with self.assertRaises(ValueError):
            test_utils.discover_config_files(paths, [], provider="qemu")
        selected = {"include": ["*.yaml"], "exclude": ["invalid.yaml"]}
        self.assertEqual(test_utils.discover_config_files(
            paths, [], manifest=selected, provider="qemu"), [str(public)])

    def test_qemu_cleanup_uses_system_inventory(self):
        """Use fake virsh and SSH to check both owner transports and unrelated domains."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            virsh = root / "virsh"
            virsh.write_text(
                """#!/bin/sh
[ "$1" = --connect ] && [ "$2" = qemu:///system ] || exit 0
shift 2
case "$1" in
  list) cut -d" " -f1 "$DOMAINS" ;;
  dumpxml) n=$(awk -v id="$2" '$1 == id { print $2 }' "$DOMAINS")
    printf '<domain><name>%s</name><uuid>%s</uuid><devices>' "$n" "$2"
    printf '<disk type="file"><source file="%s/%s.qcow2"/><target dev="vda"/></disk>' "$IMAGES" "$n"
    printf '<disk type="file"><source file="%s/user_data_%s.img"/><target dev="vdb"/></disk>' "$IMAGES" "$n"
    printf '</devices></domain>' ;;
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
export DOMAINS="$REMOTE_DOMAINS"
exec /bin/sh -c "$*"
""",
                encoding="utf-8",
            )
            virsh.chmod(0o700)
            ssh.chmod(0o700)
            local = root / "local-domains"
            remote = root / "remote-domains"
            config = {
                "username": "test",
                "infrastructure": {"base_path": tempdir},
                "qemu_owner_roots": {"operator@external.invalid": tempdir},
            }
            with mock.patch.dict(os.environ, {
                "PATH": os.pathsep.join((tempdir, os.defpath)),
                "DOMAINS": str(local),
                "REMOTE_DOMAINS": str(remote),
                "IMAGES": str(root / ".continuum" / "images"),
            }):
                for name, is_local in (("local", True), ("operator@external.invalid", False)):
                    with self.subTest(owner=name):
                        owner = Machine(name, is_local)
                        owner.cloud_names = ["cloud0_test"]
                        previous = "00000000-0000-4000-8000-000000000002"
                        unrelated = f"{previous} unrelated_other\n"
                        original = "00000000-0000-4000-8000-000000000001 cloud0_test\n" + unrelated
                        local.write_text(original, encoding="utf-8")
                        remote.write_text(original, encoding="utf-8")
                        bound, problems = qemu.bind_new_domains(config, owner, {previous})
                        self.assertEqual(problems, ())
                        self.assertEqual([d.name for d in bound], ["cloud0_test"])
                        qemu.verify_bound_domains(config, owner, bound)
                        qemu.destroy_bound_domains(config, owner, bound)
                        target, other = (local, remote) if is_local else (remote, local)
                        self.assertEqual(target.read_text(encoding="utf-8"), unrelated)
                        self.assertEqual(other.read_text(encoding="utf-8"), original)

    def test_classify_test_failure_uses_stable_buckets(self):
        self.assertIsNone(test_utils.classify_test_failure({"success": True}))
        self.assertEqual(test_utils.classify_test_failure({"timed_out": True}), "timeout")
        for reason, expected in (
            ("Failed to parse config: inputs changed", "parse_failure"),
            ("Failed to execute test: executable missing", "runner_failure"),
            ("Exit code 23 (expected 0)", "nonzero_exit"),
            ("Ansible reported FAILED in stdout despite exit_code=0", "ansible_failure"),
            ("Canonical evidence failed: invalid lock", "runtime_failure"),
        ):
            with self.subTest(reason=reason):
                result = {"success": False, "success_reason": reason}
                self.assertEqual(test_utils.classify_test_failure(result), expected)

    def test_relative_output_through_a_real_parent_stays_in_the_selected_directory(self):
        """Keep relative result overrides usable from a nested working directory."""
        with tempfile.TemporaryDirectory() as tmp:
            child = Path(tmp) / "child"
            child.mkdir()
            with chdir(child):
                report = Path(test_utils.save_test_results([], "../reports"))
            self.assertEqual(report.parent, Path(tmp) / "reports")
            self.assertTrue(report.is_file())

    def test_save_rechecks_result_parents_before_writing(self):
        """A missing workspace replaced by a symlink after preflight must remain unwritten."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "retained"
            outside = Path(tmp) / "outside"
            outside.mkdir()
            selected = result_files.output_directory(workspace / "test_results")
            workspace.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "result directory"):
                test_utils.save_test_results([], str(selected))
            self.assertEqual(list(outside.iterdir()), [])

    def test_save_test_results_writes_per_test_artifacts(self):
        with tempfile.TemporaryDirectory() as tempdir:
            result_path = Path(
                test_utils.save_test_results(
                    [
                        {
                            "config_path": "configs/experiments/smoke/infra_one_vm.yaml",
                            "success": False,
                            "error": "Failed to parse config: changed inputs",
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
            self.assertEqual(summary["schema_version"], 2)
            self.assertEqual(summary["artifacts_dir"], result_path.stem)
            self.assertTrue((result_path.parent / summary["artifacts_dir"]).is_dir())
            stored = summary["results"][0]
            self.assertEqual(stored["failure_class"], "parse_failure")
            metadata_path = result_path.parent / stored["metadata_artifact"]
            metadata = json.loads(metadata_path.read_bytes())
            expected = {k: v for k, v in stored.items() if k != "metadata_artifact"}
            self.assertEqual(metadata, expected)
            for name in ("stdout", "stderr"):
                self.assertNotIn(name, stored)
                payload = f"{name} payload\n".encode()
                relative = Path(stored[name + "_artifact"])
                self.assertEqual(relative.parts, (
                    result_path.stem, "01_infra_one_vm", name + ".txt",
                ))
                self.assertEqual((result_path.parent / relative).read_bytes(), payload)
                self.assertEqual(stored[name + "_sha256"],
                                 "sha256:" + hashlib.sha256(payload).hexdigest())


if __name__ == "__main__":
    unittest.main()
