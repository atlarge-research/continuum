"""Unit tests for local release evidence artifact checks."""

# pylint: disable=duplicate-code,missing-class-docstring,missing-function-docstring
# pylint: disable=too-many-arguments,too-many-lines,too-many-public-methods

import json
import hashlib
import io
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from scripts.test import check_release_evidence_artifacts

TEST_RESULT_PATH_RE = re.compile(r"(/[^`\s]+/\.continuum/test_results/test_results_[^`\s]+\.json)")


class CanonicalReleaseEvidenceTests(unittest.TestCase):
    """Exercise saved normal-producer receipts at the release-reader boundary."""

    def phase(self, *, network=False):
        from tests.unit.test_pilot_execution import PilotExecutionTests
        from input.configuration.resolve_experiment import resolve_experiment
        from input.configuration.resolved_lock import prepare_lock
        from scripts.test.support import e2e_utils

        fixture = PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = fixture.fresh_case(software=False, delete=True, network=network)
        private = original.with_name('operator.yaml')
        private.write_bytes(original.read_bytes())
        import yaml
        selection = fixture.root / 'configs/experiments/parity/qemu/01.yaml'
        selection.parent.mkdir(parents=True)
        public = yaml.safe_load(original.read_bytes())
        for kind in ('environment', 'software'):
            (selection.parent / ('fixture-'+kind+'.yaml')).write_bytes(
                Path(public['use'][kind]).read_bytes())
            public['use'][kind] = 'fixture-'+kind
        selection.write_text(yaml.safe_dump(public))
        if network:
            from tests.unit.test_qemu_directed_links import QemuDirectedLinksTests
            from modules.infrastructure.qemu import directed_links
            transport_fixture = QemuDirectedLinksTests()
            launch = SimpleNamespace(links=fixture.launch.links, owner=mock.Mock(), config={
                'qemu_netperf': True, 'infrastructure': {'base_path': str(fixture.root / 'capture')}})
            transport_fixture.transport(launch)
            transport = launch.owner.process.side_effect
            def probes(config, argv, **kwargs):
                if argv[0] == 'netperf':
                    return [(['1,90000,100000,1,2,3,4,5' if 'TCP_RR' in argv else '6.5'], [])]
                return transport(config, argv, **kwargs)
            launch.owner.process.side_effect = probes
            with mock.patch.object(directed_links, '_Netserver'):
                fixture.network_capture_data = directed_links.apply(launch, fixture.deployment).read_bytes()
            config = fixture.root / 'scripts/test/test_config.json'
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({'success_detection': {'canonical_network_validation': True}}))
        completed = fixture.invoke(installed_runtime=True, source=private)
        prepared = prepare_lock(resolve_experiment(private))
        context = {'prepared': prepared, 'run_id': completed.directory.name,
                   'invocation': SimpleNamespace(evidence_root=fixture.evidence),
                   'lock_sha256': 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()}
        stdout = str(completed.directory / 'phase_leg.json')+'\n'
        success, reason, observed = e2e_utils.detect_canonical_success(stdout, '', 0, context)
        self.assertTrue(success, reason)
        binding = e2e_utils.canonical_case_mapping(str(selection), {'experiments': {
            str(selection): {'experiment': str(private)}}})
        result = {'config_path': selection.relative_to(fixture.root).as_posix(), 'success': True, 'exit_code': 0,
                  'success_reason': reason, 'start_time': '2026-11-17 04:00:00',
                  'execution_time': 1., 'timed_out': False, 'base_images_rebuilt': [],
                  'parameter_overrides': {}, 'stdout': stdout, 'stderr': '',
                  'invocation_directory': str(completed.directory), 'case_binding': binding,
                  **observed}
        report = Path(e2e_utils.save_test_results([result], str(fixture.base / '.continuum/test_results')))
        document = fixture.root / 'docs/release_evidence_current.md'
        document.parent.mkdir()
        document.write_text('| Command | inspect saved development receipt |\n')
        artifact = check_release_evidence_artifacts.EvidenceArtifact(
            'docs/release_evidence_current.md', document, report, 'test-results', 1)
        return fixture, artifact

    def test_actual_canonical_phase_summary_and_all_source_identities(self):
        fixture, artifact = self.phase()
        self.assertEqual(check_release_evidence_artifacts.check_artifact(artifact), [])
        # A comment-only profile change preserves semantic equivalence but changes its source hash.
        with (fixture.root / 'environment.yaml').open('a') as stream:
            stream.write('\n# changed after execution\n')
        issues = check_release_evidence_artifacts.check_artifact(artifact)
        self.assertTrue(any('complete composed prepared lock' in issue.detail for issue in issues), issues)

    def test_full_current_document_uses_canonical_network_and_cleanup_claims(self):
        fixture, artifact = self.phase(network=True)
        reader = check_release_evidence_artifacts
        summary = json.loads(artifact.path.read_bytes())
        result = summary['results'][0]
        config = result['config_path']
        (fixture.root / 'docs/release_certification_matrix.md').write_text(
            '| ID | Config | Status | Certification Action |\n| --- | --- | --- | --- |\n'
            f'| P-QEMU-01 | `{config}` | `certified` | netperf network-validation; '
            f'Evidence: `{artifact.evidence_doc}`. |\n')
        helper = CheckReleaseEvidenceArtifactsTests()
        body = (f'| Result summary path | `{artifact.path}` |\n'
                '| Provider profile | `fixture-environment` |\n'
                '| Software profile | `fixture-software` |\n')
        artifact.evidence_path.write_text(helper._evidence_text(
            body, date=summary['timestamp'][:10], mentioned_config_path=config,
            runtime_targets='`infrastructure`, cleanup'))
        self.assertNotIn('teardown_verified', result['success_reason'])
        self.assertNotIn('network_validation_results=', result['success_reason'])
        self.assertEqual(reader.check_artifact(artifact), [])
        self.assertEqual(reader.find_artifact_issues(fixture.root), [])
        # A canonical failed native report cannot borrow an old NDJSON marker or cleanup token.
        receipt = Path(result['receipt_path'])
        payload = json.loads(receipt.read_bytes())
        payload['temporary_resource_cleanup'] = 'failed'
        from input.configuration.runtime_receipt import canonical_json
        receipt.write_bytes(canonical_json(payload)+b'\n')
        issues = reader.find_artifact_issues(fixture.root)
        self.assertIn('canonical-result-invalid', {issue.kind for issue in issues})
        self.assertIn('evidence-doc-cleanup-claim-missing-teardown-evidence',
                      {issue.kind for issue in issues})

    def test_canonical_bundle_network_claim_rechecks_actual_native_report(self):
        fixture, artifact = self.phase(network=True)
        reader = check_release_evidence_artifacts
        result = json.loads(artifact.path.read_bytes())['results'][0]
        entry = reader._read_canonical_result(fixture.root, result)
        directory = fixture.root / 'bundle-native'
        directory.mkdir()
        raw = (entry.directory / 'network_validation.json').read_bytes()
        (directory / 'network_validation.json').write_bytes(raw)
        report = json.loads(raw)
        receipt = {'artifacts': {'infrastructure.network_validation': {'path': 'network_validation.json'}},
                   'placements': [{'vm_id': row['vm_id'], 'guest_name': row['name']}
                                  for row in report['bindings']]}
        bundle_entry = SimpleNamespace(directory=directory, prepared=entry.prepared, receipt=receipt)
        reader._check_canonical_network_claim(bundle_entry)
        report['measurements'] = []
        (directory / 'network_validation.json').write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'netperf measurements'):
            reader._check_canonical_network_claim(bundle_entry)

    def test_canonical_metadata_stream_identity_and_cleanup_cannot_be_substituted(self):
        for changed in ('metadata', 'stdout', 'run_id', 'lock_sha256', 'receipt_sha256', 'cleanup'):
            with self.subTest(changed=changed):
                _fixture, artifact = self.phase()
                payload = json.loads(artifact.path.read_bytes())
                result = payload['results'][0]
                if changed == 'metadata':
                    path = Path(result['metadata_artifact'])
                    metadata = json.loads(path.read_bytes())
                    metadata['case_binding']['experiment_sha256'] = 'sha256:'+'f'*64
                    path.write_text(json.dumps(metadata))
                elif changed == 'stdout':
                    Path(result['stdout_artifact']).write_text(result['stdout']+'substituted\n')
                elif changed == 'cleanup':
                    path = Path(result['receipt_path'])
                    receipt = json.loads(path.read_bytes())
                    receipt['temporary_resource_cleanup'] = 'failed'
                    from input.configuration.runtime_receipt import canonical_json
                    path.write_bytes(canonical_json(receipt)+b'\n')
                    result['receipt_sha256'] = 'sha256:'+hashlib.sha256(path.read_bytes()).hexdigest()
                    artifact.path.write_text(json.dumps(payload))
                else:
                    result[changed] = ('a0000000000040008000000000000001' if changed == 'run_id'
                                       else 'sha256:'+'f'*64)
                    artifact.path.write_text(json.dumps(payload))
                self.assertTrue(check_release_evidence_artifacts.check_artifact(artifact))

    def test_corrupt_or_missing_canonical_summary_is_an_issue(self):
        _fixture, artifact = self.phase()
        for body in (b'{broken', b'[]'):
            artifact.path.write_bytes(body)
            self.assertTrue(check_release_evidence_artifacts.check_artifact(artifact))
        artifact.path.unlink()
        self.assertEqual(check_release_evidence_artifacts.check_artifact(artifact)[0].kind,
                         'artifact-missing')

    def test_actual_retained_chain_is_immutable_and_final_transaction_is_required(self):
        from tests.unit.test_pilot_execution import PilotExecutionTests
        from input.configuration.resolved_lock import load_lock, prepare_lock
        from input.configuration.runtime_receipt import canonical_json
        fixture = PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        result_path = fixture.benchmark_continuation(producer='retained', produce_entries=True)
        entries = []
        final = result_path.parent
        software_lock = (final / 'predecessor_lock.json').read_bytes()
        software = next(path for path in fixture.evidence.iterdir()
                        if (path / 'retained_leg.json').exists()
                        and (path / 'experiment_lock.json').read_bytes() == software_lock)
        initial_lock = (software / 'predecessor_lock.json').read_bytes()
        initial = next(path for path in fixture.evidence.iterdir()
                       if (path / 'retained_leg.json').exists()
                       and (path / 'experiment_lock.json').read_bytes() == initial_lock)
        for path in (initial, software, final):
            experiment, _ = load_lock(path / 'experiment_lock.json')
            result = {'run_id': path.name}
            if path != initial:
                result['predecessor_state_sha256'] = 'sha256:'+hashlib.sha256(
                    (path / 'predecessor_state.json').read_bytes()).hexdigest()
            entries.append(SimpleNamespace(directory=path, prepared=prepare_lock(experiment), result=result))
        check_release_evidence_artifacts._check_canonical_retained_chain(entries)
        transaction = final / 'retained/transaction.json'
        raw = transaction.read_bytes()
        record = json.loads(raw)
        record['deployment_teardown'] = 'failed'
        transaction.write_bytes(canonical_json(record)+b'\n')
        with self.assertRaisesRegex(ValueError, 'guarded teardown'):
            check_release_evidence_artifacts._check_canonical_retained_chain(entries)
        transaction.write_bytes(raw)
        (final / 'predecessor_state.json').write_bytes(b'{}\n')
        with self.assertRaisesRegex(ValueError, 'preceding immutable leg'):
            check_release_evidence_artifacts._check_canonical_retained_chain(entries)

    def test_two_pass_grouping_requires_four_summaries_six_cases_and_disjoint_uuids(self):
        """Group already-validated child observations; receipt/chain readers have real fixtures above."""
        from scripts.test import check_release_pretag
        reader = check_release_evidence_artifacts
        source = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            document = root / 'candidate.md'
            document.write_text(f'sh scripts/test/run_smoke_host.sh operational_regression --manifest /private/manifest.json\n'
                                f'| Live checkout | `{source}` |\n'
                                '| Git commit | `'+'a'*40+'` |\n| Tree state | Clean |\n')
            artifacts = []
            for pass_number in range(2):
                for scenario, cases, policies in (
                    ('infra_one_vm', reader.OPERATIONAL_CASES[:1], [True]),
                    ('software_k8s_two_vm', reader.OPERATIONAL_CASES[1:2], [True]),
                    ('network_netperf_two_vm', reader.OPERATIONAL_CASES[2:3], [True]),
                    ('benchmark_k8s_resume', reader.OPERATIONAL_CASES[3:], [False, False, True]),
                ):
                    base = root / str(pass_number) / scenario
                    path = base / '.continuum/test_results/test_results_2026-11-17_04-00-00.json'
                    path.parent.mkdir(parents=True)
                    results = [{'config_path': case, 'run_id': uuid4().hex,
                                'execution_contract': 'canonical-v3',
                                'base': str(base), 'delete': delete}
                               for case, delete in zip(cases, policies)]
                    path.write_text(json.dumps({'results': results, 'total_tests': len(results),
                                                'passed': len(results), 'failed': 0}))
                    artifacts.append(reader.EvidenceArtifact('docs/current.md', document, path,
                                                              'test-results', 1))
            def validated(_root, result):
                return SimpleNamespace(result=result, prepared=SimpleNamespace(experiment=
                    SimpleNamespace(provider=SimpleNamespace(config={
                        'base_path': result['base'], 'delete_on_exit': result['delete']}))))
            with mock.patch.object(reader, '_read_canonical_result', side_effect=validated), \
                    mock.patch.object(reader, '_check_canonical_retained_chain') as chain, \
                    mock.patch.object(check_release_pretag, '_current_git_commit', return_value='a'*40), \
                    mock.patch.object(check_release_pretag, '_git_status_porcelain', return_value=''):
                self.assertEqual(reader._check_canonical_operational_passes(source, artifacts), [])
                self.assertEqual(chain.call_count, 2)
                for subset in (artifacts[:4], artifacts[:-1], artifacts+artifacts[:1]):
                    self.assertTrue(reader._check_canonical_operational_passes(source, subset))
                last = artifacts[-1].path
                original = last.read_bytes()
                payload = json.loads(original)
                payload['results'][0]['execution_contract'] = 'canonical-v2'
                last.write_text(json.dumps(payload))
                self.assertTrue(reader._check_canonical_operational_passes(source, artifacts))
                last.write_bytes(original)
                payload = json.loads(original)
                payload['results'].reverse()
                last.write_text(json.dumps(payload))
                self.assertTrue(reader._check_canonical_operational_passes(source, artifacts))
                payload = json.loads(original)
                payload['results'][0]['run_id'] = json.loads(artifacts[0].path.read_bytes())['results'][0]['run_id']
                last.write_text(json.dumps(payload))
                self.assertTrue(reader._check_canonical_operational_passes(source, artifacts))
                last.write_bytes(original)
                for status in (None, ' M continuum.py\n'):
                    with mock.patch.object(check_release_pretag, '_git_status_porcelain', return_value=status):
                        self.assertTrue(reader._check_canonical_operational_passes(source, artifacts))
                with mock.patch.object(check_release_pretag, '_current_git_commit', return_value='b'*40), \
                        mock.patch.object(check_release_pretag, '_source_commit_mismatch_issue',
                                          return_value=SimpleNamespace(detail='runtime source changed')):
                    self.assertTrue(reader._check_canonical_operational_passes(source, artifacts))

    def test_strict_r03_uses_actual_analyzer_and_rejects_held_and_nonfinite_offsets(self):
        import csv
        from projects.columbo import analysis
        from tests.unit.test_columbo_analysis import correlated_fixture
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _proof, _records = correlated_fixture(root)
            (root / 'manifest.json').write_bytes(analysis.encode(manifest))
            annotated = analysis.analyze(manifest, root)
            self.assertTrue(annotated['analysis_complete'], annotated['holds'])
            annotated['native_collection_holds'] = []
            (root / 'annotated.json').write_bytes(analysis.encode(annotated))
            collection = root / 'collection.json'
            complete = analysis.encode({'complete': True, 'errors': []})
            collection.write_bytes(complete)
            output = io.StringIO(newline='')
            writer = csv.writer(output)
            writer.writerow([item['column'] for item in annotated['timings']])
            values = [item['offset_seconds'] for item in annotated['timings']]
            writer.writerow(values)
            (root / 'timings.csv').write_text(output.getvalue())
            receipt = {'artifacts': {name: {'path': name} for name in
                                    ('manifest.json', 'annotated.json', 'timings.csv',
                                     'collection.json')}}
            check_release_evidence_artifacts._check_canonical_trace(root, receipt)
            for partial in ({'complete': False, 'errors': []},
                            {'complete': 1, 'errors': []},
                            {'complete': True, 'errors': ['missing scheduler stream']}):
                collection.write_bytes(analysis.encode(partial))
                with self.subTest(collection=partial), self.assertRaisesRegex(
                        ValueError, 'native collection is incomplete or held'):
                    check_release_evidence_artifacts._check_canonical_trace(root, receipt)
            collection.write_bytes(complete)
            forged = {**annotated, 'native_collection_holds': ['unexpected hold']}
            (root / 'annotated.json').write_bytes(analysis.encode(forged))
            with self.assertRaisesRegex(ValueError, 'trace analysis remains incomplete or held'):
                check_release_evidence_artifacts._check_canonical_trace(root, receipt)
            (root / 'annotated.json').write_bytes(analysis.encode(annotated))
            for missing in ('', 'nan', 'inf'):
                output = io.StringIO(newline='')
                writer = csv.writer(output)
                writer.writerow([item['column'] for item in annotated['timings']])
                writer.writerow([missing, *values[1:]])
                (root / 'timings.csv').write_text(output.getvalue())
                with self.subTest(value=missing), self.assertRaises(ValueError):
                    check_release_evidence_artifacts._check_canonical_trace(root, receipt)
            proof = json.loads((root / manifest['proof']['path']).read_bytes())
            proof['clocks'] = {}
            from tests.unit.test_columbo_analysis import save_proof
            save_proof(root, manifest, proof)
            (root / 'manifest.json').write_bytes(analysis.encode(manifest))
            with self.assertRaisesRegex(ValueError, 'incomplete or held'):
                check_release_evidence_artifacts._check_canonical_trace(root, receipt)

    def test_finalized_replay_reproves_bounded_embedded_native_inputs(self):
        import base64
        import copy
        import gzip
        from infrastructure import replay, replay_evidence
        from tests.unit.test_replay_lifecycle import spec
        from tests.unit.test_replay_evidence import fixture
        raw, observation, exchanges, management, before, after = fixture()
        specification = {**spec(), 'validation': True}
        specification['targets'] = specification['targets'][:1]
        context = replay.Replay(specification)
        def snapshot(value, count, size):
            text = ''.join(f'[{count}:{size}] -A FORWARD -s {source}/32 -d {target}/32 '
                           f'-i {incoming} -o {outgoing} -m comment --comment {context.comment} -j ACCEPT\n'
                           for source, target, incoming, outgoing in (
                               ('10.0.0.2', '172.20.1.10', 'tun7', 'enp7s0'),
                               ('172.20.1.10', '10.0.0.2', 'enp7s0', 'tun7')))
            return {key: item for key, item in value.items() if key != 'counters'} | {'raw': text}
        native = {key: observation[key] for key in ('physical_interface', 'queue_framing')}
        native.update(tun='tun7', before=snapshot(observation['before'], 0, 0),
                      after=snapshot(observation['after'], 2, 219))
        raw['observation.json'] = json.dumps(native).encode()
        raw.update({name: b'4 packets captured\n4 packets received by filter\n0 packets dropped by kernel\n'
                    for name in ('physical.stderr', 'tun.stderr')})
        entry = {'vm_id': 1, 'cleanup': 'verified', 'specification': specification,
                 'proof_start': snapshot(observation['proof_start'], 0, 0),
                 'proof_end': snapshot(observation['proof_end'], 2, 219),
                 'guard_before': snapshot(before, 2, 219), 'guard_after': snapshot(after, 2, 219),
                 'exchanges': exchanges, 'management': management,
                 'observer_ready': {'ready': True, 'invocation_id': context.invocation_id,
                                    'spec_sha256': context.digest, 'lease_seconds': 60},
                 'observer_final': {'status': 'ok', 'result': {'stopped': True,
                                                              'spec_sha256': context.digest}},
                 'raw_files': {name: {'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                                      'gzip_base64': base64.b64encode(gzip.compress(body)).decode()}
                               for name, body in raw.items()},
                 'proof': replay_evidence.prove(raw, observation, exchanges, management, before, after)}
        ordinary = {key: value for key, value in specification.items() if key != 'validation'}
        ordinary['invocation_id'] = str(uuid4())
        report = {'status': 'complete', 'cleanup': 'verified', 'endpoints': [
            {'vm_id': 1, 'cleanup': 'verified', 'specification': ordinary}], 'finite_validation': [entry]}
        reader = check_release_evidence_artifacts
        reader._check_canonical_replay(report, required=True)
        # Historical output remains exact; only an explicitly selected current policy
        # invokes the new scope, and that scope is reconstructed from the same spec.
        historical = copy.deepcopy(entry['proof'])
        current = copy.deepcopy(report)
        current['finite_validation'][0]['proof'] = replay_evidence.prove(
            raw, {**observation, 'endpoint_network': str(context.address.network)},
            exchanges, management, before, after, targets=tuple(context.targets))
        reader._check_canonical_replay(current, required=True)
        for scope in (None, {'policy': 'other', 'targets': sorted(context.targets)},
                      {'policy': 'selected-routes-v1', 'targets': ['172.20.1.11']}):
            changed = copy.deepcopy(current)
            changed['finite_validation'][0]['proof']['physical_scope'] = scope
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                reader._check_canonical_replay(changed, required=True)
        changed = copy.deepcopy(current)
        del changed['finite_validation'][0]['proof']['physical_scope']
        with self.assertRaises(ValueError):
            reader._check_canonical_replay(changed, required=True)
        self.assertEqual(replay_evidence.prove(raw, observation, exchanges, management,
                                             before, after), historical)
        for change in ('missing', 'corrupt', 'proof', 'cleanup', 'attach'):
            changed = copy.deepcopy(report)
            row = changed['finite_validation'][0]
            if change == 'missing':
                del row['raw_files']['uplink.log']
            elif change == 'corrupt':
                row['raw_files']['uplink.log']['sha256'] = 'f'*64
            elif change == 'proof':
                row['proof']['icmp_packets'] = 99
            elif change == 'attach':
                row['observer_ready']['ready'] = False
            else:
                row['cleanup'] = 'failed'
            with self.subTest(change=change), self.assertRaises(ValueError):
                reader._check_canonical_replay(changed, required=True)
        del report['finite_validation']
        reader._check_canonical_replay(report, required=False)
        with self.assertRaises(ValueError):
            reader._check_canonical_replay(report, required=True)

    def test_canonical_portable_classification_rejects_two_native_records_for_thirty(self):
        self._classification_records(historical=False)

    def test_genuine_v2_classification_remains_readable_with_exact_historical_binding(self):
        self._classification_records(historical=True)

    def _classification_records(self, *, historical):
        import yaml
        from input.configuration.resolve_experiment import resolve_experiment
        from input.configuration.resolved_lock import prepare_lock
        from input.configuration.runtime_receipt import write_private_receipt
        from modules.benchmarks.result_bundle import write_result_bundle
        from modules.benchmarks.image_classification.measurements import extract
        from modules.benchmarks.image_classification.runtime import _publisher_metrics
        from scripts.test.support import e2e_utils
        from tests.unit.test_owned_plan import pilot_pin_fixture
        from tests.unit.test_classification_measurements import component, worker
        from tests.unit.test_scoped_image_classification import _publisher_logs
        from tests.unit.test_benchmark_result_bundle import _result
        reader = check_release_evidence_artifacts
        source_root = Path(__file__).resolve().parents[2]
        for raw_count in (30, 2):
            with self.subTest(raw_count=raw_count), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection = root / reader.OPERATIONAL_CASES[-1]
                selection.parent.mkdir(parents=True)
                document = yaml.safe_load((source_root / reader.OPERATIONAL_CASES[-1]).read_bytes())
                document['run']['targets'] = ['infrastructure', 'software', 'benchmark']
                software = yaml.safe_load((source_root / 'configs/profiles/software/k8s-endpoint-runtime.yaml').read_bytes())
                software['software']['modules'][0]['config']['image_pins'] = pilot_pin_fixture()[0]
                (root / 'software.yaml').write_text(yaml.safe_dump(software))
                (root / 'environment.yaml').write_text(yaml.safe_dump({
                    'schema_version': 1, 'kind': 'ContinuumEnvironment',
                    'provider': {'name': 'qemu', 'config': {'base_path': str(root / 'runtime'),
                                                         'delete_on_exit': True}}}))
                document['use'] = {'software': str(root / 'software.yaml'),
                                   'environment': str(root / 'environment.yaml')}
                selection.write_text(yaml.safe_dump(document))
                document['benchmark']['config']['image_pins'] = {
                    role: {'source_ref': 'oci-archive:/private/'+role+'.tar@sha256:'+leaf,
                           'config_digest': 'sha256:'+config}
                    for role, leaf, config in (
                        ('publisher', '554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312',
                         'c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f'),
                        ('subscriber', '144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62',
                         '683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359'))}
                private = root / 'operator.yaml'
                private.write_text(yaml.safe_dump(document))
                prepared = prepare_lock(resolve_experiment(private))
                directory = root / uuid4().hex
                directory.mkdir(mode=0o700)
                (directory / 'benchmark').mkdir()
                write_private_receipt(directory / 'experiment_lock.json', prepared.serialized, 'lock')
                lines = [line for line in _publisher_logs() if 'Finished,' not in line and 'images have' not in line]
                lines = lines * (raw_count // 2) + [
                    f'2026-11-07T00:00:00.000007Z Finished, sent {raw_count} images',
                    f'2026-11-07T00:00:00.000008Z All {raw_count} images have been received back']
                components = [component('subscriber', worker((100,)*raw_count), cri=True),
                              component('publisher', ('\n'.join(lines)+'\n').encode(), vm_id=3)]
                for item in components:
                    pin = document['benchmark']['config']['image_pins'][item['role']]
                    leaf = pin['source_ref'].partition('@')[2]
                    item['image'].update(source_ref=pin['source_ref'], manifest_digest=leaf,
                        config_digest=pin['config_digest'], observed_image_id=pin['config_digest'],
                        staged_ref='127.0.0.1:15300/'+item['role']+'@'+leaf)
                samples, measurement, _ = extract(components, {'subscriber': 30, 'publisher.3': 30},
                    configured_demand={'frequency_hz_per_publisher': 1, 'duration_seconds': 30,
                        'publisher_count': 1, 'kind': 'configured_nominal_demand_not_observed_offer_rate'})
                paths = {'experiment.lock': 'experiment_lock.json', 'samples.csv': 'benchmark/samples.csv',
                         'measurement.json': 'benchmark/measurement.json'}
                (directory / paths['samples.csv']).write_bytes(samples)
                (directory / paths['measurement.json']).write_text(
                    json.dumps(measurement, sort_keys=True))
                for item in components:
                    (directory / item['artifact']).write_bytes(item['raw'])
                    paths[item['role']+'.native'] = item['artifact']
                result = _result()
                result.update(run_id=str(UUID(hex=directory.name)), procedure_id='image_classification',
                    lock_sha256='sha256:'+hashlib.sha256(prepared.serialized).hexdigest(),
                    observed_images=[item['image'] for item in components],
                    placements=[{'role': item['role'], 'vm_id': item['vm_id'],
                                 'guest_name': f'guest{item["vm_id"]}', 'runtime_node': f'node{item["vm_id"]}'}
                                for item in components],
                    metrics={'publisher.3.latency_avg': _publisher_metrics(lines, raw_count)[1]['latency_avg']})
                receipt = write_result_bundle(directory, result=result,
                                               expected_artifact_roles=tuple(paths), artifact_paths=paths)
                binding = e2e_utils.canonical_case_mapping(str(selection), {'experiments': {
                    str(selection): {'experiment': str(private)}}}, historical=historical)
                if historical:
                    binding['admission'] = '/historical/admission.json'
                test_config = root / 'scripts/test/test_config.json'
                test_config.parent.mkdir(parents=True)
                test_config.write_bytes((source_root / reader.TEST_CONFIG_PATH).read_bytes())
                row = {'execution_contract': 'canonical-v2' if historical else 'canonical-v3',
                    'run_id': directory.name,
                    'lock_sha256': result['lock_sha256'], 'invocation_directory': str(directory),
                    'receipt_path': str(receipt), 'receipt_sha256': 'sha256:'+hashlib.sha256(receipt.read_bytes()).hexdigest(),
                    'case_binding': binding, 'config_path': str(selection), 'success': True,
                    'exit_code': 0, 'timed_out': False, 'stdout': str(receipt)+'\n', 'stderr': ''}
                for name in ('stdout', 'stderr'):
                    path = root / (name+'.txt')
                    path.write_text(row[name])
                    row[name+'_artifact'] = str(path)
                if raw_count == 30:
                    observed = reader._read_canonical_result(root, row)
                    self.assertEqual(observed.result['execution_contract'], row['execution_contract'])
                    if historical:
                        for key in ('receipt_sha256', 'lock_sha256'):
                            original = row[key]
                            row[key] = 'sha256:'+'f'*64
                            with self.subTest(key=key), self.assertRaises(ValueError):
                                reader._read_canonical_result(root, row)
                            row[key] = original
                else:
                    with self.assertRaisesRegex(ValueError, 'configured raw count'):
                        reader._read_canonical_result(root, row)


class CheckReleaseEvidenceArtifactsTests(unittest.TestCase):
    def test_retired_suite_prereqs_require_explicit_current_metadata(self):
        # pylint: disable=protected-access
        marker = "- Suite policy: openfaas-retired-v1\n"
        policy = check_release_evidence_artifacts._audit_retires_openfaas
        self.assertFalse(policy("## Metadata\n- Gate policy: combined-unittest-v1\n"))
        self.assertTrue(policy("## Metadata\n" + marker + "\n## Required Gates\n"))
        self.assertFalse(policy("## Output Excerpts\n```\n" + marker + "```\n"))
        self.assertFalse(policy("## Metadata\n" + marker + marker))
        self.assertFalse(policy("## Metadata\n" + marker.replace("v1", "v9")))

    def test_current_suite_policy_preserves_historical_prereq_checks(self):
        # pylint: disable=protected-access
        checker = check_release_evidence_artifacts
        claim = checker.EvidenceRowClaim(
            "P-QEMU-10", "evidence.md", (), ("qemu_openfaas_image_parity",), ()
        )
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            report = root / "audit.md"
            artifact = checker.EvidenceArtifact(
                "evidence.md", root / "evidence.md", report, "cloud-static-audit", 1
            )
            with mock.patch.object(checker, "iter_ready_row_claims", return_value=[claim]):
                report.write_text("## Metadata\n- Gate policy: combined-unittest-v1\n")
                self.assertEqual(
                    [issue.kind for issue in checker._check_cloud_audit_ready_suite_prereqs(
                        root, [artifact]
                    )], ["cloud-audit-ready-suite-prereq-missing"],
                )
                report.write_text("## Metadata\n- Suite policy: openfaas-retired-v1\n")
                self.assertEqual(
                    checker._check_cloud_audit_ready_suite_prereqs(root, [artifact]), []
                )
                active_claim = checker.EvidenceRowClaim(
                    "P-QEMU-11", "evidence.md", (), claim.suite_names, ()
                )
                with mock.patch.object(
                    checker, "iter_ready_row_claims", return_value=[claim, active_claim]
                ):
                    self.assertEqual(
                        [issue.kind for issue in checker._check_cloud_audit_ready_suite_prereqs(
                            root, [artifact]
                        )], ["cloud-audit-ready-suite-prereq-missing"],
                    )

    def test_command_validation_distinguishes_historical_and_current_runner(self):
        historical = "sudo -n -u continuum-smoke /usr/local/bin/run-continuum-smoke qemu_infra_parity"
        current = "sh scripts/test/run_smoke_host.sh qemu_infra_parity"
        frozen_doc = "docs/release_evidence_qemu_infra_parity_2026-07-08.md"
        frozen_commit = "f9ab4217c40604dc145692664667a13e8cc2a994"
        new_doc = "docs/release_evidence_example.md"
        for document, commit, context, date, command, accepted in (
            (frozen_doc, frozen_commit, "Dedicated continuum-smoke wrapper", "2026-07-08", historical, True),
            (new_doc, "current", "Normal user matthijs", "2026-10-27", current, True),
            (new_doc, "current", "Normal user matthijs", "2026-10-27", historical, False),
            (new_doc, frozen_commit, "Dedicated continuum-smoke wrapper", "2026-07-08", historical, False),
            (frozen_doc, "current", "Dedicated continuum-smoke wrapper", "2026-07-08", historical, False),
            (frozen_doc, frozen_commit, "Dedicated continuum-smoke wrapper", "2026-10-27", historical, False),
        ):
            with self.subTest(document=document, commit=commit, command=command):
                with tempfile.TemporaryDirectory() as tempdir:
                    root = Path(tempdir)
                    self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml",
                                       claim_text="suite `qemu_infra_parity`", evidence_doc=document)
                    (root / document).write_text(
                        f"| Git commit | `{commit}` |\n| Date | {date} |\n"
                        f"| Runner context | {context} |\n| Command | `{command}` |\n",
                        encoding="utf-8")
                    issues = check_release_evidence_artifacts._check_evidence_doc_commands(root)
                    self.assertEqual(not issues, accepted, issues)

    def _write_matrix(
        self,
        root: Path,
        config_path=None,
        evidence_doc="docs/release_evidence_example.md",
        claim_text=None,
    ):
        if config_path and claim_text:
            row = (
                "| P-QEMU-01 | `%s` | %s | `certified` | "
                "Evidence: `%s`. |\n"
            ) % (config_path, claim_text, evidence_doc)
        elif config_path:
            row = (
                "| P-QEMU-01 | `%s` | `certified` | "
                "Evidence: `%s`. |\n"
            ) % (config_path, evidence_doc)
        else:
            row = (
                "| P-QEMU-01 | `certified` | "
                "Evidence: `%s`. |\n"
            ) % (evidence_doc,)
        (root / "docs").mkdir(parents=True)
        (root / "docs" / "release_certification_matrix.md").write_text(
            "| ID | Config | Status | Certification Action |\n"
            "| --- | --- | --- | --- |\n"
            + row,
            encoding="utf-8",
        )

    def _write_test_results(
        self,
        path: Path,
        failed: int = 0,
        success_reason=None,
        config_path="configs/experiments/parity/qemu/01.yaml",
    ):
        if success_reason is None:
            success_reason = (
                "Success: exit_code=0, experiment_lock_written, state_file_written, "
                "state_phase=infrastructure, resume_contract_match"
            )
        path.parent.mkdir(parents=True)
        timestamp = path.stem[len("test_results_") :]
        artifacts_dir = path.parent / path.stem
        artifact_dir = artifacts_dir / "01_fixture"
        artifact_dir.mkdir(parents=True)
        continuum_root = path.parent.parent
        state_phase = self._state_phase_from_success_reason(success_reason)
        contract = {"hash": "sha256:fixture-contract"}
        (continuum_root / "experiment_lock.yaml").write_text(
            (
                "schema_version: 1\n"
                "kind: ContinuumExperimentLock\n"
                "sources:\n"
                "  experiment: /repo/%s\n"
                "resume_contract:\n"
                "  hash: sha256:fixture-contract\n"
            )
            % (config_path,),
            encoding="utf-8",
        )
        (continuum_root / "state.json").write_text(
            json.dumps(
                {
                    "phase_completed": state_phase,
                    "resume_contract": contract,
                }
            ),
            encoding="utf-8",
        )
        stdout_artifact = artifact_dir / "stdout.txt"
        stderr_artifact = artifact_dir / "stderr.txt"
        metadata_artifact = artifact_dir / "metadata.json"
        stdout_artifact.write_text("fixture stdout\n", encoding="utf-8")
        stderr_artifact.write_text("", encoding="utf-8")
        result_entry = {
            "config_path": config_path,
            "success": failed == 0,
            "exit_code": 0 if failed == 0 else 1,
            "success_reason": success_reason,
            "start_time": "2026-05-23 18:35:48",
            "execution_time": 1.25,
            "timed_out": False,
            "base_images_rebuilt": [],
            "parameter_overrides": {},
            "stdout_artifact": str(stdout_artifact),
            "stderr_artifact": str(stderr_artifact),
            "metadata_artifact": str(metadata_artifact),
        }
        metadata_artifact.write_text(json.dumps(result_entry), encoding="utf-8")
        path.write_text(
            json.dumps(
                {
                    "timestamp": timestamp,
                    "artifacts_dir": str(artifacts_dir),
                    "total_tests": 1,
                    "passed": 1 if failed == 0 else 0,
                    "failed": failed,
                    "results": [result_entry],
                }
            ),
            encoding="utf-8",
        )

    def _state_phase_from_success_reason(self, success_reason: str) -> str:
        for token in success_reason.split(","):
            token = token.strip()
            if token.startswith("state_phase="):
                return token.split("=", 1)[1]
        return "infrastructure"

    def _append_test_result_entry(
        self,
        summary_path: Path,
        artifact_name: str,
        config_path: str,
        success_reason: str,
    ):
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        artifacts_dir = Path(payload["artifacts_dir"])
        artifact_dir = artifacts_dir / artifact_name
        artifact_dir.mkdir(parents=True)
        stdout_artifact = artifact_dir / "stdout.txt"
        stderr_artifact = artifact_dir / "stderr.txt"
        metadata_artifact = artifact_dir / "metadata.json"
        stdout_artifact.write_text("fixture stdout\n", encoding="utf-8")
        stderr_artifact.write_text("", encoding="utf-8")
        result_entry = {
            "config_path": config_path,
            "success": True,
            "exit_code": 0,
            "success_reason": success_reason,
            "start_time": "2026-05-23 18:35:48",
            "execution_time": 1.25,
            "timed_out": False,
            "base_images_rebuilt": [],
            "parameter_overrides": {},
            "stdout_artifact": str(stdout_artifact),
            "stderr_artifact": str(stderr_artifact),
            "metadata_artifact": str(metadata_artifact),
        }
        metadata_artifact.write_text(json.dumps(result_entry), encoding="utf-8")
        payload["results"].append(result_entry)
        payload["total_tests"] = len(payload["results"])
        payload["passed"] = len(payload["results"])
        summary_path.write_text(json.dumps(payload), encoding="utf-8")

    def _write_config_targets(
        self,
        root: Path,
        config_path="configs/experiments/parity/qemu/01.yaml",
        targets="[infrastructure]",
        environment=None,
        software=None,
        benchmark_pipeline=False,
        network_emulation=False,
    ):
        config_file = root / config_path
        config_file.parent.mkdir(parents=True, exist_ok=True)
        use_text = ""
        if environment is not None or software is not None:
            use_lines = ["use:\n"]
            if environment is not None:
                use_lines.append("  environment: %s\n" % (environment,))
            if software is not None:
                use_lines.append("  software: %s\n" % (software,))
            use_text = "".join(use_lines)
        benchmark_text = ""
        if benchmark_pipeline:
            benchmark_text = (
                "benchmark:\n"
                "  pipeline:\n"
                "    - id: fixture-benchmark\n"
                "      type: image_classification\n"
            )
        network_text = ""
        if network_emulation:
            network_text = (
                "infrastructure:\n"
                "  network:\n"
                "    emulation: true\n"
            )
        config_file.write_text(
            (
                "---\n"
                "schema_version: 1\n"
                "kind: ContinuumExperiment\n"
                + use_text
                + "run:\n"
                "  targets: %s\n" % (targets,)
                + benchmark_text
                + network_text
            ),
            encoding="utf-8",
        )

    def _required_gates_text(self, failing_gate=None):
        lines = ["## Required Gates\n"]
        for gate in check_release_evidence_artifacts.HISTORICAL_CLOUD_AUDIT_GATES:
            status = "FAIL (1)" if gate == failing_gate else "PASS"
            lines.append("- %s: %s\n" % (gate, status))
        lines.append("\n")
        return "".join(lines)

    def _release_readiness_text(
        self,
        docs_total=0,
        claim_total=0,
        matrix_total=0,
        artifact_total=0,
        pretag_total=9,
        infra_prereq_status="OK",
        artifact_status="OK",
        pretag_status="FINDINGS OR UNAVAILABLE (1)",
        include_docs_total=True,
        include_claim_total=True,
        include_matrix_total=True,
        include_artifact_status=True,
        include_pretag_status=True,
        include_artifact_total=True,
        include_pretag_total=True,
    ):
        lines = ["## Informational Checks\n"]
        if include_artifact_status:
            lines.append("- release evidence artifact audit: %s\n" % (artifact_status,))
        if include_pretag_status:
            lines.append("- M1 pre-tag readiness check: %s\n" % (pretag_status,))
        if infra_prereq_status is not None:
            lines.append(
                "- QEMU infra parity suite prerequisites: %s\n" % (infra_prereq_status,)
            )
        lines.extend(["\n", "## Output Excerpts\n"])
        if include_docs_total:
            lines.append("### docs path reference check\n")
            lines.append("TOTAL_MISSING_REFERENCES=%s\n" % (docs_total,))
        if include_claim_total:
            lines.append("### public release-claims check\n")
            lines.append("TOTAL_RELEASE_CLAIM_ISSUES=%s\n" % (claim_total,))
        if include_matrix_total:
            lines.append("### release certification matrix check\n")
            lines.append("TOTAL_RELEASE_MATRIX_ISSUES=%s\n" % (matrix_total,))
        if include_artifact_total:
            lines.append("### release evidence artifact audit\n")
            lines.append("TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=%s\n" % (artifact_total,))
        if include_pretag_total:
            lines.append("### M1 pre-tag readiness check\n")
            lines.append("TOTAL_RELEASE_PRETAG_ISSUES=%s\n" % (pretag_total,))
        return "".join(lines)

    def _evidence_text(
        self,
        body: str,
        omitted_context_field=None,
        include_limitations=True,
        include_runtime_scope=True,
        include_artifact_root=True,
        matrix_row_id="P-QEMU-01",
        git_commit="`abcdef0`",
        date="2026-05-23",
        runtime_targets="`infrastructure`",
        mentioned_config_path="configs/experiments/parity/qemu/01.yaml",
        provider_prerequisites="Local fixture provider; no cloud credentials",
    ):
        context = {
            "Git commit": git_commit,
            "Tree state": "Dirty fixture tree",
            "Date": date,
            "Runner context": "Fixture runner",
            "Command": "`fixture command`",
            "Provider / host prerequisites": provider_prerequisites,
        }
        if matrix_row_id is not None:
            context["Matrix row ID"] = "`%s`" % (matrix_row_id,)
        if include_runtime_scope:
            context["Runtime targets"] = runtime_targets
        context["Required artifacts checked"] = self._required_artifacts_text(
            body,
            runtime_targets if include_runtime_scope else "",
        )
        lines = ["| Field | Value |\n", "| --- | --- |\n"]
        for field, value in context.items():
            if field == omitted_context_field:
                continue
            lines.append("| %s | %s |\n" % (field, value))
        config_line = (
            "| Config | `%s` |\n" % (mentioned_config_path,)
            if mentioned_config_path
            else ""
        )
        artifact_root_line = ""
        if include_artifact_root and "Artifact root" not in body:
            artifact_root = self._artifact_root_from_body(body)
            if artifact_root:
                artifact_root_line = "| Artifact root | `%s` |\n" % (artifact_root,)
        limitations = (
            "\n## Limitations\n\nThis fixture evidence does not certify broader scope.\n"
            if include_limitations
            else ""
        )
        return "".join(lines) + config_line + artifact_root_line + body + limitations

    def _required_artifacts_text(self, body: str, runtime_targets: str) -> str:
        markers = [
            "test-results summary",
            "experiment lock",
            "state file",
            "stdout/stderr/metadata artifacts",
        ]
        runtime_targets_lower = runtime_targets.lower().replace("`", "")
        for target, marker in (
            ("infrastructure", "infrastructure phase evidence"),
            ("software", "software phase evidence"),
            ("application", "application phase evidence"),
        ):
            if target in runtime_targets_lower:
                markers.append(marker)
        if "cleanup" in runtime_targets_lower or "teardown" in runtime_targets_lower:
            markers.append("teardown evidence")
        body_lower = body.lower()
        if "cloud_static_audit" in body_lower:
            markers.append("cloud-static audit report")
        if ".ndjson" in body_lower:
            markers.append("network NDJSON artifact")
        if "_metrics_manifest.json" in body_lower:
            markers.append("benchmark metrics manifest")
        return ", ".join(markers)

    def _artifact_root_from_body(self, body: str) -> str:
        for match in TEST_RESULT_PATH_RE.findall(body):
            path = Path(match)
            try:
                continuum_index = path.parts.index(".continuum")
            except ValueError:
                continue
            return Path(*path.parts[: continuum_index + 1]).as_posix()
        return ""

    def _write_benchmark_manifest(self, root: Path, columns, row):
        table = root / "artifacts" / "control_plane_metrics.csv"
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text(
            ",".join(columns) + "\n" + ",".join(row) + "\n",
            encoding="utf-8",
        )
        manifest = root / "artifacts" / "control_plane_metrics_manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "kind": "ContinuumBenchmarkMetrics",
                    "tables": [{"path": str(table), "rows": 1}],
                }
            ),
            encoding="utf-8",
        )
        return manifest

    def test_passing_test_results_artifact(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [],
            )

    def test_check_artifact_reports_permission_denied(self):
        artifact = check_release_evidence_artifacts.EvidenceArtifact(
            evidence_doc="docs/release_evidence_example.md",
            evidence_path=Path("docs/release_evidence_example.md"),
            path=Path("/retained/metrics_manifest.json"),
            kind="benchmark-metrics-manifest",
            line=12,
        )

        with mock.patch.object(Path, "exists", side_effect=PermissionError("denied")):
            self.assertEqual(
                check_release_evidence_artifacts.check_artifact(artifact),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "artifact-access-failed",
                        "docs/release_evidence_example.md:12 cannot access "
                        "/retained/metrics_manifest.json: denied",
                    )
                ],
            )

    def test_test_results_state_phase_must_match_config_run_targets(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            self._write_config_targets(root, targets="[infrastructure, software]")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="`infrastructure`, `software`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-state-phase-mismatch",
                        "%s results[0] configs/experiments/parity/qemu/01.yaml "
                        "recorded state_phase=infrastructure expected software "
                        "from run.targets" % (artifact,),
                    )
                ],
            )

    def test_test_results_state_phase_matching_config_run_targets_passes(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(root, targets="[infrastructure, software]")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=software, resume_contract_match"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="`infrastructure`, `software`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_test_results_requires_claimed_lock_file(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            lock_path = artifact.parent.parent / "experiment_lock.yaml"
            lock_path.unlink()
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-lock-missing",
                        "%s results[0] success_reason claims experiment_lock_written "
                        "but %s is missing" % (artifact, lock_path),
                    )
                ],
            )

    def test_test_results_requires_claimed_state_file(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            state_path = artifact.parent.parent / "state.json"
            state_path.unlink()
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-state-missing",
                        "%s results[0] success_reason claims state_file_written "
                        "but %s is missing" % (artifact, state_path),
                    )
                ],
            )

    def test_test_results_validates_readable_lock_config_source(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            lock_path = artifact.parent.parent / "experiment_lock.yaml"
            lock_path.write_text(
                (
                    "schema_version: 1\n"
                    "kind: ContinuumExperimentLock\n"
                    "sources:\n"
                    "  experiment: /repo/configs/experiments/other.yaml\n"
                ),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-lock-config-mismatch",
                        "%s results[0] %s sources.experiment=%r expected one of: %s"
                        % (
                            artifact,
                            lock_path,
                            "/repo/configs/experiments/other.yaml",
                            "configs/experiments/parity/qemu/01.yaml",
                        ),
                    )
                ],
            )

    def test_test_results_validates_readable_state_phase(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            state_path = artifact.parent.parent / "state.json"
            state_path.write_text(json.dumps({"phase_completed": "software"}), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-state-file-phase-mismatch",
                        "%s results[0] %s phase_completed=%r expected infrastructure "
                        "from success_reason" % (artifact, state_path, "software"),
                    )
                ],
            )

    def test_multi_entry_resume_summary_allows_shared_final_state_phase(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            infra_config = "configs/experiments/resume/infra.yaml"
            software_config = "configs/experiments/resume/software.yaml"
            application_config = "configs/experiments/resume/application.yaml"
            self._write_config_targets(root, config_path=infra_config, targets="[infrastructure]")
            self._write_config_targets(root, config_path=software_config, targets="[software]")
            self._write_config_targets(
                root,
                config_path=application_config,
                targets="[application]",
                benchmark_pipeline=True,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=infra_config)
            self._append_test_result_entry(
                artifact,
                "02_software",
                software_config,
                "Success: exit_code=0, experiment_lock_written, "
                "state_file_written, state_phase=software, resume_contract_match",
            )
            self._append_test_result_entry(
                artifact,
                "03_application",
                application_config,
                "Success: exit_code=0, experiment_lock_written, "
                "state_file_written, state_phase=application, resume_contract_match",
            )
            state_path = artifact.parent.parent / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "phase_completed": "application",
                        "resume_contract": {"hash": "sha256:fixture-contract"},
                    }
                ),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="`infrastructure`, `software`, `application`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_evidence_doc_runtime_targets_must_cover_config_run_targets(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(root, targets="[infrastructure, software]")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=software, resume_contract_match"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="`infrastructure`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-runtime-target-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml run.targets "
                        "includes software but Runtime targets='infrastructure' "
                        "does not mention it",
                    )
                ],
            )

    def test_evidence_doc_runtime_targets_must_not_claim_unsupported_phase(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(root, targets="[infrastructure]")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="infrastructure, application",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-runtime-target-unsupported",
                        "docs/release_evidence_example.md Runtime targets="
                        "'infrastructure, application' claims application but "
                        "no certified config run.targets or retained state_phase "
                        "evidence supports it",
                    )
                ],
            )

    def test_benchmark_application_config_requires_metric_evidence_markers(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                targets="[application]",
                benchmark_pipeline=True,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=application, "
                    "resume_contract_match"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="`application`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "benchmark-application-evidence-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml has benchmark "
                        "application pipeline but retained success_reason lacks "
                        "benchmark metric evidence markers",
                    )
                ],
            )

    def test_benchmark_application_config_accepts_metric_manifest_evidence(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                targets="[application]",
                benchmark_pipeline=True,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            table = root / "artifacts" / "metrics.csv"
            table.parent.mkdir(parents=True)
            table.write_text("latency_avg (ms)\n1.0\n", encoding="utf-8")
            manifest = root / "artifacts" / "fixture_metrics_manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "kind": "ContinuumBenchmarkMetrics",
                        "tables": [{"path": str(table), "rows": 1}],
                    }
                ),
                encoding="utf-8",
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=application, "
                    "resume_contract_match, benchmark_evidence_found, "
                    "benchmark_metric_tables_found, benchmark_metric_artifacts=%s"
                    % (manifest,)
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Benchmark metric artifact: `%s`\n" % (artifact, manifest),
                    runtime_targets="`application`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_full_control_plane_trace_claim_requires_complete_metric_row(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                targets="[application]",
                benchmark_pipeline=True,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            manifest = self._write_benchmark_manifest(
                root,
                ["started_application (s)"],
                ["1.0"],
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=application, "
                    "resume_contract_match, benchmark_evidence_found, "
                    "benchmark_metric_tables_found, benchmark_metric_artifacts=%s"
                    % (manifest,)
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Benchmark metric artifact: `%s`\n"
                    "This certifies full control-plane trace reproduction.\n"
                    % (artifact, manifest),
                    runtime_targets="`application`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "control-plane-trace-claim-unverified",
                        "docs/release_evidence_example.md claims full control-plane "
                        "trace reproduction but retained benchmark metrics tables lack "
                        "a complete row for: controller_read_workload (s), "
                        "controller_unpacked_workload (s), scheduler_read_pod (s), "
                        "kubelet_pod_received (s), kubelet_applied_sandbox (s), "
                        "started_application (s)",
                    )
                ],
            )

    def test_legacy_complete_metric_row_cannot_qualify_current_trace_claim(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                targets="[application]",
                benchmark_pipeline=True,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            columns = check_release_evidence_artifacts.CONTROL_PLANE_TRACE_COLUMNS
            manifest = self._write_benchmark_manifest(
                root,
                columns,
                ["1.0", "2.0", "3.0", "4.0", "5.0", "6.0"],
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=application, "
                    "resume_contract_match, benchmark_evidence_found, "
                    "benchmark_metric_tables_found, benchmark_metric_artifacts=%s"
                    % (manifest,)
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Benchmark metric artifact: `%s`\n"
                    "This certifies full control-plane trace reproduction.\n"
                    % (artifact, manifest),
                    runtime_targets="`application`",
                ),
                encoding="utf-8",
            )

            issue, = check_release_evidence_artifacts.find_artifact_issues(root)
            self.assertEqual(issue.kind, 'control-plane-trace-claim-unverified')
            self.assertTrue(check_release_evidence_artifacts._benchmark_manifest_has_complete_control_plane_trace(
                check_release_evidence_artifacts.EvidenceArtifact('', root / 'docs/example.md',
                                                                manifest, 'benchmark-metrics-manifest', 1)))

    def test_control_plane_trace_limitation_is_not_treated_as_full_claim(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                targets="[application]",
                benchmark_pipeline=True,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            manifest = self._write_benchmark_manifest(
                root,
                ["started_application (s)"],
                ["1.0"],
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=application, "
                    "resume_contract_match, benchmark_evidence_found, "
                    "benchmark_metric_tables_found, benchmark_metric_artifacts=%s"
                    % (manifest,)
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Benchmark metric artifact: `%s`\n"
                    "This evidence does not certify full control-plane trace reproduction.\n"
                    % (artifact, manifest),
                    runtime_targets="`application`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_claimed_kubernetes_node_ready_stdout_marker_is_required(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=software, resume_contract_match"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "The retained stdout records the Kubernetes node-ready runtime check.\n"
                    % (artifact,),
                    runtime_targets="`software`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-stdout-marker-missing",
                        "docs/release_evidence_example.md claims "
                        "kubernetes-node-ready-runtime-check but retained stdout "
                        "artifacts do not contain: All nodes are Ready",
                    )
                ],
            )

    def test_claimed_kubernetes_node_ready_stdout_marker_passes_when_retained(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=software, resume_contract_match"
                ),
            )
            stdout_artifact = artifact.with_suffix("") / "01_fixture" / "stdout.txt"
            stdout_artifact.write_text(
                "resource_manager.kubernetes: All nodes are Ready\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "The retained stdout records the Kubernetes node-ready runtime check.\n"
                    % (artifact,),
                    runtime_targets="`software`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_local_qemu_config_requires_explicit_host_prerequisites(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(root, config_path=config_path, environment="local-qemu")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Provider profile | `local-qemu` |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    provider_prerequisites="Local fixture provider; no cloud credentials",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-local-qemu-prerequisites-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml uses environment "
                        "local-qemu but Provider / host prerequisites is missing: "
                        "qemu, libvirt, kvm",
                    )
                ],
            )

    def test_local_qemu_host_prerequisites_pass_with_required_markers(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(root, config_path=config_path, environment="local-qemu")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Provider profile | `local-qemu` |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    provider_prerequisites=(
                        "Local QEMU/libvirt/KVM host with SSH access; "
                        "no cloud credentials."
                    ),
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_evidence_doc_must_mention_certified_config_profile_ids(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                environment="local-qemu",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    provider_prerequisites=(
                        "Local QEMU/libvirt/KVM host with SSH access; "
                        "no cloud credentials."
                    ),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-profile-id-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml uses profile "
                        "local-qemu but evidence does not mention it",
                    )
                ],
            )

    def test_evidence_doc_profile_ids_match_exact_tokens(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                environment="local-qemu",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Provider profile | `configs/profiles/environment/local-qemu-cpupin.yaml` |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    provider_prerequisites=(
                        "Local QEMU/libvirt/KVM host with SSH access; "
                        "no cloud credentials."
                    ),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-profile-id-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml uses profile "
                        "local-qemu but evidence does not mention it",
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-profile-field-mismatch",
                        "docs/release_evidence_example.md P-QEMU-01 Provider "
                        "profile='configs/profiles/environment/local-qemu-cpupin.yaml' "
                        "but certified configs use environment profile(s): local-qemu",
                    )
                ],
            )

    def test_single_config_evidence_doc_must_have_profile_fields(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                environment="local-qemu",
                software="fixture-software",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Profile IDs: `local-qemu`, `fixture-software`.\n" % (artifact,),
                    provider_prerequisites=(
                        "Local QEMU/libvirt/KVM host with SSH access; "
                        "no cloud credentials."
                    ),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-profile-field-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml uses environment "
                        "profile local-qemu but has no Provider profile field",
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-profile-field-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/parity/qemu/01.yaml uses software "
                        "profile fixture-software but has no Software profile field",
                    ),
                ],
            )

    def test_evidence_doc_profile_fields_must_match_config_use_profiles(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            self._write_config_targets(
                root,
                config_path=config_path,
                environment="local-qemu",
                software="fixture-software",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Provider profile | `configs/profiles/environment/wrong-provider.yaml` |\n"
                    "| Software profile | `configs/profiles/software/fixture-software.yaml` |\n"
                    "| Result summary path | `%s` |\n"
                    "Profile IDs: `local-qemu`, `fixture-software`.\n" % (artifact,),
                    provider_prerequisites=(
                        "Local QEMU/libvirt/KVM host with SSH access; "
                        "no cloud credentials."
                    ),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-profile-field-mismatch",
                        "docs/release_evidence_example.md P-QEMU-01 Provider "
                        "profile='configs/profiles/environment/wrong-provider.yaml' "
                        "but certified configs use environment profile(s): local-qemu",
                    )
                ],
            )

    def test_artifact_root_field_must_match_test_results_root(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            wrong_root = root / "other" / ".continuum"
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "| Artifact root | `%s` |\n" % (artifact, wrong_root),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-artifact-root-mismatch",
                        "docs/release_evidence_example.md Artifact root='%s' "
                        "but %s is under %s"
                        % (wrong_root, artifact, artifact.parent.parent),
                    )
                ],
            )

    def test_single_result_evidence_doc_must_have_artifact_root_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    include_artifact_root=False,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-artifact-root-missing",
                        "docs/release_evidence_example.md has one primary "
                        "test-results artifact %s but no Artifact root field"
                        % (artifact,),
                    )
                ],
            )

    def test_single_result_evidence_doc_must_have_result_summary_path_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "Result summary:\n\n```text\n%s\n```\n" % (artifact,),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-result-summary-path-missing",
                        "docs/release_evidence_example.md has one primary "
                        "test-results artifact %s but no Result summary path field"
                        % (artifact,),
                    )
                ],
            )

    def test_single_result_evidence_doc_must_have_required_artifacts_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Required artifacts checked",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-required-artifacts-field-missing",
                        "docs/release_evidence_example.md has one primary "
                        "test-results artifact %s but no Required artifacts checked field"
                        % (artifact,),
                    )
                ],
            )

    def test_single_result_evidence_doc_required_artifacts_must_name_baseline_artifacts(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Required artifacts checked | test-results summary |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Required artifacts checked",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-required-artifacts-field-incomplete",
                        "docs/release_evidence_example.md Required artifacts checked="
                        "'test-results summary' is missing: experiment lock, "
                        "state file, stdout artifact, stderr artifact, metadata artifact, "
                        "infrastructure phase evidence",
                    )
                ],
            )

    def test_single_result_evidence_doc_required_artifacts_must_name_teardown_when_claimed(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=infrastructure, "
                    "resume_contract_match, teardown_verified"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Required artifacts checked | test-results summary, experiment lock, "
                    "state file, stdout/stderr/metadata artifacts, "
                    "infrastructure phase evidence |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Required artifacts checked",
                    runtime_targets="`infrastructure`, teardown",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-required-artifacts-field-incomplete",
                        "docs/release_evidence_example.md Required artifacts checked="
                        "'test-results summary, experiment lock, state file, "
                        "stdout/stderr/metadata artifacts, infrastructure phase evidence' "
                        "is missing: teardown evidence",
                    )
                ],
            )

    def test_required_artifacts_field_must_name_aggregate_artifact_kinds(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            evidence_path = root / "docs" / "release_evidence_example.md"
            evidence_path.parent.mkdir(parents=True)
            evidence_path.write_text(
                "| Field | Value |\n"
                "| --- | --- |\n"
                "| Required artifacts checked | test-results summary, experiment lock, "
                "state file, stdout/stderr/metadata artifacts |\n",
                encoding="utf-8",
            )
            artifacts = [
                check_release_evidence_artifacts.EvidenceArtifact(
                    "docs/release_evidence_example.md",
                    evidence_path,
                    root / "logs" / "cloud_static_audit_2026-05-25T000000Z.md",
                    "cloud-static-audit",
                    1,
                ),
                check_release_evidence_artifacts.EvidenceArtifact(
                    "docs/release_evidence_example.md",
                    evidence_path,
                    root / "logs" / "netperf_results.ndjson",
                    "network-ndjson",
                    2,
                ),
                check_release_evidence_artifacts.EvidenceArtifact(
                    "docs/release_evidence_example.md",
                    evidence_path,
                    root / "logs" / "fixture_metrics_manifest.json",
                    "benchmark-metrics-manifest",
                    3,
                ),
            ]

            check_required_artifacts = getattr(
                check_release_evidence_artifacts,
                "_check_evidence_doc_required_artifact_fields",
            )
            self.assertEqual(
                check_required_artifacts(artifacts),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-required-artifacts-field-incomplete",
                        "docs/release_evidence_example.md Required artifacts checked="
                        "'test-results summary, experiment lock, state file, "
                        "stdout/stderr/metadata artifacts' is missing: "
                        "cloud-static audit report, network NDJSON artifact, "
                        "benchmark metrics manifest",
                    )
                ],
            )

    def test_required_artifacts_field_must_not_claim_absent_artifact_kinds(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            evidence_path = root / "docs" / "release_evidence_example.md"
            evidence_path.parent.mkdir(parents=True)
            evidence_path.write_text(
                "| Field | Value |\n"
                "| --- | --- |\n"
                "| Required artifacts checked | test-results summary, experiment lock, "
                "state file, stdout/stderr/metadata artifacts, cloud-static audit report |\n",
                encoding="utf-8",
            )
            artifacts = [
                check_release_evidence_artifacts.EvidenceArtifact(
                    "docs/release_evidence_example.md",
                    evidence_path,
                    root
                    / "artifacts"
                    / ".continuum"
                    / "test_results"
                    / "test_results_2026-05-23_18-35-48.json",
                    "test-results",
                    1,
                )
            ]

            check_required_artifacts = getattr(
                check_release_evidence_artifacts,
                "_check_evidence_doc_required_artifact_fields",
            )
            self.assertEqual(
                check_required_artifacts(artifacts),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-required-artifacts-field-overclaimed",
                        "docs/release_evidence_example.md Required artifacts checked="
                        "'test-results summary, experiment lock, state file, "
                        "stdout/stderr/metadata artifacts, cloud-static audit report' "
                        "claims absent artifact kind(s): cloud-static audit report",
                    )
                ],
            )

    def test_required_artifacts_field_must_name_runtime_phase_evidence(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=application, "
                    "resume_contract_match"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Required artifacts checked | test-results summary, experiment lock, "
                    "state file, stdout/stderr/metadata artifacts |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Required artifacts checked",
                    runtime_targets="`infrastructure`, `software`, `application`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-required-artifacts-field-incomplete",
                        "docs/release_evidence_example.md Required artifacts checked="
                        "'test-results summary, experiment lock, state file, "
                        "stdout/stderr/metadata artifacts' is missing: "
                        "infrastructure phase evidence, software phase evidence, "
                        "application phase evidence",
                    )
                ],
            )

    def test_single_result_evidence_doc_result_summary_path_must_match_artifact(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            wrong_path = artifact.parent / "wrong_summary.json"
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Result summary:\n\n```text\n%s\n```\n" % (wrong_path, artifact),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-result-summary-path-mismatch",
                        "docs/release_evidence_example.md Result summary path='%s' "
                        "but primary test-results artifact is %s"
                        % (wrong_path, artifact),
                    )
                ],
            )

    def test_cleanup_runtime_target_requires_teardown_evidence(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Required artifacts checked | test-results summary, experiment lock, "
                    "state file, stdout/stderr/metadata artifacts, "
                    "infrastructure phase evidence, teardown evidence |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Required artifacts checked",
                    runtime_targets="`infrastructure`, cleanup",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-cleanup-claim-missing-teardown-evidence",
                        "docs/release_evidence_example.md Runtime targets="
                        "'`infrastructure`, cleanup' claims cleanup/teardown but "
                        "no retained test-results success_reason includes "
                        "teardown_verified",
                    )
                ],
            )

    def test_cleanup_runtime_target_passes_with_teardown_evidence(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, "
                    "state_file_written, state_phase=infrastructure, "
                    "resume_contract_match, teardown_verified"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Required artifacts checked | test-results summary, experiment lock, "
                    "state file, stdout/stderr/metadata artifacts, "
                    "infrastructure phase evidence, teardown evidence |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Required artifacts checked",
                    runtime_targets="`infrastructure`, teardown",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_test_results_summary_must_record_top_level_provenance(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            payload.pop("timestamp")
            payload["artifacts_dir"] = str(root / "missing-results-dir")
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-timestamp-missing",
                        "%s has no timestamp" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-artifacts-dir-missing",
                        "%s references missing artifacts_dir %s"
                        % (artifact, root / "missing-results-dir"),
                    ),
                ],
            )

    def test_test_results_summary_timestamp_must_match_filename(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            payload["timestamp"] = "2026-05-23_18-35-49"
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-timestamp-mismatch",
                        "%s timestamp='2026-05-23_18-35-49' expected "
                        "'2026-05-23_18-35-48' from filename" % (artifact,),
                    )
                ],
            )

    def test_test_results_entry_artifacts_must_stay_under_artifacts_dir(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            outside_dir = root / "outside"
            outside_dir.mkdir()
            outside_stdout = outside_dir / "stdout.txt"
            outside_stdout.write_text("outside stdout\n", encoding="utf-8")
            payload["results"][0]["stdout_artifact"] = str(outside_stdout)
            metadata_artifact = Path(payload["results"][0]["metadata_artifact"])
            metadata_artifact.write_text(json.dumps(payload["results"][0]), encoding="utf-8")
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-artifact-outside-artifacts-dir",
                        "%s results[0] stdout_artifact=%s is outside artifacts_dir %s"
                        % (artifact, outside_stdout, artifact.with_suffix("")),
                    )
                ],
            )

    def test_evidence_doc_must_mention_certified_config(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "The exact config path is intentionally omitted here.\n" % (artifact,),
                    mentioned_config_path=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-config-not-mentioned",
                        "docs/release_evidence_example.md P-QEMU-01 does not mention "
                        "certified config configs/experiments/parity/qemu/01.yaml",
                    )
                ],
            )

    def test_single_config_evidence_doc_must_have_config_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "This evidence certifies matrix row P-QEMU-01 and config %s.\n"
                    % (artifact, config_path),
                    mentioned_config_path=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-config-field-missing",
                        "docs/release_evidence_example.md references config %s "
                        "but has no Config field" % (config_path,),
                    )
                ],
            )

    def test_single_config_evidence_doc_config_field_must_match_matrix(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            self._write_matrix(root, config_path=config_path)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            wrong_config = "configs/experiments/parity/qemu/wrong.yaml"
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Config | `%s` |\n"
                    "| Result summary path | `%s` |\n"
                    "This evidence certifies matrix row P-QEMU-01 and config %s.\n"
                    % (wrong_config, artifact, config_path),
                    mentioned_config_path=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-config-field-mismatch",
                        "docs/release_evidence_example.md Config='%s' but matrix "
                        "references config %s" % (wrong_config, config_path),
                    )
                ],
            )

    def test_evidence_doc_must_mention_ready_matrix_row_id(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    matrix_row_id=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-row-id-not-mentioned",
                        "docs/release_evidence_example.md does not mention ready "
                        "matrix row P-QEMU-01",
                    )
                ],
            )

    def test_ready_row_id_mention_must_not_match_subset_prefix(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "This evidence mentions only P-QEMU-01-SW.\n" % (artifact,),
                    matrix_row_id=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-row-id-not-mentioned",
                        "docs/release_evidence_example.md does not mention ready "
                        "matrix row P-QEMU-01",
                    )
                ],
            )

    def test_matrix_row_id_field_must_match_referencing_ready_row(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "This evidence certifies matrix row P-QEMU-01.\n" % (artifact,),
                    matrix_row_id="P-QEMU-02",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-matrix-row-id-mismatch",
                        "docs/release_evidence_example.md Matrix row ID='P-QEMU-02' "
                        "but matrix references rows: P-QEMU-01",
                    )
                ],
            )

    def test_matrix_row_id_field_accepts_milestone_row_ids(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu_kubecontrol_empty/01.yaml"
            evidence_doc = "docs/release_evidence_example.md"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| M2-QEMU-KUBECONTROL-TRACE | `%s` | `certified` | Evidence: `%s`. |\n"
                % (config_path, evidence_doc),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            self._write_config_targets(root, config_path=config_path)
            (root / evidence_doc).write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "This evidence certifies matrix row M2-QEMU-KUBECONTROL-TRACE.\n"
                    % (artifact,),
                    matrix_row_id="M2-QEMU-KUBECONTROL-TRACE",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_single_result_evidence_doc_must_have_matrix_row_id_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "This evidence certifies matrix row P-QEMU-01.\n" % (artifact,),
                    matrix_row_id=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-matrix-row-id-missing",
                        "docs/release_evidence_example.md references rows P-QEMU-01 "
                        "but has no Matrix row ID field",
                    )
                ],
            )

    def test_suite_field_must_match_referencing_ready_row_suite(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n" % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Suite | `wrong_suite` |\n"
                    "| Result summary path | `%s` |\n"
                    "Command: sh scripts/test/"
                    "run_smoke_host.sh qemu_infra_parity\n" % (artifact,),
                    matrix_row_id="P-QEMU-01",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-suite-field-mismatch",
                        "docs/release_evidence_example.md Suite='wrong_suite' "
                        "but matrix references suites: qemu_infra_parity",
                    )
                ],
            )

    def test_single_suite_evidence_doc_must_have_suite_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n" % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            command = (
                "sh scripts/test/run_smoke_host.sh "
                "qemu_infra_parity"
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Command | `%s` |\n"
                    "| Result summary path | `%s` |\n" % (command, artifact),
                    matrix_row_id="P-QEMU-01",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-suite-field-missing",
                        "docs/release_evidence_example.md suite qemu_infra_parity "
                        "has one primary test-results artifact but no Suite field",
                    )
                ],
            )

    def test_single_suite_evidence_doc_must_have_command_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n" % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Suite | `qemu_infra_parity` |\n"
                    "| Result summary path | `%s` |\n"
                    "\nCommand:\n\n```bash\n"
                    "sh scripts/test/"
                    "run_smoke_host.sh qemu_infra_parity\n```\n" % (artifact,),
                    omitted_context_field="Command",
                    matrix_row_id="P-QEMU-01",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-command-field-missing",
                        "docs/release_evidence_example.md suite qemu_infra_parity "
                        "has one primary test-results artifact but no Command field",
                    )
                ],
            )

    def test_single_suite_evidence_doc_command_field_must_match_suite(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n" % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, config_path=config_path)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Suite | `qemu_infra_parity` |\n"
                    "| Result summary path | `%s` |\n"
                    "Command: sh scripts/test/"
                    "run_smoke_host.sh qemu_infra_parity\n" % (artifact,),
                    matrix_row_id="P-QEMU-01",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-command-field-mismatch",
                        "docs/release_evidence_example.md Command='fixture command' "
                        "but suite qemu_infra_parity expects 'sh "
                        "scripts/test/run_smoke_host.sh "
                        "qemu_infra_parity'",
                    )
                ],
            )

    def test_each_evidence_doc_must_name_a_primary_artifact(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `configs/experiments/parity/qemu/01.yaml` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n"
                "| M1-CORE | core | `core-ready` | "
                "Evidence: `docs/release_evidence_empty.md`. |\n",
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    runtime_targets="`infrastructure`, `software`",
                ),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_empty.md").write_text(
                self._evidence_text(
                    "This document intentionally has no artifact path.\n",
                    mentioned_config_path=None,
                    matrix_row_id="M1-CORE",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-primary-artifact-missing",
                        "docs/release_evidence_empty.md names no primary artifact path",
                    )
                ],
            )

    def test_evidence_doc_records_ready_row_suite_command(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n" % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            command = (
                "sh scripts/test/run_smoke_host.sh "
                "qemu_infra_parity"
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Command | `%s` |\n"
                    "| Suite | `qemu_infra_parity` |\n"
                    "| Result summary path | `%s` |\n" % (command, artifact),
                    omitted_context_field="Command",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_ready_row_suite_command_must_be_recorded_in_evidence_doc(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n" % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-command-missing-for-suite",
                        "docs/release_evidence_example.md P-QEMU-01 uses suite "
                        "qemu_infra_parity but evidence does not record 'sh "
                        "scripts/test/run_smoke_host.sh "
                        "qemu_infra_parity'",
                    )
                ],
            )

    def test_ready_row_suite_command_mapping_must_exist(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | suite `custom_cert_suite` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-suite-wrapper-unknown",
                        "docs/release_evidence_example.md P-QEMU-01 uses suite "
                        "custom_cert_suite but no wrapper command mapping exists",
                    )
                ],
            )

    def test_evidence_doc_mentions_ready_row_wrapper_scenario(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Scenario | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | wrapper scenario `infra_one_vm` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Wrapper scenario | `infra_one_vm` |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    mentioned_config_path=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_ready_row_wrapper_scenario_must_be_recorded_in_evidence_doc(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Scenario | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | wrapper scenario `infra_one_vm` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    mentioned_config_path=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-wrapper-scenario-missing",
                        "docs/release_evidence_example.md P-QEMU-01 uses wrapper scenario "
                        "infra_one_vm but evidence does not mention it",
                    )
                ],
            )

    def test_subset_evidence_must_name_parent_noncertification_scope(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01-SW | `%s` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n"
                % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Matrix row ID: `P-QEMU-01-SW`\n\n"
                    "This evidence does not certify image-classification "
                    "metric artifacts.\n" % (artifact,),
                    matrix_row_id="P-QEMU-01-SW",
                    runtime_targets="`infrastructure`, `software`",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-subset-parent-scope-missing",
                        "docs/release_evidence_example.md P-QEMU-01-SW must state "
                        "that it does not certify parent row P-QEMU-01",
                    )
                ],
            )

    def test_subset_evidence_runtime_targets_must_include_software(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01-SW | `%s` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n"
                % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n\n"
                    "This evidence does not certify parent row P-QEMU-01.\n"
                    "This evidence does not certify image-classification "
                    "metric artifacts.\n" % (artifact,),
                    runtime_targets="`infrastructure`",
                    matrix_row_id="P-QEMU-01-SW",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-subset-runtime-missing-software",
                        "docs/release_evidence_example.md P-QEMU-01-SW is a "
                        "software-only subset row but Runtime targets does not "
                        "include software",
                    )
                ],
            )

    def test_subset_evidence_runtime_targets_must_not_include_application(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01-SW | `%s` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n"
                % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n\n"
                    "This evidence does not certify parent row P-QEMU-01.\n"
                    "This evidence does not certify image-classification "
                    "metric artifacts.\n" % (artifact,),
                    runtime_targets="`infrastructure`, `software`, `application`",
                    matrix_row_id="P-QEMU-01-SW",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-subset-runtime-includes-application",
                        "docs/release_evidence_example.md P-QEMU-01-SW is a subset "
                        "row but Runtime targets includes application",
                    )
                ],
            )

    def test_subset_evidence_must_exclude_image_classification_metric_artifacts(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01-SW | `%s` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n"
                % (config_path,),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n\n"
                    "This evidence does not certify parent row P-QEMU-01.\n" % (artifact,),
                    runtime_targets="`infrastructure`, `software`",
                    matrix_row_id="P-QEMU-01-SW",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-subset-metric-scope-missing",
                        "docs/release_evidence_example.md P-QEMU-01-SW must state "
                        "that image-classification metric artifacts are not certified "
                        "by the software-only subset evidence",
                    )
                ],
            )

    def test_evidence_doc_requires_source_context(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Git commit",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-context-field-missing",
                        "docs/release_evidence_example.md missing Git commit",
                    )
                ],
            )

    def test_evidence_doc_requires_hex_git_commit(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    git_commit="not-a-commit",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-git-commit-invalid",
                        "docs/release_evidence_example.md Git commit='not-a-commit' "
                        "is not a 7-40 character hexadecimal commit",
                    )
                ],
            )

    def test_single_result_evidence_doc_must_have_runner_context_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Runner user | `continuum-smoke` |\n"
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Runner context",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-runner-context-field-missing",
                        "docs/release_evidence_example.md has one primary "
                        "test-results artifact %s but no Runner context field"
                        % (artifact,),
                    )
                ],
            )

    def test_evidence_docs_may_use_distinct_clean_source_commits(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/parity/qemu/01.yaml"
            evidence_doc_a = "docs/release_evidence_a.md"
            evidence_doc_b = "docs/release_evidence_b.md"
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Config | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | `%s` | `certified` | Evidence: `%s`. |\n"
                "| P-QEMU-02 | `%s` | `certified` | Evidence: `%s`. |\n"
                % (config_path, evidence_doc_a, config_path, evidence_doc_b),
                encoding="utf-8",
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / evidence_doc_a).write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    git_commit="abcdef0",
                    matrix_row_id="P-QEMU-01",
                ),
                encoding="utf-8",
            )
            (root / evidence_doc_b).write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    git_commit="1234567",
                    matrix_row_id="P-QEMU-02",
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_evidence_doc_requires_iso_date(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    date="23-05-2026",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-date-invalid",
                        "docs/release_evidence_example.md Date='23-05-2026' must use YYYY-MM-DD",
                    )
                ],
            )

    def test_test_results_date_must_match_evidence_doc_date(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    date="2026-05-24",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-date-evidence-date-mismatch",
                        "docs/release_evidence_example.md references %s dated "
                        "2026-05-23 but evidence Date=2026-05-24" % (artifact,),
                    )
                ],
            )

    def test_dated_evidence_doc_date_must_match_filename(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            evidence_doc = "docs/release_evidence_example_2026-05-24.md"
            self._write_matrix(
                root,
                config_path="configs/experiments/parity/qemu/01.yaml",
                evidence_doc=evidence_doc,
            )
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / evidence_doc).write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    date="2026-05-23",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-date-filename-mismatch",
                        "docs/release_evidence_example_2026-05-24.md Date='2026-05-23' "
                        "does not match filename date 2026-05-24",
                    )
                ],
            )

    def test_evidence_doc_requires_limitations_scope(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    include_limitations=False,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-limitations-missing",
                        "docs/release_evidence_example.md missing limitations or "
                        "non-certification scope",
                    )
                ],
            )

    def test_evidence_doc_requires_runtime_scope(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    include_runtime_scope=False,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-runtime-scope-missing",
                        "docs/release_evidence_example.md missing Runtime targets field",
                    )
                ],
            )

    def test_state_phase_text_does_not_replace_runtime_targets_field(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "The retained summary recorded `state_phase=infrastructure`.\n"
                    % (artifact,),
                    include_runtime_scope=False,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-runtime-scope-missing",
                        "docs/release_evidence_example.md missing Runtime targets field",
                    )
                ],
            )

    def test_evidence_doc_requires_provider_host_prerequisites(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/01.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    omitted_context_field="Provider / host prerequisites",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-prerequisites-missing",
                        "docs/release_evidence_example.md missing Provider / host prerequisites",
                    )
                ],
            )

    def test_certified_row_config_must_appear_in_test_results(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root, config_path="configs/experiments/parity/qemu/expected.yaml")
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (artifact,),
                    mentioned_config_path="configs/experiments/parity/qemu/expected.yaml",
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "evidence-doc-config-not-run",
                        "docs/release_evidence_example.md P-QEMU-01 expected "
                        "configs/experiments/parity/qemu/expected.yaml in retained test-results",
                    )
                ],
            )

    def test_nonready_row_action_text_does_not_create_ready_claim(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Legacy Row | Old Public Surface | Related Rework YAML / Profile | "
                "Status | Certification Action |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| P-QEMU-01 | legacy | surface | "
                "`configs/experiments/parity/qemu/expected.yaml` | "
                "`ported-unverified` | Do not mark `certified` until VM evidence exists. |\n",
                encoding="utf-8",
            )
            self.assertEqual(check_release_evidence_artifacts.iter_ready_row_claims(root), [])

    def test_artifact_audit_summary_count_must_match_extracted_artifacts(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "| Primary artifacts checked | 2 |\n" % (artifact,)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "artifact-audit-summary-mismatch",
                        "docs/release_evidence_example.md Primary artifacts checked='2' "
                        "expected '1'",
                    )
                ],
            )

    def test_artifact_audit_summary_section_requires_summary_fields(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n\n"
                    "Local release-evidence artifact audit on the certification host:\n\n"
                    "| Field | Value |\n"
                    "| --- | --- |\n"
                    "| Command | `sh scripts/test/run_smoke_host.sh release-artifact-audit` |\n"
                    "| Result | `TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=0` |\n"
                    % (artifact,)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "artifact-audit-summary-field-missing",
                        "docs/release_evidence_example.md missing Primary artifacts checked",
                    )
                ],
            )

    def test_artifact_audit_summary_command_is_section_scoped(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n\n"
                    "Local release-evidence artifact audit on the certification host:\n\n"
                    "| Field | Value |\n"
                    "| --- | --- |\n"
                    "| Command | `wrong command` |\n"
                    "| Primary artifacts checked | 1 |\n"
                    "| Result | `TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=0` |\n"
                    % (artifact,)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "artifact-audit-summary-mismatch",
                        "docs/release_evidence_example.md Command='wrong command' "
                        "expected 'sh "
                        "scripts/test/run_smoke_host.sh release-artifact-audit'",
                    )
                ],
            )

    def test_artifact_audit_summary_result_must_match_issue_count(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "| Result | TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=1 |\n" % (artifact,)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "artifact-audit-summary-mismatch",
                        "docs/release_evidence_example.md Result="
                        "'TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=1' expected "
                        "'TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=0'",
                    )
                ],
            )

    def test_failed_test_results_artifact_is_reported(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact, failed=1)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            issues = check_release_evidence_artifacts.find_artifact_issues(root)

            self.assertIn(
                check_release_evidence_artifacts.EvidenceArtifactIssue(
                    "test-results-failed",
                    "%s failed=1" % (artifact,),
                ),
                issues,
            )

    def test_test_results_success_reason_must_include_runtime_markers(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(
                artifact,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, state_file_written, "
                    "state_phase=infrastructure"
                ),
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-success-reason-missing-token",
                        "%s results[0] success_reason missing resume_contract_match"
                        % (artifact,),
                    )
                ],
            )

    def test_test_results_entry_must_record_runtime_metadata(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            payload["results"][0].pop("config_path")
            payload["results"][0].pop("start_time")
            payload["results"][0]["execution_time"] = -1
            payload["results"][0]["timed_out"] = True
            payload["results"][0]["base_images_rebuilt"] = "not-a-list"
            payload["results"][0]["parameter_overrides"] = "not-a-mapping"
            metadata_artifact = Path(payload["results"][0]["metadata_artifact"])
            metadata_artifact.write_text(json.dumps(payload["results"][0]), encoding="utf-8")
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-config-path-missing",
                        "%s results[0] has no config_path" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-start-time-missing",
                        "%s results[0] has no start_time" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-execution-time-invalid",
                        "%s results[0] execution_time=-1" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-timed-out",
                        "%s results[0] timed_out=True" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-base-images-invalid",
                        "%s results[0] base_images_rebuilt='not-a-list'" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-parameter-overrides-invalid",
                        "%s results[0] parameter_overrides='not-a-mapping'" % (artifact,),
                    ),
                ],
            )

    def test_test_results_entry_artifacts_must_exist(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            missing_stdout = payload["results"][0]["stdout_artifact"]
            Path(missing_stdout).unlink()
            payload["results"][0].pop("stderr_artifact")
            metadata_artifact = Path(payload["results"][0]["metadata_artifact"])
            metadata_artifact.write_text(json.dumps(payload["results"][0]), encoding="utf-8")
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-artifact-missing",
                        "%s results[0] stdout_artifact references missing %s"
                        % (artifact, missing_stdout),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-artifact-field-missing",
                        "%s results[0] has no stderr_artifact" % (artifact,),
                    ),
                ],
            )

    def test_test_results_metadata_artifact_must_be_valid_json_mapping(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            metadata_artifact = Path(payload["results"][0]["metadata_artifact"])
            metadata_artifact.write_text("not-json", encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            issues = check_release_evidence_artifacts.find_artifact_issues(root)

            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].kind, "test-results-entry-metadata-json-invalid")
            self.assertIn(str(metadata_artifact), issues[0].detail)

    def test_test_results_metadata_artifact_must_match_summary(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(artifact)
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            metadata_artifact = Path(payload["results"][0]["metadata_artifact"])
            metadata = json.loads(metadata_artifact.read_text(encoding="utf-8"))
            metadata["config_path"] = "configs/experiments/parity/qemu/other.yaml"
            metadata_artifact.write_text(json.dumps(metadata), encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Result summary path | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "test-results-entry-metadata-mismatch",
                        "%s results[0] metadata config_path="
                        "'configs/experiments/parity/qemu/other.yaml' expected "
                        "'configs/experiments/parity/qemu/01.yaml'" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_required_gate_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text(failing_gate="unit unittest discovery")
                + self._release_readiness_text(),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-required-gate-failed",
                        "%s: - unit unittest discovery: FAIL (1)" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_gate_policy_keeps_historical_requirements(self):
        historical = self._required_gates_text()
        retired = ("unit unittest discovery", "e2e unittest discovery")
        current = historical
        for gate in retired:
            row = "- %s: PASS\n" % gate
            self.assertIn(row, historical)
            without_gate = historical.replace(row, "")
            self.assertIsNone(
                check_release_evidence_artifacts._required_gates_pass_text(without_gate)
            )
            current = current.replace(row, "")

        marker = "- Gate policy: combined-unittest-v1\n"
        metadata = "## Metadata\n" + marker + "\n"
        self.assertEqual(
            check_release_evidence_artifacts._required_gates_pass_text(metadata + current),
            "PASS",
        )
        self.assertIsNone(
            check_release_evidence_artifacts._required_gates_pass_text(
                current + "\n## Output Excerpts\n```\n" + marker + "```\n"
            )
        )
        for invalid in (metadata + marker, metadata.replace("v1", "v9")):
            with self.subTest(metadata=invalid), tempfile.TemporaryDirectory() as tempdir:
                root = Path(tempdir)
                artifact = root / "audit.md"
                artifact.write_text(invalid + current + self._release_readiness_text())
                self.assertEqual(
                    check_release_evidence_artifacts.check_cloud_static_audit_report(
                        artifact, "audit.md", artifact,
                    )[0].kind,
                    "cloud-audit-gate-policy-invalid",
                )

    def test_cloud_static_audit_summary_counts_match_evidence_doc(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            marker_line = "- " + "TO" + "DO/" + "FIX" + "ME debt scan: MATCHES FOUND (2)\n"
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + "## Informational Checks\n"
                + "- release evidence artifact audit: OK\n"
                + "- M1 pre-tag readiness check: FINDINGS OR UNAVAILABLE (1)\n"
                + marker_line
                + "\n"
                "## Output Excerpts\n"
                "### docs path reference check\n"
                "TOTAL_MISSING_REFERENCES=0\n"
                "### public release-claims check\n"
                "TOTAL_RELEASE_CLAIM_ISSUES=0\n"
                "### release certification matrix check\n"
                "TOTAL_RELEASE_MATRIX_ISSUES=0\n"
                "### release evidence artifact audit\n"
                "TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=0\n"
                "### M1 pre-tag readiness check\n"
                "TOTAL_RELEASE_PRETAG_ISSUES=9\n"
                "### unit unittest discovery\n"
                "Ran 3 tests in 0.1s\n"
                "### e2e unittest discovery\n"
                "Ran 2 tests in 0.1s\n"
                "### combined unittest discovery\n"
                "Ran 5 tests in 0.2s\n"
                "### combined pytest suite\n"
                "5 passed in 0.3s\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Report | `%s` |\n"
                    "| Unit unittest discovery | 3 tests OK |\n"
                    "| E2E unittest discovery | 2 tests OK |\n"
                    "| Combined unittest discovery | 5 tests OK |\n"
                    "| Pytest mirror | 5 passed |\n"
                    "| Marker debt scan | MATCHES FOUND (2) |\n" % (artifact,)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [],
            )

    def test_cloud_static_audit_records_ready_suite_prereqs(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text()
                + "## Commands Executed\n"
                "1. python3 -B scripts/test/run_tests.py --check-prereqs "
                "--suite qemu_infra_parity\n",
                encoding="utf-8",
            )
            command = (
                "sh scripts/test/run_smoke_host.sh "
                "qemu_infra_parity"
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Command | `%s` |\n| Report | `%s` |\n" % (command, artifact)
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_cloud_static_audit_records_all_parity_suite_prereqs(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            (root / "scripts" / "test").mkdir(parents=True)
            (root / "scripts" / "test" / "test_config.json").write_text(
                json.dumps(
                    {
                        "test_suites": {
                            "qemu_infra_parity": {
                                "directories": ["configs/experiments/parity/qemu/"]
                            },
                            "smoke": {
                                "directories": ["configs/experiments/smoke/"]
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text()
                + "## Commands Executed\n"
                "1. python3 -B scripts/test/run_tests.py --check-prereqs "
                "--suite qemu_infra_parity\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_cloud_static_audit_must_record_all_parity_suite_prereqs(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            (root / "scripts" / "test").mkdir(parents=True)
            (root / "scripts" / "test" / "test_config.json").write_text(
                json.dumps(
                    {
                        "test_suites": {
                            "qemu_infra_parity": {
                                "directories": ["configs/experiments/parity/qemu/"]
                            },
                            "qemu_k8s_image_parity": {
                                "directories": [
                                    "configs/experiments/parity/qemu_k8s_image/"
                                ]
                            },
                            "smoke": {
                                "directories": ["configs/experiments/smoke/"]
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text()
                + "## Commands Executed\n"
                "1. python3 -B scripts/test/run_tests.py --check-prereqs "
                "--suite qemu_infra_parity\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-parity-suite-prereq-missing",
                        "%s missing --check-prereqs coverage for parity suite "
                        "qemu_k8s_image_parity" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_accepts_registry_cache_preflight_for_parity_suite(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| M2-QEMU-KUBECONTROL-EMPTY | suite `qemu_kubecontrol_empty_parity` | "
                "`certified` | Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            (root / "scripts" / "test").mkdir(parents=True)
            (root / "scripts" / "test" / "test_config.json").write_text(
                json.dumps(
                    {
                        "test_suites": {
                            "qemu_kubecontrol_empty_parity": {
                                "directories": [
                                    "configs/experiments/parity/qemu_kubecontrol_empty/"
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            readiness_text = self._release_readiness_text(
                infra_prereq_status=None,
            ).replace(
                "## Output Excerpts\n",
                "- QEMU kubecontrol empty parity suite prerequisites: OK\n\n"
                "## Output Excerpts\n",
            )
            artifact.write_text(
                self._required_gates_text()
                + readiness_text
                + "## Commands Executed\n"
                "1. python3 -B scripts/test/prime_local_registry_cache.py "
                "--suite qemu_kubecontrol_empty_parity --check-only\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Command | `sh scripts/test/run_smoke_host.sh qemu_kubecontrol_empty_parity` |\n"
                    "| Report | `%s` |\n" % (artifact,),
                    matrix_row_id="M2-QEMU-KUBECONTROL-EMPTY",
                    mentioned_config_path=None,
                ),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_cloud_static_audit_must_record_ready_suite_prereqs(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text()
                + "## Commands Executed\n"
                "1. python3 -B scripts/test/run_tests.py --list-suites\n",
                encoding="utf-8",
            )
            command = (
                "sh scripts/test/run_smoke_host.sh "
                "qemu_infra_parity"
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Command | `%s` |\n| Report | `%s` |\n" % (command, artifact)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-ready-suite-prereq-missing",
                        "%s missing --check-prereqs coverage for ready suite "
                        "qemu_infra_parity" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_requires_ready_suite_prereq_status_ok(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "release_certification_matrix.md").write_text(
                "| ID | Suite | Status | Certification Action |\n"
                "| --- | --- | --- | --- |\n"
                "| P-QEMU-01 | suite `qemu_infra_parity` | `certified` | "
                "Evidence: `docs/release_evidence_example.md`. |\n",
                encoding="utf-8",
            )
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(
                    infra_prereq_status="FINDINGS OR UNAVAILABLE (1)"
                )
                + "## Commands Executed\n"
                "1. python3 -B scripts/test/run_tests.py --check-prereqs "
                "--suite qemu_infra_parity\n",
                encoding="utf-8",
            )
            command = (
                "sh scripts/test/run_smoke_host.sh "
                "qemu_infra_parity"
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Command | `%s` |\n| Report | `%s` |\n" % (command, artifact)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-ready-suite-prereq-status-not-ok",
                        "%s ready suite qemu_infra_parity prereq status QEMU infra "
                        "parity suite prerequisites='FINDINGS OR UNAVAILABLE (1)' "
                        "expected OK" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_summary_count_mismatch_is_reported(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text()
                + "### unit unittest discovery\n"
                "Ran 3 tests in 0.1s\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Report | `%s` |\n"
                    "| Unit unittest discovery | 4 tests OK |\n" % (artifact,)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-evidence-summary-mismatch",
                        "docs/release_evidence_example.md Unit unittest discovery="
                        "'4 tests OK' expected '3 tests OK' from %s" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_missing_required_gate_is_reported(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            omitted_gate = "public release-claims check"
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            required_lines = [
                "## Required Gates\n",
                *(
                    "- %s: PASS\n" % (gate,)
                    for gate in check_release_evidence_artifacts.HISTORICAL_CLOUD_AUDIT_GATES
                    if gate != omitted_gate
                ),
                "\n",
            ]
            artifact.write_text(
                "".join(required_lines) + self._release_readiness_text(),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-required-gate-missing",
                        "%s missing required gate %s" % (artifact, omitted_gate),
                    )
                ],
            )

    def test_cloud_static_audit_latest_generated_report_is_accepted(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            report_dir = root / "logs" / "cloud_static_audit"
            report_dir.mkdir(parents=True)
            older_report = report_dir / "cloud_static_audit_2026-05-23T000000Z.md"
            latest_report = report_dir / "cloud_static_audit_2026-05-23T001000Z.md"
            report_text = self._required_gates_text() + self._release_readiness_text()
            older_report.write_text(report_text, encoding="utf-8")
            latest_report.write_text(report_text, encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (latest_report,)),
                encoding="utf-8",
            )

            self.assertEqual(check_release_evidence_artifacts.find_artifact_issues(root), [])

    def test_cloud_static_audit_must_reference_latest_generated_report(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            report_dir = root / "logs" / "cloud_static_audit"
            report_dir.mkdir(parents=True)
            older_report = report_dir / "cloud_static_audit_2026-05-23T000000Z.md"
            latest_report = report_dir / "cloud_static_audit_2026-05-23T001000Z.md"
            report_text = self._required_gates_text() + self._release_readiness_text()
            older_report.write_text(report_text, encoding="utf-8")
            latest_report.write_text(report_text, encoding="utf-8")
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (older_report,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-report-not-latest",
                        "docs/release_evidence_example.md references %s but latest "
                        "cloud audit report is %s" % (older_report, latest_report),
                    )
                ],
            )

    def test_cloud_static_audit_requires_pretag_readiness_informational_check(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(include_pretag_status=False),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-informational-check-missing",
                        "%s missing informational check M1 pre-tag readiness check"
                        % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_requires_artifact_audit_informational_check(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(include_artifact_status=False),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-informational-check-missing",
                        "%s missing informational check release evidence artifact audit"
                        % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_requires_parseable_artifact_audit_total(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(include_artifact_total=False),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-artifact-audit-total-missing",
                        "%s missing TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES output"
                        % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_rejects_nonzero_artifact_audit_total(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text() + self._release_readiness_text(artifact_total=1),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-artifact-audit-total-nonzero",
                        "%s TOTAL_RELEASE_EVIDENCE_ARTIFACT_ISSUES=1 expected 0"
                        % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_requires_release_zero_totals(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(include_claim_total=False),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-zero-total-missing",
                        "%s missing TOTAL_RELEASE_CLAIM_ISSUES output" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_rejects_nonzero_release_totals(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(docs_total=2, matrix_total=1),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-zero-total-nonzero",
                        "%s TOTAL_MISSING_REFERENCES=2 expected 0" % (artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-zero-total-nonzero",
                        "%s TOTAL_RELEASE_MATRIX_ISSUES=1 expected 0" % (artifact,),
                    ),
                ],
            )

    def test_cloud_static_audit_requires_parseable_pretag_total(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(include_pretag_total=False),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-pretag-total-missing",
                        "%s missing TOTAL_RELEASE_PRETAG_ISSUES output" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_pretag_ok_requires_zero_total(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(pretag_status="OK", pretag_total=1),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-pretag-status-total-mismatch",
                        "%s M1 pre-tag readiness check='OK' but "
                        "TOTAL_RELEASE_PRETAG_ISSUES=1" % (artifact,),
                    )
                ],
            )

    def test_cloud_static_audit_pretag_findings_requires_nonzero_total(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            artifact = root / "logs" / "cloud_static_audit_2026-05-23T000000Z.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(
                self._required_gates_text()
                + self._release_readiness_text(
                    pretag_status="FINDINGS OR UNAVAILABLE (1)",
                    pretag_total=0,
                ),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text("| Report | `%s` |\n" % (artifact,)),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "cloud-audit-pretag-status-total-mismatch",
                        "%s M1 pre-tag readiness check='FINDINGS OR UNAVAILABLE (1)' "
                        "but TOTAL_RELEASE_PRETAG_ISSUES=0" % (artifact,),
                    )
                ],
            )

    def test_benchmark_manifest_requires_existing_nonempty_tables(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            result_summary = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            table = root / "artifacts" / "metrics.csv"
            table.parent.mkdir(parents=True)
            table.write_text("latency_avg (ms)\n1.0\n", encoding="utf-8")
            manifest = root / "artifacts" / "run_metrics_manifest.json"
            self._write_test_results(
                result_summary,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, state_file_written, "
                    "state_phase=application, resume_contract_match, "
                    "benchmark_metric_artifacts=%s" % (manifest,)
                ),
            )
            manifest.write_text(
                json.dumps(
                    {
                        "kind": "ContinuumBenchmarkMetrics",
                        "tables": [{"path": str(table), "rows": 1}],
                    }
                ),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Latest benchmark metric artifact:\n"
                    "`%s`\n" % (result_summary, manifest)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [],
            )

    def test_specialized_artifact_must_be_linked_from_test_results(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            result_summary = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            table = root / "artifacts" / "metrics.csv"
            table.parent.mkdir(parents=True)
            table.write_text("latency_avg (ms)\n1.0\n", encoding="utf-8")
            manifest = root / "artifacts" / "run_metrics_manifest.json"
            self._write_test_results(result_summary)
            manifest.write_text(
                json.dumps(
                    {
                        "kind": "ContinuumBenchmarkMetrics",
                        "tables": [{"path": str(table), "rows": 1}],
                    }
                ),
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Latest benchmark metric artifact:\n"
                    "`%s`\n" % (result_summary, manifest)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "specialized-artifact-not-linked-from-test-results",
                        "docs/release_evidence_example.md references %s but no retained "
                        "test-results success_reason names it" % (manifest,),
                    )
                ],
            )

    def test_network_ndjson_requires_json_lines(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_matrix(root)
            result_summary = (
                root
                / "artifacts"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            artifact = root / "artifacts" / "netperf_results_2026-05-23.ndjson"
            artifact.parent.mkdir(parents=True)
            self._write_test_results(
                result_summary,
                success_reason=(
                    "Success: exit_code=0, experiment_lock_written, state_file_written, "
                    "state_phase=infrastructure, resume_contract_match, "
                    "network_validation_results=%s" % (artifact,)
                ),
            )
            artifact.write_text(
                json.dumps(
                    {
                        "source": "cloud",
                        "target": "edge",
                        "direction": "latency",
                        "output": "ok",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Latest validation artifact:\n%s\n" % (result_summary, artifact)
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [],
            )

    def test_certified_network_emulation_requires_network_artifact(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/smoke/network_netperf_two_vm.yaml"
            self._write_matrix(
                root,
                config_path=config_path,
                claim_text="Netperf artifact exists for network profile evidence",
            )
            self._write_config_targets(
                root,
                config_path=config_path,
                network_emulation=True,
            )
            result_summary = (
                root
                / "artifacts"
                / "network_netperf_two_vm"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            self._write_test_results(result_summary, config_path=config_path)
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n" % (result_summary,),
                    runtime_targets="`infrastructure`",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "network-emulation-evidence-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/smoke/network_netperf_two_vm.yaml enables "
                        "network emulation but retained evidence does not link or reference "
                        "a same-run network NDJSON artifact",
                    )
                ],
            )

    def test_certified_network_emulation_accepts_same_run_network_artifact(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/smoke/network_netperf_two_vm.yaml"
            self._write_matrix(
                root,
                config_path=config_path,
                claim_text="Netperf artifact exists for network profile evidence",
            )
            self._write_config_targets(
                root,
                config_path=config_path,
                network_emulation=True,
            )
            run_root = root / "artifacts" / "network_netperf_two_vm" / ".continuum"
            result_summary = (
                run_root
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            network_artifact = (
                run_root
                / "logs"
                / "network_validation"
                / "netperf_results_2026-05-23_18:35:48.ndjson"
            )
            self._write_test_results(result_summary, config_path=config_path)
            network_artifact.parent.mkdir(parents=True)
            network_artifact.write_text(
                json.dumps(
                    {
                        "source": "cloud",
                        "target": "endpoint",
                        "direction": "throughput",
                        "output": "ok",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Structured netperf artifact:\n%s\n"
                    % (result_summary, network_artifact),
                    runtime_targets="`infrastructure`",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [],
            )

    def test_network_artifact_must_match_retained_run_root(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            config_path = "configs/experiments/smoke/network_netperf_two_vm.yaml"
            self._write_matrix(
                root,
                config_path=config_path,
                claim_text="Netperf artifact exists for network profile evidence",
            )
            self._write_config_targets(
                root,
                config_path=config_path,
                network_emulation=True,
            )
            result_summary = (
                root
                / "artifacts"
                / "network_netperf_two_vm"
                / ".continuum"
                / "test_results"
                / "test_results_2026-05-23_18-35-48.json"
            )
            network_artifact = (
                root
                / "artifacts"
                / "other_run"
                / ".continuum"
                / "logs"
                / "network_validation"
                / "netperf_results_2026-05-23_18:35:48.ndjson"
            )
            self._write_test_results(result_summary, config_path=config_path)
            network_artifact.parent.mkdir(parents=True)
            network_artifact.write_text(
                json.dumps(
                    {
                        "source": "cloud",
                        "target": "endpoint",
                        "direction": "throughput",
                        "output": "ok",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "docs" / "release_evidence_example.md").write_text(
                self._evidence_text(
                    "| Result summary path | `%s` |\n"
                    "Structured netperf artifact:\n%s\n"
                    % (result_summary, network_artifact),
                    runtime_targets="`infrastructure`",
                    mentioned_config_path=config_path,
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                check_release_evidence_artifacts.find_artifact_issues(root),
                [
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "specialized-artifact-not-linked-from-test-results",
                        "docs/release_evidence_example.md references %s but no retained "
                        "test-results success_reason names it" % (network_artifact,),
                    ),
                    check_release_evidence_artifacts.EvidenceArtifactIssue(
                        "network-emulation-evidence-missing",
                        "docs/release_evidence_example.md P-QEMU-01 config "
                        "configs/experiments/smoke/network_netperf_two_vm.yaml enables "
                        "network emulation but retained evidence does not link or reference "
                        "a same-run network NDJSON artifact",
                    ),
                ],
            )


if __name__ == "__main__":
    unittest.main()
