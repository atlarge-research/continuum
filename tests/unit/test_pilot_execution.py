"""Offline checks for the staged canonical local pilot coordinator."""

from contextlib import contextmanager, ExitStack
from dataclasses import replace
import hashlib
import json
import os
import shlex
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from jinja2 import Environment
import yaml

from infrastructure import pinned_image_registry, owned_registry
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.qemu.qemu import BaseRecipe
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.resolved_lock import load_lock, prepare_lock
from input.configuration.runtime_receipt import (
    ReceiptDurabilityError, canonical_json, write_private_receipt,
)
from modules import pilot_execution
from modules.benchmarks.execution import BenchmarkExecution, BenchmarkFailure
from modules.benchmarks.result_bundle import load_result_bundle
from modules.infrastructure.qemu import python_bootstrap
from modules.infrastructure.qemu import runtime as qemu_runtime
from modules.infrastructure.qemu.deployment_state import write_state
from modules.infrastructure.qemu.placement import HostCapacity
from modules.pilot_execution import (
    _base_installer,
    _base_recipes,
    _invocation,
    _trusted_ancestors,
    run_pilot,
)
from tests.unit.pilot_fixtures import PilotCase, pilot_case, successful_play


class PilotExecutionTests(PilotCase):
    fail_transport_cleanup = False

    def test_ordinary_three_legs_derive_reservations_without_receipt_or_config_rewrite(self):
        self.assertEqual(self.benchmark_continuation(
            producer="retained", produce_entries=True, cli=True,
        ), 0)
        self.assertEqual(list(self.cli_paths), ["infrastructure", "software", "benchmark"])
        infrastructure = self.cli_paths["infrastructure"]
        software = self.cli_paths["software"]
        benchmark = self.cli_paths["benchmark"]
        initial = (infrastructure / "deployment_state.json").read_bytes()
        installed = (software / "deployment_state.json").read_bytes()
        self.assertEqual((software / "predecessor_state.json").read_bytes(), initial)
        self.assertEqual((benchmark / "predecessor_state.json").read_bytes(), installed)
        self.assertEqual(json.loads(initial)["deployment_id"],
                         json.loads(installed)["deployment_id"])
        self.assertTrue(self.normal_base_ips)
        self.assertEqual(len(self.workload_ips), 4)

    def test_ordinary_three_legs_support_the_single_endpoint_smoke_topology(self):
        self.assertEqual(self.benchmark_continuation(
            producer="retained", produce_entries=True, cli=True, endpoint_count=1,
        ), 0)
        self.assertEqual(len(self.cli_paths), 3)
        self.assertEqual(len(self.workload_ips), 3)

    def test_runner_handoff_binds_source_and_nonce_before_any_phase_dispatch(self):
        """Reject mismatched source or reused nonce before coordinator dispatch."""
        source = self.fresh_case(software=False, delete=True)
        prepared = prepare_lock(pilot_execution.resolve_experiment(source))
        expected = 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()
        nonce = 'a0000000000040008000000000000001'
        with patch.object(pilot_execution, 'prepare_invocation',
                          return_value=SimpleNamespace(evidence_root=self.evidence)) as admission, \
                patch.object(pilot_execution, '_run_fresh_phase_experiment',
                             return_value='bound') as dispatch:
            self.assertEqual(run_pilot(source,
                repo_root=Path(__file__).resolve().parents[2],
                attest_sshd=lambda **_kwargs: None, run_id=nonce,
                expected_lock_sha256=expected), 'bound')
            admission.assert_called_once()
            self.assertEqual(dispatch.call_args.kwargs['run_id'], UUID(hex=nonce))
            admission.reset_mock()
            dispatch.reset_mock()
            with self.assertRaisesRegex(ValueError, 'lock'):
                run_pilot(source, repo_root=Path(__file__).resolve().parents[2],
                    attest_sshd=lambda **_kwargs: None, run_id=nonce,
                    expected_lock_sha256='sha256:'+'f'*64)
            admission.assert_not_called()
            dispatch.assert_not_called()
            alias = 'b0000000000040008000000000000001'
            (self.evidence/nonce).mkdir()
            (self.evidence/alias).symlink_to(self.root/'does-not-exist')
            for used in (nonce, alias):
                with self.subTest(used=used), self.assertRaisesRegex(ValueError, 'already exists'):
                    run_pilot(source, repo_root=Path(__file__).resolve().parents[2],
                              attest_sshd=Mock(), run_id=used, expected_lock_sha256=expected)
                dispatch.assert_not_called()

    def test_runner_predecessor_mismatch_fails_inside_guard_before_resumed_effects(self):
        with patch.object(pilot_execution, '_admit_prior_software') as prior, \
                self.assertRaisesRegex(ValueError, 'predecessor state differs'):
            self.benchmark_continuation(expected_state_sha256='sha256:'+'f'*64)
        prior.assert_not_called()
        self.assertFalse((self.base / '.continuum/benchmark_attempt.json').exists())

    def test_shaped_benchmark_authenticates_seed_then_verifies_network_before_guest_effects(self):
        """Real coordination retains current and prior network proofs in the portable bundle."""
        path = self.benchmark_continuation(network=True)
        result = load_result_bundle(path.parent)
        self.assertTrue(result["acceptance"]["passed"])
        self.assertIn("retained.network_validation", result["artifacts"])
        events, root, _, _ = self.continuation
        self.assertLess(events.index("network"), events.index("query"))
        self.assertLess(events.index("network"), events.index("sshd"))
        self.assertTrue((root / "benchmark_attempt_completed.json").exists())

    def test_shaped_benchmark_rejects_unbound_seed_bytes_before_probes_or_phase_attempt(self):
        """A corrupt hash or workspace substitution cannot authorize any guest workload."""
        for failure in ("network hash", "network workspace"):
            fixture = pilot_case(self)
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                fixture.benchmark_continuation(network=True, fail=failure)
            events, root, original, _ = fixture.continuation
            self.assertNotIn("network", events)
            self.assertNotIn("sshd", events)
            self.assertNotIn("benchmark", events)
            self.assertNotIn("destroy", events)
            self.assertEqual((root / "state.json").read_bytes(), original)
            self.assertFalse((root / "benchmark_attempt.json").exists())

    def test_missing_retained_network_proof_cannot_complete_the_phase(self):
        """Successful workload counts cannot hide deletion of required current network evidence."""
        for failure, role in (("network result missing", "retained.network_validation"),
                              ("network predecessor missing",
                               "retained.retained.software_network_validation.json")):
            fixture = pilot_case(self)
            with self.subTest(failure=failure), self.assertRaises((ValueError, OSError, RuntimeError)):
                fixture.benchmark_continuation(network=True, fail=failure)
            events, root, original, _ = fixture.continuation
            self.assertIn("benchmark", events)
            self.assertEqual((root / "state.json").read_bytes(), original)
            self.assertFalse((root / "benchmark_attempt_completed.json").exists())
            result, = fixture.evidence.glob("*/result.json")
            document = load_result_bundle(result.parent)
            self.assertFalse(document["acceptance"]["passed"])
            self.assertIn("artifact:" + role, document["acceptance"]["missing_evidence"])

    def test_retained_benchmark_normal_entry_both_procedures_producers_and_delete(self):
        for ordinary in (False, True):
            for producer in ("fresh", "retained"):
                if ordinary and producer == "retained":
                    continue  # The historical software consumer supports only the stock tuple.
                for delete in (False, True):
                    with self.subTest(ordinary=ordinary, producer=producer, delete=delete):
                        case = pilot_case(self)
                        result = case.benchmark_continuation(ordinary=ordinary, producer=producer,
                                                             delete=delete)
                        receipt = load_result_bundle(result.parent)
                        self.assertTrue(receipt["acceptance"]["passed"])
                        self.assertEqual(receipt["deployment_teardown"]["requested"], delete)
                        events, root, _old, _dir = case.continuation
                        self.assertTrue((root / "benchmark_attempt_completed.json").exists())
                        self.assertEqual(events.count("destroy"), int(delete))
                        self.assertLess(events.index("close regctl"), events.index("identity", events.index("benchmark")))

    def test_retained_benchmark_consumes_actual_normal_producer_entries(self):
        for producer in ("fresh", "retained"):
            with self.subTest(producer=producer):
                case = pilot_case(self)
                self.assertEqual(case.benchmark_continuation(
                    producer=producer, produce_entries=True, cli=True,
                ), 0)
                phases = ["software", "benchmark"]
                if producer == "retained":
                    phases.insert(0, "infrastructure")
                self.assertEqual(list(case.cli_paths), phases)
                self.assertEqual(case.prepare_python.call_count, len(phases))
                receipt = load_result_bundle(case.cli_paths["benchmark"])
                self.assertTrue(receipt["acceptance"]["passed"])
                events, root, _, _ = case.continuation
                self.assertEqual(events.count("destroy"), 1)
                self.assertTrue((root / "benchmark_attempt_completed.json").is_file())

    def test_retained_cli_teardown_failure_persists_failed_result_without_completion(self):
        """Close the CLI with failure while preserving a failed benchmark attempt for inspection."""
        with self.assertLogs(level="ERROR") as messages:
            status = self.benchmark_continuation(
                producer="retained", produce_entries=True, cli=True, fail="teardown",
            )
        self.assertEqual(status, 1)
        self.assertIn("owned teardown", "\n".join(messages.output))
        self.assertEqual(list(self.cli_paths), ["infrastructure", "software"])
        events, root, _, _ = self.continuation
        self.assertEqual(events.count("destroy"), 1)
        self.assertTrue((root / "benchmark_attempt.json").is_file())
        self.assertFalse((root / "benchmark_attempt_completed.json").exists())
        result, = self.evidence.glob("*/result.json")
        receipt = load_result_bundle(result.parent)
        self.assertFalse(receipt["acceptance"]["passed"])
        teardown = receipt["deployment_teardown"]
        self.assertIs(teardown["requested"], True)
        self.assertEqual(teardown["status"], "failed")
        self.assertIn("owned teardown", teardown["detail"])
        transaction = json.loads((result.parent / "retained/transaction.json").read_bytes())
        self.assertEqual(transaction["cleanup_failures"],
                         [{"resource": "qemu", "failure_type": "RuntimeError"}])
        self.assertIsNone(transaction["primary_failure_type"])

    def test_retained_benchmark_preserves_provider_image_bindings_in_real_forwarding_contract(self):
        """A benchmark can consume authenticated provider images as it can in a fresh full run."""
        case = pilot_case(self)
        result = case.benchmark_continuation(producer="fresh", delete=True)
        self.assertTrue(result.is_file())
        events = case.continuation[0]
        plan = prepare_lock(case.experiment).plan
        sources = {image.source_ref for image in plan.image_declarations}
        self.assertEqual(events.count("origin"), len(sources))
        self.assertEqual(events.count("stage"), 1)
        self.assertEqual(events.count("nodes"), 1)

    def test_retained_benchmark_bundle_survives_predecessor_and_source_removal(self):
        case = pilot_case(self)
        try:
            result = case.benchmark_continuation(ordinary=True, delete=False)
            moved = self.root / "moved-retained-result"
            shutil.move(result.parent, moved)
        finally:
            case.doCleanups()
        receipt = load_result_bundle(moved)
        self.assertTrue(receipt["acceptance"]["passed"])
        role = "retained.retained.software_leg.json"
        predecessor = moved / receipt["artifacts"][role]["path"]
        predecessor.write_bytes(b"substituted predecessor")
        with self.assertRaises(ValueError):
            load_result_bundle(moved)

    def test_resume_rejects_replaced_lock_before_either_attempt(self):
        """Another valid lock can request teardown and retain the same resume fingerprint."""
        for target in ("software", "benchmark"):
            with self.subTest(target=target):
                self._replace_predecessor(target)

    def _replace_predecessor(self, target):
        begin = pilot_execution.begin_attempt
        fixture = pilot_case(self)
        root = fixture.base / ".continuum"
        attempts = []

        def substitute(experiment, prepared, state, directory, **kwargs):
            if experiment.run.targets == (target,):
                path = root / "experiment_lock.json"
                prior, _ = load_lock(path)
                provider = replace(prior.provider, config={
                    **prior.provider.config, "delete_on_exit": True,
                })
                changed = prepare_lock(replace(prior, provider=provider))
                self.assertEqual(prepared.resume_fingerprint, changed.resume_fingerprint)
                self.assertNotEqual(path.read_bytes(), changed.serialized)
                path.write_bytes(changed.serialized)
                attempts.append(directory)
            return begin(experiment, prepared, state, directory, **kwargs)

        expected = pilot_execution.PhaseLegFailure if target == "software" else ValueError
        with patch.object(pilot_execution, "begin_attempt", substitute):
            with self.assertRaisesRegex(expected, "predecessor lock changed"):
                fixture.benchmark_continuation(producer="retained", produce_entries=True)
        self.assertEqual(len(attempts), 1)
        self.assertFalse((attempts[0] / "predecessor_lock.json").exists())
        marker = "phase_attempt.json" if target == "software" else "benchmark_attempt.json"
        self.assertFalse((root / marker).exists())
        events = fixture.continuation[0]
        self.assertNotIn("sshd", events)
        self.assertNotIn("destroy", events)

    def test_retained_benchmark_pre_attempt_rejections_preserve_guests_and_state(self):
        for failure in ("missing evidence", "existing attempt", "software identity", "config", "image",
                        "lock drift", "version", "kubelet", "service",
                        "duplicate evidence"):
            with self.subTest(failure=failure):
                case = pilot_case(self)
                with self.assertRaises(ValueError):
                    case.benchmark_continuation(producer="retained", fail=failure)
                events, root, state, _directory = case.continuation
                self.assertEqual((root / "state.json").read_bytes(), state)
                self.assertNotIn("destroy", events)
                self.assertNotIn("sshd", events)
                self.assertNotIn("stage", events)
                if failure != "existing attempt":
                    self.assertFalse((root / "benchmark_attempt.json").exists())

    def test_retained_benchmark_failures_cleanup_once_and_never_complete(self):
        for delete in (False, True):
            for failure in ("benchmark", "missing data", "returned failure", "workload cleanup",
                            "wrong procedure", "registry cleanup", "regctl cleanup", "identity",
                            "teardown", "state sync"):
                if failure == "teardown" and not delete:
                    continue
                with self.subTest(delete=delete, failure=failure):
                    case = pilot_case(self)
                    with self.assertRaises(BaseException) as caught:
                        case.benchmark_continuation(ordinary=True, delete=delete, fail=failure)
                    if failure == "benchmark":
                        self.assertIs(caught.exception, case.expected_primary)
                    events, root, old, _directory = case.continuation
                    self.assertEqual(events.count("destroy"), int(delete))
                    self.assertFalse((root / "benchmark_attempt_completed.json").exists())
                    self.assertTrue((root / "benchmark_attempt.json").exists())
                    path, = case.evidence.glob("*/result.json")
                    receipt = load_result_bundle(path.parent)
                    self.assertFalse(receipt["acceptance"]["passed"])
                    self.assertEqual(receipt["deployment_teardown"]["requested"], delete)
                    if failure in ("returned failure", "workload cleanup", "wrong procedure"):
                        self.assertEqual((root / "state.json").read_bytes(), old)
                    if failure == "returned failure":
                        self.assertEqual(receipt["outcome"]["status"], "missing_required_data")
                    if failure == "workload cleanup":
                        self.assertEqual(receipt["workload_cleanup"]["status"], "failed")

    def test_retained_final_evidence_errors_preserve_primary_and_block_publication(self):
        for operation in ("mkdir", "inventory"):
            for failure in (None, "benchmark", "registry cleanup"):
                with self.subTest(operation=operation, failure=failure):
                    case = pilot_case(self)
                    evidence_error = OSError("retained final evidence failure")
                    original_mkdir = Path.mkdir

                    def mkdir(path, *args, **kwargs):
                        if path.name == "retained" and kwargs == {
                            "mode": 0o700, "exist_ok": True,
                        }:
                            raise evidence_error
                        return original_mkdir(path, *args, **kwargs)

                    with ExitStack() as patches:
                        if operation == "mkdir":
                            patches.enter_context(patch.object(Path, "mkdir", mkdir))
                        else:
                            patches.enter_context(patch.object(
                                pilot_execution, "_retained_artifacts", side_effect=evidence_error,
                            ))
                        with self.assertRaises(BaseException) as caught:
                            case.benchmark_continuation(ordinary=True, fail=failure)
                    if failure == "benchmark":
                        self.assertIs(caught.exception, case.expected_primary)
                    elif failure == "registry cleanup":
                        self.assertIsInstance(caught.exception, pilot_execution.PilotCleanupFailure)
                        resource, error = caught.exception.failures[0]
                        self.assertEqual(resource, "registry")
                        self.assertEqual(str(error), "registry cleanup")
                    else:
                        self.assertIs(caught.exception, evidence_error)
                    if failure is not None:
                        self.assertIs(caught.exception.__cause__, evidence_error)
                        self.assertTrue(any("evidence finalization" in note for note in
                                            caught.exception.__notes__))
                    self.assertEqual(list(case.evidence.glob("*/result.json")), [])
                    events, _root, _state, _directory = case.continuation
                    self.assertEqual(events.count("destroy"), 1)

    def test_generated_generic_cold_base_bootstraps_before_common_in_flat_inventory(self):
        self.fresh_case()
        self.assertEqual(self.launch.owner.base_names, ['base0_runner'])
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        self.assertEqual(recipe.playbooks, ('playbooks/infrastructure/common_base_install.yml',))
        events = []
        original = self.bootstrap_python.side_effect
        def bootstrap(*args, **kwargs):
            events.append('python')
            return original(*args, **kwargs)
        self.bootstrap_python.side_effect = bootstrap
        def common(playbook, inventory_path, aliases, _known_hosts, *, check, allow_rescued):
            events.append('common')
            self.assertEqual(playbook, 'playbooks/infrastructure/common_base_install.yml')
            inventory = json.loads(inventory_path.read_bytes())
            base = inventory['all']['children']['base']
            self.assertNotIn('children', base)
            host, = base['hosts'].values()
            self.assertEqual(aliases, ('vm_1',))
            self.assertNotEqual(host['ansible_python_interpreter'], '/usr/bin/python3')
            self.assertIn('/ansible-python', host['ansible_python_interpreter'])
            self.assertFalse(check)
            self.assertTrue(allow_rescued)
            return successful_play()
        with patch.object(pilot_execution, 'AnsibleRunner') as runner:
            runner.return_value.run_scoped_playbook.side_effect = common
            installer = _base_installer(self.launch, self.evidence, self.bundle,
                                        pilot_execution._Progress())
            config, owner = self.launch.config, self.launch.owner
            config['ssh_pinned_host_keys'] = True
            qemu = qemu_runtime.qemu
            binding = qemu.BoundDomain('local', 'held-base', name, ('/owned/root', '/owned/seed'))
            provisioning = Mock()
            normalized = qemu_runtime.orchestration_schema.normalized_base_name(name)
            with (
                patch.object(qemu, '_controller_timezone', return_value='Etc/UTC'),
                patch.object(qemu, '_select_base_image_rebuilds', return_value=(
                    [normalized], [(owner, name, normalized, 'missing')],
                )),
                patch.object(qemu, '_domain_uuids', return_value=[]),
                patch.object(qemu, '_owner_process', return_value=[(
                    [f'Domain {name} created from fixture'], [],
                )]),
                patch.object(qemu, 'bind_new_domains', return_value=((binding,), ())),
                patch.object(qemu, 'verify_pinned_guest'),
                patch.object(qemu, '_verify_base_bindings') as held,
                patch.object(owner, 'process', side_effect=RuntimeError('timezone boundary')),
            ):
                with self.assertRaisesRegex(RuntimeError, 'timezone boundary'):
                    qemu.base_image(config, (owner,), runner=provisioning,
                                    base_installer=installer)
            self.assertEqual(provisioning.run_playbook.call_count, 1)
            self.assertEqual(provisioning.run_playbook.call_args.args[0],
                             'playbooks/infrastructure/qemu_prepare_base.yml')
            self.assertGreaterEqual(held.call_count, 2)
        self.assertEqual(events, ['python', 'common'])

    def test_fresh_phase_completion_binds_original_lock_and_durable_state(self):
        source = self.fresh_case(software=True, delete=False)
        result = self.invoke(source=source)
        self.assertNotIn('benchmark', self.events)
        self.assertNotIn('finalize', self.events)
        self.assertEqual(result.phase_completed, 'software')
        self.assertEqual(result.guests, 'intentionally-retained')
        self.assertEqual(result.targets, ('infrastructure', 'software'))
        self.assertEqual((result.directory / 'experiment_lock.json').read_bytes(),
                         self.selected_prepared.serialized)
        self.assertEqual((result.directory / 'deployment_state.json').read_bytes(),
                         (self.base / '.continuum/state.json').read_bytes())
        self.runtime_load.assert_not_called()
        self.effects['prepare_lock'].assert_called_once_with(self.selected_prepared.experiment)

    def test_fresh_software_access_hints_follow_retention_and_receipt_publication(self):
        source = self.fresh_case(software=True, delete=False)
        observed = []

        def hints(experiment, plan, deployment):
            receipt, = self.evidence.glob('*/phase_leg.json')
            self.assertEqual(json.loads(receipt.read_bytes())['phase_completed'], 'software')
            self.assertIn('teardown', self.events)
            self.assertIs(experiment, self.selected_prepared.experiment)
            self.assertIs(plan, self.selected_prepared.plan)
            self.assertIs(deployment, self.deployment)
            observed.append(True)

        with patch.object(pilot_execution, '_observability_access_hints', side_effect=hints):
            self.invoke(source=source)
        self.assertEqual(observed, [True])

    def test_fresh_access_hints_require_successful_retained_software(self):
        for software, delete, failure in (
            (False, False, None), (True, True, None), (True, False, 'software'),
            (True, False, 'state sync'), (True, False, 'teardown'),
        ):
            with self.subTest(software=software, delete=delete, failure=failure):
                case = pilot_case(self)
                source = case.fresh_case(software=software, delete=delete)
                with patch.object(pilot_execution, '_observability_access_hints') as hints:
                    if failure:
                        with self.assertRaises(pilot_execution.PhaseLegFailure):
                            case.invoke(source=source, fail=failure)
                    else:
                        case.invoke(source=source)
                hints.assert_not_called()

    def test_fresh_access_hints_require_published_receipt(self):
        source = self.fresh_case(software=True, delete=False)
        publish = pilot_execution.write_private_receipt

        def write(path, *args, **kwargs):
            if path.name == 'phase_leg.json':
                raise OSError('receipt publication failed')
            return publish(path, *args, **kwargs)

        with (patch.object(pilot_execution, 'write_private_receipt', side_effect=write),
              patch.object(pilot_execution, '_observability_access_hints') as hints):
            with self.assertRaises(pilot_execution.PhaseLegFailure):
                self.invoke(source=source)
        hints.assert_not_called()

    def test_observability_access_hints_use_exact_action_controller_and_scoped_ssh(self):
        from resource_manager.owned_plan import build_plan
        from infrastructure.ansible import scoped_ssh_options
        from infrastructure.orchestration_schema import guest_login_name

        repo = Path(__file__).resolve().parents[2]
        experiment = pilot_execution.resolve_experiment(
            repo / 'configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml')
        controller = replace(self.deployment.bindings[0], vm_id=1,
            name='cloud_controller_' + 'long_owner_name_' * 3, ip='192.0.2.23')
        worker = replace(controller, vm_id=2, name='worker', ip='192.0.2.24')
        deployment = replace(self.deployment, bindings=(worker, controller),
            ssh_key=self.base / "run's key", known_hosts=self.base / 'run trust')
        with self.assertLogs(level='INFO') as logs:
            pilot_execution._observability_access_hints(experiment, build_plan(experiment),
                                                       deployment)
        self.assertEqual(len(logs.records), 2)
        for record, service, port in zip(logs.records, ('Grafana', 'Prometheus'), (3000, 9090)):
            message, command = record.getMessage().split('\n')
            self.assertIn(service, message)
            self.assertIn(f'http://127.0.0.1:{port}', message)
            self.assertEqual(shlex.split(command), [
                'ssh', *scoped_ssh_options(deployment.known_hosts),
                '-i', str(deployment.ssh_key), '-N', '-o', 'ExitOnForwardFailure=yes',
                '-L', f'127.0.0.1:{port}:127.0.0.1:{port}',
                f'{guest_login_name(controller.name)}@{controller.ip}',
            ])

    def test_software_without_observability_has_no_access_hints(self):
        from resource_manager.owned_plan import build_plan

        self.fresh_case(software=True, delete=False)
        with patch.object(pilot_execution.logging, 'info') as info:
            pilot_execution._observability_access_hints(
                self.experiment, build_plan(self.experiment), self.deployment)
        info.assert_not_called()

    def test_fresh_network_evidence_survives_runtime_removal_and_result_move(self):
        source = self.fresh_case(network=True)
        self.network_capture_data = b'{"schema_version":1,"status":"complete","probes":[]}\n'
        result = self.invoke(source=source)
        receipt = json.loads((result.directory / 'phase_leg.json').read_bytes())
        artifact = receipt['network_validation']
        self.assertEqual(artifact['sha256'],
                         'sha256:' + hashlib.sha256(self.network_capture_data).hexdigest())
        self.assertEqual(artifact['size'], len(self.network_capture_data))
        self.deployment.network_validation_path.unlink()
        moved = self.root / 'moved-network-result'
        shutil.copytree(result.directory, moved)
        self.assertEqual((moved / artifact['path']).read_bytes(), self.network_capture_data)
        self.assertEqual(pilot_execution.read_fresh_phase_result(
            moved, self.selected_prepared, run_id=result.run_id), receipt)

    def test_fresh_phase_binds_final_replay_and_rejects_missing_corrupt_or_failed_bytes(self):
        """Only the finalized complete replay report with verified cleanup can pass readback."""
        source = self.fresh_case(replay=True)
        self.network_capture_data = canonical_json({'schema_version': 1, 'status': 'complete'})+b'\n'
        self.replay_capture_data = canonical_json({
            'schema_version': 1, 'status': 'complete', 'cleanup': 'verified', 'probes': []})+b'\n'
        result = self.invoke(source=source)
        receipt_path = result.directory/'phase_leg.json'
        receipt = json.loads(receipt_path.read_bytes())
        replay = result.directory/'replay_validation.json'
        expected = {'path': replay.name, 'size': len(self.replay_capture_data),
                    'sha256': 'sha256:'+hashlib.sha256(self.replay_capture_data).hexdigest()}
        self.assertEqual(receipt['replay_validation'], expected)
        self.assertEqual(replay.read_bytes(), self.replay_capture_data)
        prepared = self.selected_prepared
        read = lambda: pilot_execution.read_fresh_phase_result(
            result.directory, prepared, run_id=result.run_id)
        self.assertEqual(read()['replay_validation'], expected)
        wrong_size = {**expected, 'size': float(expected['size'])}
        receipt_path.write_bytes(canonical_json({**receipt, 'replay_validation': wrong_size})+b'\n')
        with self.assertRaisesRegex(ValueError, 'replay_validation'):
            read()
        receipt_path.write_bytes(canonical_json(receipt)+b'\n')
        replay.unlink()
        with self.assertRaises(FileNotFoundError):
            read()
        write_private_receipt(replay, b'corrupt\n', 'synthetic corruption')
        with self.assertRaises(ValueError):
            read()
        write_private_receipt(replay, json.dumps(json.loads(self.replay_capture_data), indent=2)
                              .encode()+b'\n', 'synthetic unbound bytes')
        with self.assertRaisesRegex(ValueError, 'replay_validation'):
            read()
        for changes in ({'cleanup': 'failed'}, {'status': 'failed'}, {'schema_version': True}):
            with self.subTest(changes=changes):
                raw = canonical_json({**json.loads(self.replay_capture_data), **changes})+b'\n'
                write_private_receipt(replay, raw, 'synthetic invalid replay')
                receipt['replay_validation'] = {
                    'path': replay.name, 'size': len(raw),
                    'sha256': 'sha256:'+hashlib.sha256(raw).hexdigest()}
                write_private_receipt(receipt_path, canonical_json(receipt)+b'\n',
                                      'synthetic rebound receipt')
                with self.assertRaisesRegex(ValueError, 'replay_validation'):
                    read()

    def test_missing_replay_on_primary_failure_keeps_original_failure_and_diagnostic(self):
        """A failed launch can retain explicit missing replay evidence without replacing it."""
        source = self.fresh_case(replay=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as raised:
            self.invoke(source=source, fail='launch')
        result = raised.exception.completion
        self.assertEqual(str(result.primary_failure), 'launch')
        receipt = json.loads((result.directory/'phase_leg.json').read_bytes())
        self.assertIsNone(receipt['replay_validation'])
        self.assertTrue(receipt['replay_validation_missing'])

    def test_fresh_missing_network_capture_reaches_owned_rollback(self):
        """Refuse absent and malformed provider results before committing a deployment."""
        for raw in (None, b'{"schema_version":true,"status":"complete"}',
                    b'{"schema_version":1,"status":"failed","status":"complete"}'):
            with self.subTest(raw=raw):
                case = pilot_case(self)
                source = case.fresh_case(network=True)
                if raw is not None:
                    case.network_capture_data = raw
                with self.assertRaises(pilot_execution.PhaseLegFailure) as raised:
                    case.invoke(source=source)
                self.assertIn('network', str(raised.exception.completion.primary_failure))
                self.assertIn('rollback', case.events)
                self.assertNotIn('software', case.events)

    def test_failed_network_capture_keeps_failure_receipt_when_snapshot_is_absent(self):
        source = self.fresh_case(network=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as raised:
            self.invoke(source=source)
        result = raised.exception.completion
        receipt = json.loads((result.directory / 'phase_leg.json').read_bytes())
        self.assertIsNotNone(result.primary_failure)
        self.assertIsNone(receipt['network_validation'])
        self.assertTrue(receipt['network_validation_missing'])

    def test_benchmark_completion_requires_copied_network_artifact(self):
        self.experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config, 'netperf': True},
        ))
        self.network_capture_data = b'{"schema_version":1,"status":"complete","probes":[]}\n'
        self.invoke()
        self.assertEqual(self.record.retained_artifacts,
                         (('infrastructure.network_validation', 'network_validation.json'),
                          ('infrastructure.guest_known_hosts', 'guest_known_hosts'),
                          ('infrastructure.invocation', 'invocation.json')))
        self.assertEqual((self.record.directory / 'network_validation.json').read_bytes(),
                         self.network_capture_data)
        self.assertEqual((self.record.directory / 'guest_known_hosts').read_bytes(),
                         b'public fixture pins\n')
        self.assertFalse(self.deployment.known_hosts.exists())

    def test_required_public_trust_role_survives_a_missing_snapshot(self):
        absent = self.evidence / 'absent'
        self.assertEqual(pilot_execution._trust_artifacts(absent), ())
        self.assertEqual(pilot_execution._trust_artifacts(absent, required=True),
                         (('infrastructure.guest_known_hosts', 'guest_known_hosts'),))

    def test_required_network_copy_cannot_disappear_after_successful_capture(self):
        source = self.fresh_case(network=True)
        self.network_capture_data = b'{"schema_version":1,"status":"complete"}\n'
        self.remove_network_snapshot = True
        with self.assertRaises(pilot_execution.PhaseLegFailure):
            self.invoke(source=source)

    def test_benchmark_keeps_required_role_when_copied_network_file_disappears(self):
        self.experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config, 'netperf': True},
        ))
        self.network_capture_data = b'{"schema_version":1,"status":"complete"}\n'
        self.remove_network_snapshot = True
        self.invoke()
        self.assertEqual(self.record.retained_artifacts,
                         (('infrastructure.network_validation', 'network_validation.json'),
                          ('infrastructure.guest_known_hosts', 'guest_known_hosts'),
                          ('infrastructure.invocation', 'invocation.json')))
        self.assertFalse((self.record.directory / 'network_validation.json').exists())

    def test_fresh_network_capture_rejects_other_paths_and_failed_reports(self):
        admission = self.admission
        self.experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config, 'netperf': True},
        ))
        other = self.root / 'foreign-network.json'
        other.write_bytes(b'{"schema_version":1,"status":"complete"}')
        other.chmod(0o600)
        deployment = replace(self.deployment, network_validation_path=other)
        with self.assertRaisesRegex(ValueError, 'network'):
            pilot_execution._snapshot_fresh_network(
                self.experiment, admission, deployment, self.evidence,
            )
        expected = self.base / '.continuum/network_validation.json'
        expected.parent.mkdir(mode=0o700)
        expected.write_bytes(b'{"schema_version":1,"status":"failed"}')
        expected.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'network'):
            pilot_execution._snapshot_fresh_network(
                self.experiment, admission,
                replace(deployment, network_validation_path=expected), self.evidence,
            )

    def test_fresh_phase_error_reaches_rollback_and_preserves_exact_primary(self):
        source = self.fresh_case(software=True, delete=False)
        self.phase_failure = RuntimeError('actual software failure')
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(source=source, fail='software')
        result = failure.exception.completion
        self.assertIs(result.primary_failure, self.phase_failure)
        self.assertIs(self.rollback_primary, self.phase_failure)
        self.assertEqual(result.phase_completed, 'infrastructure')
        self.assertEqual(result.guests, 'unverified')
        self.assertIn('qemu-rollback', result.uncertain_resources)
        self.assertTrue((result.directory / 'phase_leg.json').is_file())

    def test_fresh_state_durability_failure_keeps_last_confirmed_phase(self):
        source = self.fresh_case(software=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(source=source, fail='state sync')
        result = failure.exception.completion
        self.assertIsInstance(result.primary_failure, ReceiptDurabilityError)
        self.assertEqual(result.phase_completed, 'infrastructure')
        self.assertEqual(json.loads((result.directory / 'deployment_state.json').read_bytes())[
            'phase_completed'], 'infrastructure')

    def test_generic_base_exception_rejects_wrong_scope_recipe_pins_and_identity(self):
        self.fresh_case()
        launch = self.launch
        name = launch.owner.base_names[0]
        recipe = launch.config['qemu_base_recipes'][name]
        install = _base_installer(launch, self.evidence, self.bundle, pilot_execution._Progress())
        variants = [BaseRecipe(recipe.playbooks, {**recipe.variables, key: 'wrong'})
                    for key in python_bootstrap.cache_identity()]
        variants.append(BaseRecipe(('playbooks/resource_manager/endpoint_base_install.yml',
                                    *recipe.playbooks), recipe.variables))
        with patch.object(pilot_execution, 'AnsibleRunner') as runner:
            for bad in variants:
                with self.subTest(recipe=bad):
                    launch.config['qemu_base_recipes'] = {name: bad}
                    with self.assertRaisesRegex(ValueError, 'admitted tier'):
                        install(launch.owner, name, launch.owner.base_ips[0], bad)
            launch.config['qemu_base_recipes'] = {name: recipe}
            for targets in (['infrastructure', 'software'], ['software']):
                launch.config['domains']['run']['targets'] = targets
                with self.assertRaisesRegex(ValueError, 'admitted tier'):
                    install(launch.owner, name, launch.owner.base_ips[0], recipe)
            launch.config['domains']['run']['targets'] = ['infrastructure']
            launch.config['canonical_orchestrator'] = object()
            with self.assertRaisesRegex(ValueError, 'admitted tier'):
                install(launch.owner, name, launch.owner.base_ips[0], recipe)
            launch.config['canonical_orchestrator'] = None
            with self.assertRaisesRegex(ValueError, 'unadmitted'):
                install(launch.owner, name, '192.168.90.99', recipe)
            with self.assertRaisesRegex(ValueError, 'unadmitted'):
                install(Mock(), name, launch.owner.base_ips[0], recipe)
            runner.assert_not_called()
            self.bootstrap_python.assert_not_called()

    def test_fresh_phase_images_and_inner_cleanup_fail_before_retention(self):
        self.experiment = replace(self.experiment, benchmark=None,
            run=replace(self.experiment.run, targets=('infrastructure', 'software')),
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, 'delete_on_exit': False,
            }))
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(fail='cleanup')
        result = failure.exception.completion
        self.assertEqual({name for name, _ in result.cleanup_failures}, {'forwards', 'registry'})
        self.assertEqual(self.events[-3:], ['close forwards', 'close registry', 'rollback'])
        self.assertEqual(result.guests, 'unverified')
        self.assertEqual(result.cleanup, 'failed')
        self.assertIs(self.rollback_primary, result.primary_failure)
        self.assertTrue(all(image.owner.startswith('software.module:')
                            for image in self.selected_prepared.plan.image_declarations))
        self.runtime_load.assert_not_called()

    def test_successful_phase_requires_the_saved_state(self):
        """A missing snapshot after guest handling cannot produce a success receipt."""
        write = pilot_execution.write_private_receipt

        def lose_snapshot(path, raw, label):
            write(path, raw, label)
            if path.name == "deployment_state.json":
                path.unlink()

        for producer in ("fresh", "retained"):
            with self.subTest(producer=producer):
                case = pilot_case(self)
                with (patch.object(pilot_execution, "write_private_receipt", lose_snapshot),
                      self.assertRaises(pilot_execution.PhaseLegFailure) as failure):
                    case.benchmark_continuation(producer=producer, produce_entries=True)
                result = failure.exception.completion
                self.assertIsInstance(result.primary_failure, FileNotFoundError)
                self.assertEqual(result.phase_completed,
                                 "software" if producer == "fresh" else "infrastructure")
                self.assertFalse(list(result.directory.glob("*_leg.json")))

    def test_fresh_snapshot_failure_keeps_confirmed_phase_and_original_error(self):
        source = self.fresh_case(software=True, delete=False)
        write = pilot_execution.write_private_receipt
        error = OSError('software snapshot')
        def save(path, raw, label):
            if label == 'state snapshot' and json.loads(raw)['phase_completed'] == 'software':
                raise error
            return write(path, raw, label)
        with patch.object(pilot_execution, 'write_private_receipt', side_effect=save):
            with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
                self.invoke(source=source)
        result = failure.exception.completion
        self.assertIs(result.primary_failure, error)
        self.assertEqual(result.phase_completed, 'software')
        self.assertEqual(result.guests, 'unverified')
        self.assertEqual(json.loads((result.directory / 'deployment_state.json').read_bytes())[
            'phase_completed'], 'infrastructure')

    def test_fresh_receipt_failure_preserves_primary_and_truthful_retained_outcome(self):
        for failed_software in (False, True):
            with self.subTest(failed_software=failed_software):
                source = self.fresh_case(software=True, delete=False)
                write = pilot_execution.write_private_receipt
                publication = OSError('phase receipt')
                primary = RuntimeError('software failure')
                self.phase_failure = primary
                def save(path, raw, label):
                    if label == 'phase leg':
                        raise publication
                    return write(path, raw, label)
                with patch.object(pilot_execution, 'write_private_receipt', side_effect=save):
                    with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
                        self.invoke(source=source,
                                    fail='software' if failed_software else None)
                result = failure.exception.completion
                self.assertIs(result.primary_failure, primary if failed_software else publication)
                self.assertEqual(result.guests, 'unverified' if failed_software
                                 else 'intentionally-retained')
                self.assertFalse((result.directory / 'phase_leg.json').exists())
                # A second fresh invocation requires its own empty admitted base root.
                shutil.rmtree(self.base / '.continuum')

    def test_fresh_existing_invocation_is_rejected_without_publication_or_deployment(self):
        source = self.fresh_case()
        identity = UUID(int=101)
        existing = self.evidence / identity.hex
        existing.mkdir(mode=0o700)
        (existing / 'unrelated').write_bytes(b'preserve')
        with patch.object(pilot_execution, 'uuid4', return_value=identity):
            with self.assertRaises(FileExistsError):
                self.invoke(source=source)
        self.assertEqual(list(existing.iterdir()), [existing / 'unrelated'])
        self.assertEqual(self.events, [])

    def test_fresh_primary_and_every_cleanup_error_remain_independent(self):
        self.experiment = replace(self.experiment, benchmark=None,
            run=replace(self.experiment.run, targets=('infrastructure', 'software')),
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, 'delete_on_exit': False,
            }))
        self.phase_failure = RuntimeError('primary software failure')
        self.fail_inner_cleanup = self.fail_rollback = True
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(fail='software')
        result = failure.exception.completion
        self.assertIs(result.primary_failure, self.phase_failure)
        self.assertEqual({name for name, _ in result.cleanup_failures},
                         {'forwards', 'registry', 'qemu-rollback'})
        self.assertEqual(result.phase_completed, 'infrastructure')
        self.assertEqual(result.guests, 'unverified')

    def test_fresh_transport_cleanup_failure_precedes_retained_identity(self):
        self.experiment = replace(self.experiment, benchmark=None,
            run=replace(self.experiment.run, targets=('infrastructure', 'software')),
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, 'delete_on_exit': False,
            }))
        self.fail_transport_cleanup = True
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke()
        result = failure.exception.completion
        self.assertEqual(self.events[-2:], ['close regctl', 'rollback'])
        self.assertEqual([name for name, _ in result.cleanup_failures], ['regctl'])
        self.assertEqual(result.cleanup, 'failed')
        self.assertEqual(result.guests, 'unverified')

    def test_fresh_guest_uncertainty_does_not_invent_temporary_resources(self):
        source = self.fresh_case()
        primary = RuntimeError('guest interpreter bootstrap')
        self.bootstrap_python.side_effect = primary
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(source=source)
        result = failure.exception.completion
        self.assertIs(result.primary_failure, primary)
        self.assertEqual(result.cleanup, 'verified')
        self.assertEqual(result.guests, 'unverified')
        self.assertTrue(any(name.startswith('guest-python:') for name in result.uncertain_resources))

    def test_fresh_software_final_identity_failure_cannot_claim_retention(self):
        source = self.fresh_case(software=True, delete=False)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(source=source, fail='teardown')
        result = failure.exception.completion
        self.assertEqual(result.phase_completed, 'software')
        self.assertEqual(result.deployment_teardown, 'unverified')
        self.assertEqual(result.guests, 'unverified')

    def test_named_unsupported_phase_routes_reject_before_runtime_or_effects(self):
        experiments = (
            replace(self.experiment, benchmark=None,
                    run=replace(self.experiment.run, targets=('infrastructure',))),
            replace(self.experiment, run=replace(self.experiment.run,
                targets=('software', 'benchmark'), required_prior_phase='infrastructure')),
        )
        for experiment in experiments:
            with (
                self.subTest(targets=experiment.run.targets),
                patch.object(pilot_execution, 'resolve_experiment', return_value=experiment),
                patch('modules.runtime_dispatch.load_benchmark_runtime') as benchmark,
                patch.object(pilot_execution, 'RegctlTransport') as transport,
                patch.object(pilot_execution, 'prepare_invocation', return_value=self.admission),
                patch.object(qemu_runtime, 'prepare') as prepare,
            ):
                with self.assertRaisesRegex(ValueError, 'requires retained preparation|retained benchmark'):
                    run_pilot('case.yaml', repo_root=Path(__file__).resolve().parents[2],
                              attest_sshd=Mock())
                benchmark.assert_not_called()
                transport.assert_not_called()
                prepare.assert_not_called()
        self.assertEqual(list(self.evidence.iterdir()), [])

    def retained_experiment(self, software=False):
        return replace(
            self.experiment, benchmark=None,
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, "delete_on_exit": False,
            }),
            run=replace(self.experiment.run, targets=("software",) if software else (
                "infrastructure",
            ), prepare_for_resume=not software,
                        required_prior_phase="infrastructure" if software else None),
        )

    def invoke_retained(self, *, software=False, fail=None, real_flannel=False):
        experiment = self.retained_experiment(software)
        if software:
            prior = self.retained_experiment()
            prepared = prepare_lock(prior)
            directory = self.base / ".continuum"
            directory.mkdir(mode=0o700)
            (directory / "experiment_lock.json").write_bytes(prepared.serialized)
            (directory / "experiment_lock.json").chmod(0o600)
            self.prior_state = pilot_execution.record_infrastructure(
                prior, prepared, self.owners, self.deployment.allocations,
                str(UUID(int=100)), self.deployment.bindings,
                pilot_execution.datetime.now(pilot_execution.timezone.utc),
            )
            write_state(prior, prepared, self.owners, self.deployment.allocations, self.prior_state)
            self.admission = replace(
                self.admission, reserved_ips=tuple(sorted(g.ip for g in self.deployment.bindings)),
            )

        @contextmanager
        def deploy(*_args, **_kwargs):
            self.events.append("deploy")
            if not self.deployment.known_hosts.exists():
                write_private_receipt(self.deployment.known_hosts, b'public fixture pins\n', 'pins')
            try:
                yield self.deployment
            except BaseException:
                self.events.append("rollback")
                if fail == "publication and rollback":
                    raise RuntimeError("rollback failed")
                raise
            self.events.append("retain")

        @contextmanager
        def retained(*_args, on_verified_exit, **_kwargs):
            self.events.append("admit")
            if not self.deployment.known_hosts.exists():
                write_private_receipt(self.deployment.known_hosts, b'public fixture pins\n', 'pins')
            yield self.prior_state, self.deployment, prepared
            self.events.append("final identity")
            if fail == "identity":
                raise RuntimeError("final identity")
            on_verified_exit()
            self.events.append("retained exit")

        @contextmanager
        def resource(name):
            self.events.append(name)
            if fail == name + " enter":
                raise RuntimeError(name + " enter")
            yield self.registry if name == "registry" else Mock(spec=["assert_live"])
            self.events.append("close " + name)
            if fail in {name + " cleanup", "both"}:
                raise RuntimeError(name + " cleanup")

        def attest(*_args):
            self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())
            self.events.append("sshd")
            return {}

        def execute(*_args, **_kwargs):
            self.events.append("software")
            if fail in {"software", "both"}:
                raise RuntimeError("software")

        def save(*args):
            if fail in {"publication", "publication and rollback"}:
                raise RuntimeError("publication failed")
            result = write_state(*args)
            if fail == "state sync" and args[-1].phase_completed == "software":
                raise ReceiptDurabilityError("state replaced but directory sync failed")
            return result

        with ExitStack() as stack:
            prefix = "modules.pilot_execution."
            for name, effect in {
                "resolve_experiment": Mock(return_value=experiment),
                "prepare_invocation": self.admitted,
                "qemu_runtime.prepare": Mock(return_value=self.launch),
                "qemu_runtime.deploy": deploy,
                "qemu_runtime.admit_retained": retained,
                "qemu_runtime.admit_hosts": Mock(return_value=()),
                "RegctlTransport": Mock(return_value=ExitStack()),
                "preflight_pinned_images": Mock(return_value=object()),
                "require_cold_blob_budget": Mock(), "preflight_owned_registry": Mock(),
                "owned_registry": lambda *_args: resource("registry"),
                "registry_forwards": lambda *_args, **_kwargs: resource("forwards"),
                "stage_pinned_images": Mock(return_value=()),
                "execute_software": execute,
                "_read_flannel": Mock(return_value=b"fixture"),
                "AnsibleRunner": Mock(), "_base_installer": Mock(),
                "_base_recipes": Mock(side_effect=ValueError("base preflight"))
                if fail == "base preflight" else Mock(return_value=self.recipes()),
                "write_state": save,
            }.items():
                if name == "_read_flannel" and real_flannel:
                    continue
                stack.enter_context(patch(prefix + name, effect))
            return run_pilot(
                "fixture.yaml", repo_root=Path(__file__).resolve().parents[2], attest_sshd=attest,
            )

    def test_retained_producer_has_only_infrastructure_and_no_synthetic_benchmark(self):
        result = self.invoke_retained()
        self.assertEqual(result.phase_completed, "infrastructure")
        self.assertEqual(result.guests, "intentionally-retained")
        self.assertEqual(self.events, ["deploy", "retain"])
        self.assertFalse(hasattr(result, "benchmark"))
        receipt = json.loads((result.directory / "retained_leg.json").read_bytes())
        self.assertEqual(receipt["same_source_revision"], "operator-precondition")
        self.assertNotIn("benchmark", receipt)
        self.assertCountEqual(self.python_events, [g.name for g in self.deployment.bindings])
        self.verify_python.assert_not_called()
        self.assertEqual(len(list(result.directory.glob("python-vm-*.json"))),
                         len(self.deployment.bindings))

    def test_python_bundle_rejection_precedes_transport_and_evidence(self):
        source = self.fresh_case()
        self.prepare_python.side_effect = ValueError("unadmitted Python bundle")
        with (
            patch.object(qemu_runtime, "observe_owners") as observe,
            self.assertRaisesRegex(ValueError, "unadmitted Python bundle"),
        ):
            run_pilot(source, repo_root=Path(__file__).resolve().parents[2], attest_sshd=Mock())
        observe.assert_not_called()
        self.assertEqual(list(self.base.iterdir()), [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_retained_python_verification_failure_creates_no_attempt_or_state_change(self):
        self.verify_python.side_effect = ValueError("Python identity changed")
        with self.assertRaisesRegex(RuntimeError, "Python identity changed") as failure:
            self.invoke_retained(software=True)
        self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())
        self.assertEqual(self.events, ["admit"])
        completion = failure.exception.completion
        self.assertEqual(completion.phase_completed, "infrastructure")
        self.assertEqual(completion.uncertain_resources, tuple(
            f"guest-python:{guest.name}@{guest.ip}" for guest in self.deployment.bindings))
        saved = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(saved["phase_completed"], "infrastructure")
        self.assertEqual(saved["deployment_id"], self.prior_state.deployment_id)

    def test_partial_workload_bootstrap_preserves_primary_uncertainty_and_evidence(self):
        primary = KeyboardInterrupt("cancelled bootstrap")
        primary.add_note("original remote uncertainty")
        installed = self.bootstrap_python.side_effect
        failing = self.deployment.bindings[1]

        def cancel(bundle, target, **kwargs):
            if target.name == failing.name:
                raise primary
            return installed(bundle, target, **kwargs)

        self.bootstrap_python.side_effect = cancel
        with self.assertRaises(KeyboardInterrupt) as raised:
            self.invoke()
        self.assertIs(raised.exception, primary)
        self.assertEqual(getattr(primary, '__notes__'), ["original remote uncertainty"])
        self.assertIs(self.record.primary_failure, primary)
        self.assertEqual(self.record.uncertain_resources, (
            f"guest-python:{failing.name}@{failing.ip}",
        ))
        self.assertIsNone(self.record.phase_completed)
        self.assertNotIn("registry", self.events)
        self.assertIn("teardown", self.events)
        receipts = list(self.record.directory.glob("python-vm-*.json"))
        rows = [json.loads(path.read_bytes()) for path in receipts]
        self.assertEqual({row['guest_binding']['uuid'] for row in rows},
                         {guest.uuid for guest in self.deployment.bindings if guest != failing})
        self.assertTrue(all(row['installation']['mapped_files'] == [] for row in rows))
        self.assertFalse((self.base / ".continuum/state.json").exists())
        self.assertFalse((self.base / ".continuum/experiment_lock.json").exists())

    def test_module_recipe_cannot_supply_core_python_identity(self):
        prepared = prepare_lock(self.experiment)
        selection = self.experiment.software[0]
        owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
        for key, value in python_bootstrap.cache_identity().items():
            module = Mock()
            module.base_recipe.return_value = BaseRecipe((), {key: value})
            with (
                self.subTest(key=key),
                patch.object(pilot_execution, "load_software_runtimes",
                             return_value={owner: module}),
                self.assertRaisesRegex(ValueError, "reserved guest Python"),
            ):
                _base_recipes(self.experiment, prepared, repo_root=self.root)

    def test_retained_partial_verification_retains_success_without_starting_attempt(self):
        verify = self.verify_python.side_effect
        failing = self.deployment.bindings[1]

        def changed(bundle, target, **kwargs):
            if target.name == failing.name:
                raise ValueError("changed installation")
            return verify(bundle, target, **kwargs)

        self.verify_python.side_effect = changed
        with self.assertRaisesRegex(RuntimeError, "changed installation") as raised:
            self.invoke_retained(software=True)
        completion = raised.exception.completion
        rows = [json.loads(path.read_bytes())
                for path in completion.directory.glob('python-vm-*.json')]
        self.assertEqual({row['guest_binding']['uuid'] for row in rows},
                         {guest.uuid for guest in self.deployment.bindings if guest != failing})
        self.assertEqual(self.events, ["admit"])
        self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())
        self.bootstrap_python.assert_not_called()

    def test_retained_images_use_the_original_prepared_intent_without_repreparing(self):
        experiment = self.retained_experiment()
        prepared = prepare_lock(experiment)
        software, = (phase for phase in prepared.plan.phases if phase.phase == "software")
        with patch.object(pilot_execution, "prepare_lock") as prepare:
            producer, images = pilot_execution._retained_plan(
                experiment, prepared, self.admission,
            )
        self.assertTrue(producer)
        self.assertIs(images, software.images)
        prepare.assert_not_called()

    def test_retained_base_preflight_rejection_precedes_effects_and_attempts(self):
        for software in (False, True):
            with self.subTest(software=software):
                with self.assertRaisesRegex(ValueError, "base preflight"):
                    self.invoke_retained(software=software, fail="base preflight")
                self.assertEqual(self.events, [])
                self.assertEqual(list(self.evidence.iterdir()), [])
                self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())

    def test_producer_publication_failure_reaches_rollback_and_preserves_primary(self):
        with self.assertRaisesRegex(RuntimeError, "publication failed") as failure:
            self.invoke_retained(fail="publication and rollback")
        self.assertEqual(self.events, ["deploy", "rollback"])
        completion = failure.exception.completion
        self.assertEqual(str(completion.primary_failure), "publication failed")
        self.assertEqual(str(completion.cleanup_failures[0][1]), "rollback failed")
        self.assertEqual(completion.uncertain_resources, ("qemu-rollback",))
        self.assertEqual(completion.guests, "unverified")
        self.assertIsNone(completion.phase_completed)

    def test_retained_software_attempt_completes_after_inner_cleanup_and_final_identity(self):
        result = self.invoke_retained(software=True)
        self.assertEqual(result.phase_completed, "software")
        self.assertEqual(self.events, ["admit", "sshd", "registry", "forwards", "software",
                                       "close forwards", "close registry", "final identity",
                                       "retained exit"])
        self.assertTrue((self.base / ".continuum/phase_attempt_completed.json").exists())
        self.assertTrue((result.directory / "predecessor_lock.json").is_file())

    def test_retained_software_failure_and_cleanup_cannot_publish_completion(self):
        with self.assertRaisesRegex(RuntimeError, "software") as failure:
            self.invoke_retained(software=True, fail="both")
        self.assertEqual(len(failure.exception.completion.cleanup_failures), 2)
        self.assertFalse((self.base / ".continuum/phase_attempt_completed.json").exists())
        self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())
        self.assertNotIn("final identity", self.events)

    def test_retained_post_body_identity_failure_leaves_started_attempt(self):
        with self.assertRaisesRegex(RuntimeError, "final identity"):
            self.invoke_retained(software=True, fail="identity")
        self.assertFalse((self.base / ".continuum/phase_attempt_completed.json").exists())
        self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())

    def test_retained_state_sync_uncertainty_keeps_last_confirmed_phase(self):
        with self.assertRaisesRegex(RuntimeError, "directory sync") as failure:
            self.invoke_retained(software=True, fail="state sync")
        self.assertEqual(failure.exception.completion.phase_completed, "infrastructure")
        self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())
        self.assertFalse((self.base / ".continuum/phase_attempt_completed.json").exists())

    def test_uncertain_registry_entry_does_not_complete_or_claim_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "registry enter") as failure:
            self.invoke_retained(software=True, fail="registry enter")
        self.assertEqual(failure.exception.completion.cleanup, "unverified")
        self.assertEqual(failure.exception.completion.uncertain_resources, ("registry",))
        self.assertNotIn("final identity", self.events)

    def test_retained_wrong_topology_fails_before_transport_or_evidence(self):
        resources = self.experiment.infrastructure.resources
        endpoint = next(vm for vm in resources if vm.tier == 'endpoint')
        self.experiment = replace(self.experiment, infrastructure=replace(
            self.experiment.infrastructure,
            resources=(*resources, replace(endpoint, vm_id=max(vm.vm_id for vm in resources) + 1)),
        ))
        with self.assertRaisesRegex(ValueError, "one controller"):
            self.invoke_retained()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_pilot_routes_retained_legs_with_one_resolved_experiment(self):
        for targets in (("infrastructure",), ("software",)):
            with self.subTest(targets=targets):
                experiment = replace(self.experiment, run=replace(
                    self.experiment.run, targets=targets,
                    prepare_for_resume=targets == ("infrastructure",),
                ))
                prepared = Mock(experiment=experiment)
                with (
                    patch.object(pilot_execution, "resolve_experiment", return_value=experiment)
                    as resolve,
                    patch.object(pilot_execution, "prepare_lock", return_value=prepared) as prepare,
                    patch.object(pilot_execution, "_run_retained_experiment", create=True)
                    as retained,
                    patch.object(pilot_execution, "prepare_invocation") as admission,
                    patch("modules.runtime_dispatch.load_benchmark_runtime") as load,
                ):
                    result = run_pilot(
                        "case.yaml", repo_root=self.root,
                        attest_sshd=Mock(),
                    )
                self.assertIs(result, retained.return_value)
                resolve.assert_called_once_with("case.yaml")
                prepare.assert_called_once_with(experiment)
                self.assertEqual(retained.call_args.args, (experiment, prepared, admission.return_value))
                admission.assert_called_once_with(experiment, output_dir=None, repo_root=self.root, prepared=prepared)
                load.assert_not_called()

    def test_installed_runtime_uses_the_single_prepared_lock_before_effects(self):
        prepared = prepare_lock(self.experiment)
        binding = Mock()
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=self.experiment)
            as resolve,
            patch.object(pilot_execution, "prepare_lock", return_value=prepared) as prepare,
            patch("modules.runtime_dispatch.load_benchmark_runtime", return_value=binding)
            as load,
            patch.object(pilot_execution, "prepare_invocation",
                         side_effect=ValueError("stop before host effects")) as admission,
            self.assertRaisesRegex(ValueError, "stop before host effects"),
        ):
            run_pilot(
                "case.yaml", repo_root=self.root, attest_sshd=Mock(),
            )
        resolve.assert_called_once_with("case.yaml")
        prepare.assert_called_once_with(self.experiment)
        load.assert_called_once_with(prepared, repo_root=self.root)
        admission.assert_called_once_with(self.experiment, output_dir=None, repo_root=self.root, prepared=prepared)
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_installed_runtime_rejection_precedes_host_effects(self):
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=self.experiment),
            patch("modules.runtime_dispatch.load_benchmark_runtime",
                  side_effect=ValueError("runtime preflight")),
            patch.object(pilot_execution, "prepare_invocation") as admission,
            self.assertRaisesRegex(ValueError, "runtime preflight"),
        ):
            run_pilot(
                "case.yaml", repo_root=self.root, attest_sshd=Mock(),
            )
        admission.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_admission_rejects_a_writable_untrusted_ancestor(self):
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "untrusted ancestor"):
            _trusted_ancestors(self.root)

    def test_base_output_retains_verbatim_vectors_after_scratch_cleanup(self):
        """Completed base plays retain exact line vectors outside temporary inventory."""
        self.fresh_case()
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        vectors = (["fatal: [vm_1]: FAILED! => ", "    msg: fixture unavailable", "",
                    "PLAY RECAP *********************************************************************",
                    "vm_1 : ok=2 changed=1 unreachable=0 failed=0 skipped=0 rescued=1 ignored=0"],
                   ["[WARNING] retained warning\n"])
        install = _base_installer(self.launch, self.evidence, self.bundle,
                                  pilot_execution._Progress())
        with patch.object(pilot_execution, 'AnsibleRunner') as runner:
            runner.return_value.run_scoped_playbook.return_value = vectors
            install(self.launch.owner, name, self.launch.owner.base_ips[0], recipe)
        receipts = list(self.evidence.glob('base-play-*.json'))
        self.assertEqual(len(receipts), 1)
        receipt = json.loads(receipts[0].read_bytes())
        self.assertEqual(receipt['stdout'], vectors[0])
        self.assertEqual(receipt['stderr'], vectors[1])
        self.assertEqual(receipt['owner_index'], 0)
        self.assertEqual(receipt['owner'], self.launch.owner.name)
        self.assertEqual(receipt['base'], name)
        self.assertEqual(receipt['playbook'], 'playbooks/infrastructure/common_base_install.yml')
        self.assertEqual(receipt['playbook_ordinal'], 0)
        self.assertEqual(receipts[0].stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.evidence.glob('base-install-*')))
        self.assertNotIn('variables', receipt)
        self.assertNotIn('ssh_key', receipt)

    def test_base_output_failure_retains_full_vectors_and_preserves_primary(self):
        """A failed command retains its full vectors before strict validation propagates."""
        self.fresh_case()
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        vectors = ([f'line {index}\n' for index in range(130)], ['ERROR! command failed\n'])
        install = _base_installer(self.launch, self.evidence, self.bundle,
                                  pilot_execution._Progress())
        with (patch.object(pilot_execution, 'AnsibleRunner') as runner,
              self.assertLogs(level='ERROR'),
              self.assertRaises(SystemExit) as failure):
            runner.return_value.run_scoped_playbook.return_value = vectors
            install(self.launch.owner, name, self.launch.owner.base_ips[0], recipe)
        self.assertEqual(failure.exception.code, 1)
        receipt, = self.evidence.glob('base-play-*.json')
        self.assertEqual(json.loads(receipt.read_bytes())['stdout'], vectors[0])
        self.assertEqual(json.loads(receipt.read_bytes())['stderr'], vectors[1])
        self.assertFalse(list(self.evidence.glob('base-install-*')))

    def test_base_output_writer_failure_is_fatal_and_preserves_command_failure(self):
        """Receipt failures are fatal without replacing an existing command failure."""
        self.fresh_case()
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        install = _base_installer(self.launch, self.evidence, self.bundle,
                                  pilot_execution._Progress())
        actual_writer = pilot_execution.write_private_receipt
        secondary = OSError('output receipt unavailable')
        def write(path, *args):
            if path.name.startswith('base-play-'):
                raise secondary
            return actual_writer(path, *args)
        rescued = (["fatal: [vm_1]: FAILED! => ", "PLAY RECAP ****************",
                    "vm_1 : ok=2 changed=1 unreachable=0 failed=0 skipped=0 rescued=1 ignored=0"],
                   [])
        for primary in (None, SystemExit(1), RuntimeError('output checking failed')):
            with self.subTest(primary=primary):
                validate = primary if primary is not None else pilot_execution.check_output
                with (patch.object(pilot_execution, 'AnsibleRunner') as runner,
                      patch.object(pilot_execution, 'write_private_receipt', side_effect=write),
                      patch.object(pilot_execution, 'check_output', side_effect=validate),
                      self.assertRaises(BaseException) as failure):
                    runner.return_value.run_scoped_playbook.return_value = rescued
                    install(self.launch.owner, name, self.launch.owner.base_ips[0], recipe)
                self.assertIs(failure.exception, primary if primary is not None else secondary)
                if primary is not None:
                    self.assertTrue(any('output receipt unavailable' in note
                                        for note in getattr(primary, '__notes__', ())))

    def test_base_callback_writes_only_one_verified_slot_inventory(self):
        name = "base_cloud_kubernetes_fixture"
        address = "192.168.90.2"
        owner = Mock(base_names=[name], base_ips=[address])
        owner.name = 'local'
        recipe = BaseRecipe(
            ("playbooks/resource_manager/k8s_base_install.yml",
             "playbooks/infrastructure/common_base_install.yml"), {"registry_ip": ""}
        )
        launch = Mock(owner=owner, owners=(owner,), config={
            "qemu_base_recipes": {name: recipe},
            "ssh_key": "/private/key", "ssh_known_hosts_file": "/private/known_hosts",
        })
        install = _base_installer(launch, self.evidence, self.bundle, pilot_execution._Progress())
        expected = []

        def capture(_playbook, path, aliases, known_hosts, *, check, allow_rescued):
            expected.append(json.loads(path.read_bytes()))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(aliases, ("vm_1",))
            self.assertEqual(known_hosts, "/private/known_hosts")
            self.assertFalse(check)
            self.assertTrue(allow_rescued)
            return successful_play()

        with patch("modules.pilot_execution.AnsibleRunner") as runner:
            runner.return_value.run_scoped_playbook.side_effect = capture
            with self.assertRaisesRegex(ValueError, "unadmitted"):
                install(owner, name, "192.168.90.3", recipe)
            runner.assert_not_called()
            install(owner, name, address, recipe)
        self.assertEqual(len(expected), 2)
        self.assertEqual(expected[0], expected[1])
        self.assertIs(expected[0]["all"]["vars"]["continuum_enable_mahimahi"], False)
        self.assertNotIn("continuum_common_base_hosts", expected[0]["all"]["vars"])
        hosts = expected[0]["all"]["children"]["base"]["children"]["base_cloud"]["hosts"]
        self.assertEqual(set(hosts), {"vm_1"})
        self.assertEqual(hosts["vm_1"]["ansible_host"], address)
        self.assertEqual(hosts["vm_1"]["ansible_python_interpreter"],
                         f"/home/{name}/.continuum/python/"
                         + python_bootstrap.cache_identity()["continuum_guest_python_artifact_sha256"]
                         + "/ansible-python")
        self.assertEqual(len(list(self.evidence.glob("python-base-*.json"))), 1)
        receipts = [json.loads(path.read_bytes())
                    for path in sorted(self.evidence.glob('base-play-*.json'))]
        self.assertEqual([receipt['playbook'] for receipt in receipts], list(recipe.playbooks))
        self.assertEqual([receipt['playbook_ordinal'] for receipt in receipts], [0, 1])

    def test_normal_fresh_entry_passes_exact_remote_admission_into_runtime(self):
        remote = qemu_runtime.OwnerAdmission(
            "runner@worker", 1004, "b" * 32, Path("/worker-only/run"), 64055,
        )
        self.admission = replace(self.admission, physical_hosts=(remote,))
        self.experiment = replace(self.experiment, provider=replace(self.experiment.provider,
            config={**self.experiment.provider.config,
                    'external_physical_machines': ['runner@worker']}))
        self.invoke()
        self.assertEqual(self.effects['qemu_runtime.prepare'].call_args.kwargs[
            'owner_admissions'], (remote,))
        self.assertIn('deploy', self.events)
        self.assertIn('teardown', self.events)

    def test_one_endpoint_ordinary_coordinator_keeps_owned_context_and_optional_assets(self):
        for repository in ("docker.io/redplanet00/ordinary-fixture", "docker.io/library/busybox"):
            with self.subTest(repository=repository):
                self.events.clear()
                source = self.ordinary_endpoint(repository + "@sha256:" + "a" * 64)
                with patch.object(pilot_execution, "_read_flannel") as read:
                    result = self.invoke(source=source)
                read.assert_not_called()
                self.runtime_load.assert_called_once()
                self.assertEqual(len(self.selected_prepared.experiment.infrastructure.resources), 1)
                self.assertEqual(self.record.benchmark.procedure_id, "ordinary_workload")
                self.assertEqual(self.record.cleanup, "verified")
                self.assertEqual(self.record.phase_completed, "benchmark")
                state = json.loads((self.base / ".continuum/state.json").read_bytes())
                self.assertEqual(state["phase_completed"], "benchmark")
                self.assertEqual((result / "experiment_lock.json").read_bytes(),
                                 self.selected_prepared.serialized)
                self.assertEqual(self.events[-5:], [
                    "benchmark", "close forwards", "close registry", "teardown", "finalize",
                ])
                # The next fixture gets a fresh, empty allocation as admission requires.
                shutil.rmtree(self.base / ".continuum")

    def test_tool_checks_read_regctl_without_opening_a_transport(self):
        """Check the admission pin without writing an executable, then recheck on open."""
        tools = self.tools("guest_python_bundle", "guest_python_manifest", "regctl",
                           "flannel_manifest")
        provider = self.experiment.provider
        experiment = replace(self.experiment, provider=replace(
            provider, config={**provider.config, "tools": tools},
        ))
        prepared = prepare_lock(experiment)
        with (
            patch.object(pilot_execution, "_read_flannel", return_value=b"fixture"),
            patch.object(pinned_image_registry.tempfile, "TemporaryDirectory",
                         side_effect=AssertionError("unexpected temporary transport")),
        ):
            paths = pilot_execution.consumed_tools(experiment, prepared)
            self.assertEqual(paths["regctl"], self.regctl)
        self.regctl.write_bytes(b"replacement")
        with self.assertRaisesRegex(ValueError, "regctl binary SHA-256"):
            pilot_execution.consumed_tools(experiment, prepared)
        with self.assertRaisesRegex(ValueError, "regctl binary SHA-256"):
            with pinned_image_registry.RegctlTransport(paths["regctl"]):
                self.fail("Changed regctl reached transport")

    def test_kubernetes_missing_or_wrong_flannel_stops_before_transport(self):
        for retained in (False, True):
            for missing in (False, True):
                with self.subTest(retained=retained, missing=missing):
                    self.admission = replace(
                        self.admission, flannel_manifest=None if missing else self.manifest,
                    )
                    with self.assertRaisesRegex(ValueError, "flannel_manifest|Flannel"):
                        if retained:
                            self.invoke_retained(real_flannel=True)
                        else:
                            self.invoke(real_flannel=True)
                    self.assertEqual(self.events, [])

    def kubecontrol_case(self):
        """Resolve an actual kubecontrol selection with explicit inert artifact pins."""
        from input.configuration.resolve_experiment import resolve_experiment
        from tests.unit.kubernetes_fixtures import control_options
        documents = {
            'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
                            'provider': {'name': 'qemu', 'config': {'base_path': str(self.base)}}},
            'software': {'kind': 'ContinuumSoftware', 'schema_version': 1, 'software': {
                'modules': [{'id': 'columbo', 'type': 'kubecontrol',
                             'assign_to': {'match': {'tier': 'cloud'}},
                             'config': control_options()}]}},
            'case': {'kind': 'ContinuumExperiment', 'schema_version': 1,
                     'use': {'environment': './environment.yaml', 'software': './software.yaml'},
                     'run': {'targets': ['infrastructure', 'software']},
                     'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                         'resources': {'vms': {'count': 2, 'spec': {
                             'cores': 2, 'memory_gb': 4, 'cpu_quota': 1.0}}}}]}},
        }
        for name, document in documents.items():
            (self.root / (name + '.yaml')).write_text(yaml.safe_dump(document))
        return resolve_experiment(self.root / 'case.yaml')

    def test_kubecontrol_requires_an_admitted_flannel_manifest(self):
        """The delegated Kubernetes backend cannot receive an absent Flannel asset."""
        experiment = self.kubecontrol_case()
        admission = replace(self.admission, flannel_manifest=None)
        with self.assertRaisesRegex(ValueError, 'admitted flannel_manifest'):
            pilot_execution._software_flannel(experiment, admission)

    def test_kubecontrol_forwards_only_pinned_admitted_flannel_bytes(self):
        """Read the admitted file and enforce its release pin before forwarding bytes."""
        experiment = self.kubecontrol_case()
        admission = self.admission
        contents = self.manifest.read_bytes()
        with patch.object(pilot_execution, 'FLANNEL_MANIFEST_SHA256',
                          hashlib.sha256(contents).hexdigest()):
            self.assertEqual(pilot_execution._software_flannel(experiment, admission), contents)
            self.manifest.write_bytes(b'changed after admission')
            with self.assertRaisesRegex(ValueError, 'exact release hash'):
                pilot_execution._software_flannel(experiment, admission)

    def test_provider_recipe_validation_rejects_before_image_transport(self):
        with patch.object(qemu_runtime, "validate_request", side_effect=ValueError("pure QEMU")):
            with self.assertRaisesRegex(ValueError, "pure QEMU"):
                self.invoke()
        self.assertEqual(self.events, [])

    def test_unreviewed_recipe_rejects_before_transport_without_host_probe(self):
        recipes = self.recipes()
        owner = next(iter(recipes))
        recipes[owner] = BaseRecipe(("unreviewed.yml",), python_bootstrap.cache_identity())
        with (
            patch.object(self, "recipes", return_value=recipes),
            patch.object(qemu_runtime, "admit_hosts") as admit,
            self.assertRaisesRegex(ValueError, "must use"),
        ):
            self.invoke()
        admit.assert_not_called()
        self.assertEqual(self.events, [])

    def test_missing_ordinary_pin_rejects_before_runtime_or_transport(self):
        source = self.ordinary_endpoint("docker.io/library/busybox@sha256:" + "a" * 64)
        document = yaml.safe_load(source.read_bytes())
        del document["benchmark"]["config"]["image_pins"]
        source.write_text(yaml.safe_dump(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "image_pins"):
            self.invoke(source=source)
        self.runtime_load.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_fresh_software_only_still_rejects_without_benchmark_loading(self):
        experiment = replace(self.retained_experiment(software=True), run=replace(
            self.retained_experiment(software=True).run, required_prior_phase=None,
        ))
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=experiment),
            patch("modules.runtime_dispatch.load_benchmark_runtime") as load,
            patch.object(pilot_execution, "RegctlTransport") as transport,
            patch.object(pilot_execution, "prepare_invocation", return_value=self.admission),
            self.assertRaisesRegex(ValueError, "exact infrastructure preparation or software resume"),
        ):
            run_pilot("case.yaml", repo_root=Path(__file__).resolve().parents[2],
                      attest_sshd=Mock())
        load.assert_not_called()
        transport.assert_not_called()

    def test_success_finalizes_only_after_forward_registry_and_guest_cleanup(self):
        result = self.invoke()
        self.runtime_load.assert_called_once()
        self.effects['_base_recipes'].assert_called_once()
        self.assertEqual(
            self.events,
            ["preflight", "budget", "registry preflight", "guard", "deploy",
             "registry", "stage", "sshd", "forwards",
             "software", "benchmark", "close forwards", "close registry", "teardown", "finalize"],
        )
        self.assertEqual(self.record.cleanup, "verified")
        self.assertEqual(self.record.phase_completed, "benchmark")
        self.assertIs(type(self.record.benchmark), BenchmarkExecution)
        self.assertEqual(
            self.record.benchmark.procedure_id, self.experiment.benchmark.descriptor.name,
        )
        self.assertRegex(self.record.lock_sha256, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(result, self.record.directory)
        self.assertEqual(
            (self.base / ".continuum/experiment_lock.json").read_bytes(),
            (result / "experiment_lock.json").read_bytes(),
        )
        state = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(state["phase_completed"], "benchmark")

    def test_preflight_failure_precedes_any_effect(self):
        with self.assertRaisesRegex(ValueError, "source pin"):
            self.invoke(fail="preflight")
        self.assertEqual(self.events, ["preflight"])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_unqualified_pilot_topologies_are_rejected_before_transport(self):
        original = self.experiment
        resources = original.infrastructure.resources
        kube, endpoint = original.software
        for extra_worker in (True, False):
            with self.subTest(extra_worker=extra_worker):
                if extra_worker:
                    worker = next(vm for vm in resources if vm.tags.get("role") == "worker")
                    extra = tuple(replace(worker, vm_id=vm_id, index_in_cluster=vm_id - 2)
                                  for vm_id in range(5, 15))
                    modified = (*resources, *extra)
                    modules = replace(kube, assigned_vm_ids=(
                        *kube.assigned_vm_ids, *(vm.vm_id for vm in extra))), endpoint
                    benchmark = replace(
                        original.benchmark,
                        assigned_vm_ids=(*original.benchmark.assigned_vm_ids,
                                         *(vm.vm_id for vm in extra)),
                    )
                else:
                    extra = tuple(replace(resources[-1], vm_id=vm_id, index_in_cluster=vm_id - 2)
                                  for vm_id in range(5, 12))
                    modified = (*resources, *extra)
                    modules = kube, replace(endpoint, assigned_vm_ids=(
                        *endpoint.assigned_vm_ids, *(vm.vm_id for vm in extra)))
                    benchmark = original.benchmark
                self.experiment = replace(
                    original,
                    infrastructure=replace(original.infrastructure, resources=modified),
                    software=modules, benchmark=benchmark,
                )
                with self.assertRaisesRegex(ValueError, "one controller.*eight endpoints"):
                    self.invoke()
                self.assertEqual(self.events, [])
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_unsafe_invocation_mount_path_is_rejected_before_deployment(self):
        bad = self.root / "unsafe,evidence"
        bad.mkdir(mode=0o700)
        self.admission = replace(self.admission, evidence_root=bad)
        with self.assertRaisesRegex(ValueError, "Unsafe registry mount path"):
            self.invoke()
        self.assertEqual(self.events, ["preflight", "budget", "registry preflight"])
        self.assertEqual(list(bad.iterdir()), [])

    def test_unsafe_known_hosts_option_path_is_rejected_before_transport(self):
        bad = self.root / "unsafe$base"
        bad.mkdir(mode=0o711)
        self.admission = replace(self.admission, base_path=bad)
        self.experiment = replace(
            self.experiment,
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, "base_path": str(bad),
            }),
        )
        with self.assertRaisesRegex(ValueError, "known_hosts path"):
            self.invoke()
        self.assertEqual(self.events, [])

    def test_phase_and_teardown_failures_are_distinct(self):
        with self.assertRaisesRegex(RuntimeError, "benchmark"):
            self.invoke(fail="benchmark")
        self.assertEqual(self.record.cleanup, "verified")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertIsNone(self.record.teardown_failure)

    def test_failed_software_keeps_infrastructure_receipt_and_skips_benchmark(self):
        with self.assertRaisesRegex(RuntimeError, "software"):
            self.invoke(fail="software")
        self.assertEqual(self.record.phase_completed, "infrastructure")
        self.assertEqual(self.record.cleanup, "verified")
        self.assertNotIn("benchmark", self.events)

    def test_teardown_failure_cannot_be_reported_as_success(self):
        with self.assertRaisesRegex(RuntimeError, "teardown"):
            self.invoke(fail="teardown")
        self.assertEqual(self.record.cleanup, "failed")
        self.assertEqual(self.record.phase_completed, "benchmark")
        self.assertIsNotNone(self.record.teardown_failure)

    def test_primary_error_survives_a_teardown_failure(self):
        with self.assertRaisesRegex(RuntimeError, "benchmark"):
            self.invoke(fail="both")
        self.assertEqual(self.record.cleanup, "failed")
        self.assertEqual(str(self.record.primary_failure), "benchmark")
        self.assertEqual(str(self.record.teardown_failure), "teardown")

    def test_changed_fresh_allocation_stops_before_receipt_or_guest_creation(self):
        """Both launch routes enforce the original reservation before creating a run."""
        for benchmark in (False, True):
            with self.subTest(benchmark=benchmark):
                case = pilot_case(self)
                source = None if benchmark else case.fresh_case()
                case.admission = replace(case.admission, reserved_ips=())
                with self.assertRaisesRegex(ValueError, 'addresses differ'):
                    case.invoke(source=source)
                self.assertNotIn('deploy', case.events)
                self.assertEqual(list(case.evidence.iterdir()), [])

    def test_benchmark_transport_failure_after_teardown_still_reaches_finalizer(self):
        """The final benchmark result records failures even after guest teardown."""
        self.fail_transport_cleanup = True
        with self.assertRaisesRegex(RuntimeError, 'transport cleanup'):
            self.invoke()
        self.assertEqual(self.events[-3:], ['teardown', 'close regctl', 'finalize'])
        self.assertEqual(self.record.cleanup, 'failed')
        self.assertEqual([name for name, _ in self.record.cleanup_failures], ['regctl'])

    def test_pre_yield_launch_failure_is_reported_with_unverified_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "launch"):
            self.invoke(fail="launch")
        self.assertEqual(self.record.cleanup, "unverified")
        self.assertIsNone(self.record.phase_completed)
        self.assertNotIn("registry", self.events)

    def test_each_cleanup_runs_without_receiving_an_enclosing_phase_failure(self):
        with self.assertRaisesRegex(RuntimeError, "^benchmark$"):
            self.invoke(fail="cleanup")
        self.assertEqual(self.record.cleanup, "failed")
        self.assertEqual([name for name, _error in self.record.cleanup_failures],
                         ["forwards", "registry", "qemu"])
        self.assertEqual(self.events[-4:], ["close forwards", "close registry", "teardown", "finalize"])

    def test_untyped_benchmark_result_cannot_publish_benchmark_state(self):
        with self.assertRaisesRegex(ValueError, "benchmark.*success"):
            self.invoke(fail="no result")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertIsNone(self.record.benchmark)

    def test_returned_benchmark_failures_leave_fresh_state_at_software(self):
        """Neither the saved state nor finalizer may mark a failed workload complete."""
        for problem, error, message in (
            ("returned failure", BenchmarkFailure, "missing sample"),
            ("workload cleanup", BenchmarkFailure, "workload cleanup failed"),
            ("wrong procedure", ValueError, "benchmark result differs from the selected procedure"),
        ):
            with self.subTest(problem=problem):
                case = pilot_case(self)
                with self.assertRaisesRegex(error, f"^{message}$") as caught:
                    case.invoke(fail=problem)
                state = json.loads((case.base / ".continuum/state.json").read_bytes())
                self.assertEqual(state["phase_completed"], "software")
                self.assertEqual(case.record.phase_completed, "software")
                self.assertIs(case.record.primary_failure, caught.exception)
                if error is BenchmarkFailure:
                    self.assertIs(caught.exception.evidence, case.record.benchmark)
                self.assertEqual(case.events.count("teardown"), 1)
                self.assertEqual(case.events[-2:], ["teardown", "finalize"])

    def test_registry_readonly_preflight_checks_exact_image_and_port(self):
        for selected in (5000, 51193):
            with self.subTest(selected=selected), \
                 patch.object(owned_registry, "_check_image", return_value="image") as image, \
                 patch.object(owned_registry, "_assert_port_available") as port:
                self.assertEqual(owned_registry.preflight_owned_registry(selected), "image")
                image.assert_called_once_with()
                port.assert_called_once_with(selected)
                port.side_effect = ValueError('registry port unavailable')
                with self.assertRaisesRegex(ValueError, 'registry port unavailable'):
                    owned_registry.preflight_owned_registry(selected)

    def test_normal_preparation_uses_configured_registry_port_in_admission_and_base_recipe(self):
        for selected, expected in ((None, 5000), (51193, 51193)):
            with self.subTest(selected=selected):
                config = dict(self.experiment.provider.config)
                if selected is not None:
                    config['registry_port'] = selected
                experiment = replace(self.experiment, provider=replace(
                    self.experiment.provider, config=config))
                local = SimpleNamespace(owner_id='local', uid=os.geteuid(),
                    machine_id=self.admission.machine_id, libvirt_uid=1001)
                with (
                    patch.object(pilot_execution, 'validate_workspace', return_value=self.base),
                    patch.object(pilot_execution, 'output_root', return_value=self.evidence),
                    patch.object(pilot_execution, '_prepare_tools', return_value=({}, self.bundle)),
                    patch.object(pilot_execution, '_validate_host'),
                    patch.object(pilot_execution, '_admitted_capacities', return_value=()),
                    patch.object(qemu_runtime, 'observe_owners', return_value=(local,)),
                    patch.object(qemu_runtime, 'inspect_workspace_cache'),
                    patch.object(qemu_runtime, 'plan', return_value=self.launch) as plan,
                ):
                    admission = pilot_execution.prepare_invocation(
                        experiment, repo_root=Path(__file__).resolve().parents[2])
                self.assertEqual(admission.registry_port, expected)
                recipes = admission.base_recipes
                self.assertIs(plan.call_args.kwargs['base_recipes'], recipes)
                with self.assertRaises(TypeError):
                    recipes['k8s-main'] = recipes['endpoint-runtime']
                self.assertEqual(recipes['k8s-main'].variables['registry_ip'],
                                 f'127.0.0.1:{expected}')

    def test_shared_registry_uses_original_software_images_without_a_daemon_lifecycle(self):
        namespace = 'continuum/course'
        experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config,
                                              'registry_namespace': namespace}))
        prepared = prepare_lock(experiment)
        admission = replace(self.admission, registry_namespace=namespace)
        with (
            ExitStack() as stack,
            patch.object(pilot_execution, 'preflight_shared_registry') as preflight,
            patch.object(pilot_execution, 'preflight_owned_registry') as owned_preflight,
            patch.object(pilot_execution, 'owned_registry') as owned,
        ):
            pilot_execution._preflight_registry(admission, prepared)
            registry = pilot_execution._enter_registry(
                stack, admission, prepared, self.evidence, uuid4(), None)
        expected = tuple(image for phase in prepared.plan.phases if phase.phase == 'software'
                         for image in phase.images)
        self.assertTrue(expected)
        self.assertEqual(registry, pinned_image_registry.SharedRegistry(
            '127.0.0.1:5000', namespace, expected))
        self.assertEqual(preflight.call_count, 2)
        owned_preflight.assert_not_called()
        owned.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'registry differs'):
            _invocation(replace(admission, registry_namespace=None), experiment)

    def test_cold_budget_counts_unique_aliases_but_not_unique_source_images(self):
        declaration = prepare_lock(self.experiment).plan.phases[1].images[0]
        same_alias = replace(declaration, owner="other")
        other_alias = replace(declaration, local_name="other:1")
        identity = ImageIdentity(LeafManifest(
            declaration.source_manifest_digest,
            BlobDescriptor(declaration.expected_config_digest, 11, "config"),
            (BlobDescriptor("sha256:" + "b" * 64, 13, "layer"),),
        ), "linux/amd64")
        key = declaration.source_ref, declaration.platform, declaration.expected_config_digest
        batch = pinned_image_registry.PreparedImageBatch(
            (declaration, same_alias, other_alias), "missing", {key: identity}
        )
        self.assertEqual(
            pinned_image_registry.require_cold_blob_budget(batch, max_declared_blob_bytes=48), 48
        )
        with self.assertRaisesRegex(ValueError, "48 bytes"):
            pinned_image_registry.require_cold_blob_budget(batch, max_declared_blob_bytes=47)

    def test_cold_budget_and_registry_checks_precede_deployment(self):
        for phase, message in (
            ("budget", "declared blob budget"),
            ("registry preflight", "registry port unavailable"),
        ):
            with self.subTest(phase=phase):
                self.events.clear()
                with self.assertRaisesRegex(ValueError, message):
                    self.invoke(fail=phase)
                self.assertNotIn("deploy", self.events)
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_base_preflight_rejection_precedes_transport_and_guest_effects(self):
        with self.assertRaisesRegex(ValueError, "base preflight"):
            self.invoke(fail="base preflight")
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_module_base_recipe_receives_exact_selection_and_rejects_untyped_output(self):
        prepared = prepare_lock(self.experiment)
        selection = self.experiment.software[0]
        owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
        runtime = Mock()
        runtime.base_recipe.return_value = object()
        admission = self.admission
        with (
            patch.object(pilot_execution, "load_software_runtimes", return_value={owner: runtime})
            as load,
            self.assertRaisesRegex(ValueError, "typed QEMU base recipe"),
        ):
            _base_recipes(self.experiment, prepared, repo_root=self.root)
        load.assert_called_once_with(self.experiment, prepared.plan, repo_root=self.root)
        runtime.base_recipe.assert_called_once_with(
            selection, f"127.0.0.1:{admission.registry_port}",
        )
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_state_durability_error_keeps_last_confirmed_phase(self):
        with self.assertRaises(ReceiptDurabilityError):
            self.invoke(fail="state sync")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertEqual(self.record.cleanup, "verified")
        observed = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(observed["phase_completed"], "benchmark")

    def test_package_pin_is_only_for_stock_cloud_and_renders_exact_apt_names(self):
        prepared = prepare_lock(self.experiment)
        root = Path(__file__).resolve().parents[2]
        with patch.object(
            pilot_execution, "load_software_runtimes",
            wraps=pilot_execution.load_software_runtimes,
        ) as load:
            recipes = _base_recipes(self.experiment, prepared, repo_root=root)
        load.assert_called_once_with(self.experiment, prepared.plan, repo_root=root)
        key = "continuum_k8s_package_version"
        self.assertEqual(recipes["k8s-main"].variables[key], "1.27.0-2.1")
        self.assertNotIn(key, recipes["endpoint-runtime"].variables)
        launch = qemu_runtime.plan(
            self.experiment, (HostCapacity("local", tuple(range(16))),),
            repo_root=root, username="runner", base_recipes=recipes,
        )
        slots = launch.config["qemu_base_recipes"]
        cloud = next(recipe for name, recipe in slots.items() if name.startswith("base_cloud_"))
        self.assertEqual(cloud.variables[key], "1.27.0-2.1")
        root = Path(__file__).resolve().parents[2]
        tasks = yaml.safe_load(
            (root / "roles/resource_manager/k8s_prereqs/tasks/main.yml").read_bytes()
        )
        install = next(task for task in tasks if task["name"] == "Install Kubernetes binaries")
        templates = [Environment().from_string(item) for item in install["ansible.builtin.apt"]["name"]]
        names = ["kubelet", "kubeadm", "kubectl"]
        self.assertEqual([template.render() for template in templates], names)
        self.assertEqual(
            [template.render(**{key: "1.27.0-2.1"}) for template in templates],
            [name + "=1.27.0-2.1" for name in names],
        )
