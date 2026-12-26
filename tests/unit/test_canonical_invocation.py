"""Ordinary three-document invocation preparation without an admission file."""

from dataclasses import replace
from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch

import continuum
from modules import pilot_execution
from modules.infrastructure.qemu import runtime
from modules.pilot_execution import _invocation
from tests.unit.pilot_fixtures import pilot_case
from tests.unit.workload_fixtures import pinned_classification


ROOT = Path(__file__).resolve().parents[2]


class CanonicalInvocationTests(unittest.TestCase):
    def test_standalone_classification_uses_its_own_valid_pins_without_operational_policy(self):
        """Independent CLI runs may select other compatible workload images."""
        import yaml
        from input.configuration.resolved_lock import prepare_lock, _intent
        from input.configuration.resolve_experiment import resolve_experiment
        from modules.runtime_dispatch import load_benchmark_runtime
        from scripts.test.support import e2e_utils
        settings = json.loads(prepare_lock(pinned_classification()).serialized)[
            'payload']['settings']
        experiment, environment, software = _intent(settings)
        experiment.update(kind='ContinuumExperiment', schema_version=1,
                          use={'environment': './environment.yaml', 'software': './software.yaml'})
        environment.update(kind='ContinuumEnvironment', schema_version=1)
        software.update(kind='ContinuumSoftware', schema_version=1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, document in (('experiment', experiment), ('environment', environment),
                                    ('software', software)):
                (root/(name+'.yaml')).write_text(yaml.safe_dump(document))
            source = root/'experiment.yaml'
            prepared = prepare_lock(resolve_experiment(source))
            self.assertEqual(load_benchmark_runtime(prepared,
                repo_root=Path(__file__).resolve().parents[2]).procedure_id, 'image_classification')
            binding, _ = e2e_utils.resolve_canonical_case(str(source), None)
            self.assertEqual(binding['experiment'], str(source))

    def test_public_unspecified_attachment_accepts_explicit_mcs_values_but_constraints_reject(self):
        import yaml
        from scripts.test.support import e2e_utils
        fixture = pilot_case(self)
        actual = fixture.fresh_case()
        public = fixture.root/'public.yaml'
        document = yaml.safe_load(actual.read_bytes())
        selected_env = fixture.root/'selected-environment.yaml'
        env_path = fixture.root/'environment.yaml'
        selected_env.write_bytes(env_path.read_bytes())
        document['use']['environment'] = str(selected_env)
        public.write_text(yaml.safe_dump(document))
        environment = yaml.safe_load(env_path.read_bytes())
        environment['provider']['config'].update(bridge='br0', gateway='192.168.1.99',
            ip={'prefix': '192.168', 'middle': 190, 'middle_base': 191})
        env_path.write_text(yaml.safe_dump(environment))
        mapping = {'experiments': {str(public): {'experiment': str(actual)}}}
        binding, _ = e2e_utils.resolve_canonical_case(str(public), mapping)
        self.assertEqual(binding['experiment'], str(actual))
        selected = yaml.safe_load(selected_env.read_bytes())
        for key, value in (('bridge', 'virbr0'), ('gateway', '192.168.100.1')):
            with self.subTest(key=key):
                selected['provider']['config'][key] = value
                selected_env.write_text(yaml.safe_dump(selected))
                with self.assertRaisesRegex(ValueError, 'provider/resource'):
                    e2e_utils.resolve_canonical_case(str(public), mapping)
                selected['provider']['config'].pop(key)
        selected_env.write_text(yaml.safe_dump(selected))
        actual_document = yaml.safe_load(actual.read_bytes())
        actual_document['infrastructure']['network']['emulation'] = True
        actual.write_text(yaml.safe_dump(actual_document))
        with self.assertRaisesRegex(ValueError, 'protocol or resources'):
            e2e_utils.resolve_canonical_case(str(public), mapping)
    def test_runner_manifest_has_only_composed_experiment_mapping(self):
        from scripts.test.support import e2e_utils
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'manifest.json'
            document = {'experiments': {'case': {'experiment': '/operator/case.yaml'}}}
            path.write_text(json.dumps(document))
            self.assertEqual(e2e_utils.load_test_manifest(str(path)), document)
            path.write_text(json.dumps({'admissions': {'case': {
                'experiment': '/operator/case.yaml', 'admission': '/receipt'}}}))
            with self.assertRaises(ValueError):
                e2e_utils.load_test_manifest(str(path))

    def test_closed_provider_inputs_preserve_venv_and_consumed_asset_locators(self):
        from modules.infrastructure.qemu.descriptor import _resolve_options
        options = _resolve_options({'base_path': '/tmp/ordinary-run', 'bridge': 'virbr0',
            'gateway': '192.168.100.1', 'tools': {'regctl': '/opt/continuum/regctl'}},
            Path('/case.yaml'), 'provider.config')
        self.assertEqual(options['tools']['regctl'], '/opt/continuum/regctl')
        for tools in ({'foreign': '/file'}, {'regctl': '../tool'}, {'regctl': 1}):
            with self.subTest(tools=tools), self.assertRaises(ValueError):
                _resolve_options({'tools': tools}, Path('/case.yaml'), 'provider.config')
        for value in (None, False, 3, [], {}, "relative"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "flannel_manifest"):
                _resolve_options({"tools": {"flannel_manifest": value}},
                                 Path("/case.yaml"), "provider.config")

    def test_cli_is_canonical_without_environment_selector(self):
        with patch.dict('os.environ', {}, clear=True), patch.object(
            continuum, '_run_canonical', return_value=0, create=True,
        ) as run:
            self.assertEqual(continuum.cli(['case.yaml', '--output-dir', '/private/results']), 0)
        run.assert_called_once_with('case.yaml', output_dir='/private/results', verbose=False,
                                    handoff={})

    def test_allocation_views_do_not_include_base_addresses_in_retained_scope(self):
        experiment = pinned_classification()
        experiment = replace(experiment, provider=replace(experiment.provider,
            config={**experiment.provider.config, 'base_path': '/tmp/canonical-view-fixture'}))
        from modules.infrastructure.qemu.placement import HostCapacity
        launch = runtime._plan_guests(experiment, (HostCapacity('local', tuple(range(8))),),
                                     Path(__file__).resolve().parents[2], 'runner')
        self.assertEqual(launch.workload_addresses, frozenset(g.ip for g in launch.guests))
        self.assertLess(launch.workload_addresses, launch.addresses)

    def test_owner_observations_require_configured_order_and_exact_remote_authority(self):
        """Reject wrong or reordered remote ownership before capacity checks."""
        fixture = pilot_case(self)
        fixture.fresh_case()
        experiment = fixture.experiment
        worker = runtime.OwnerAdmission("runner@worker", 1004, "b" * 32,
                                        Path("/only-on-worker/run"), 64055)
        peer = replace(worker, owner_id="runner@peer", machine_id="c" * 32)
        local = runtime.OwnerAdmission("local", fixture.admission.uid,
                                       fixture.admission.machine_id, fixture.base, 1001)
        options = dict(experiment.provider.config,
                       external_physical_machines=[worker.owner_id, peer.owner_id])
        experiment = replace(experiment, provider=replace(experiment.provider, config=options))
        with (
            patch.object(runtime, "observe_owners") as observe,
            patch.object(runtime, "admit_hosts") as probe,
            patch.object(runtime, "plan", return_value=fixture.launch) as plan,
            patch.object(runtime, "inspect_workspace_cache"),
        ):
            for observations in (
                (peer, worker), (worker,), (worker, peer, peer),
                (replace(worker, uid=True), peer),
                (replace(worker, owner_id=[]), peer),
                (replace(worker, real_root=Path("/tmp/../other")), peer),
                (replace(worker, machine_id="wrong"), peer),
                (replace(worker, libvirt_uid=worker.uid), peer),
            ):
                observe.return_value = (local, *observations)
                with self.subTest(observations=observations), self.assertRaisesRegex(
                    ValueError, "Observed physical owners|exact remote host admission",
                ):
                    pilot_execution.prepare_invocation(experiment, repo_root=ROOT)
                probe.assert_not_called()
                plan.assert_not_called()

            observe.return_value = (local, worker, peer)
            admission = pilot_execution.prepare_invocation(experiment, repo_root=ROOT)
            self.assertEqual(admission.physical_hosts, (worker, peer))
            self.assertEqual(plan.call_args.kwargs["owner_admissions"], (worker, peer))
            probe.assert_called_once()

    def test_invalid_software_is_rejected_before_observing_owners(self):
        """Check recipe admission before inspecting even the first physical host."""
        fixture = pilot_case(self)
        fixture.fresh_case(software=True)
        with (
            patch.object(pilot_execution, "load_software_runtimes",
                         side_effect=ValueError("invalid software")),
            patch.object(runtime, "observe_owners") as observe,
            self.assertRaisesRegex(ValueError, "invalid software"),
        ):
            pilot_execution.prepare_invocation(fixture.experiment, repo_root=ROOT)
        observe.assert_not_called()

    def test_invocation_rechecks_machine_python_and_private_output_before_effects(self):
        """Detect drift between preparation and entry to an execution route."""
        fixture = pilot_case(self)
        fixture.fresh_case()
        local = runtime.OwnerAdmission("local", fixture.admission.uid,
                                       fixture.admission.machine_id, fixture.base, 1001)
        with (
            patch.object(runtime, "observe_owners", return_value=(local,)),
            patch.object(runtime, "admit_hosts"),
            patch.object(runtime, "plan", return_value=fixture.launch),
            patch.object(runtime, "inspect_workspace_cache"),
        ):
            admission = pilot_execution.prepare_invocation(fixture.experiment, repo_root=ROOT)

        for changed, reason in (
            (replace(admission, machine_id="foreign"), "different machine"),
            (replace(admission, uid=0), "numeric UID"),
            (replace(admission, python_launcher=fixture.root / "other"), "invocation path"),
            (replace(admission, python_sha256="0" * 64), "executable bytes"),
            (replace(admission, registry_port=51193), "registry differs"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                _invocation(changed, fixture.experiment)

        fixture.evidence.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "owner-private"):
            _invocation(admission, fixture.experiment)
        fixture.evidence.rmdir()
        fixture.evidence.symlink_to(fixture.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "separate canonical"):
            _invocation(admission, fixture.experiment)
        for overlap in (fixture.base, fixture.base / "nested", fixture.root):
            with self.subTest(overlap=overlap), self.assertRaisesRegex(ValueError, "separate"):
                pilot_execution.output_root(fixture.experiment, overlap)
        self.assertEqual(list(fixture.base.iterdir()), [])

    def test_preparation_consumes_only_selected_tools_and_derives_route_addresses(self):
        original = pinned_classification()
        from modules.infrastructure.qemu.placement import HostCapacity
        from infrastructure.qemu.qemu import BaseRecipe
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / 'run'
            base.mkdir(mode=0o711)
            tools = {key: str(root / key) for key in ('guest_python_bundle',
                                                     'guest_python_manifest')}
            for value in tools.values():
                Path(value).write_bytes(b'fixture')
            experiment = replace(original, benchmark=None, software=(),
                provider=replace(original.provider, config={**original.provider.config,
                    'base_path': str(base), 'bridge': 'virbr0', 'gateway': '192.168.100.1',
                    'tools': tools}), run=replace(original.run, targets=('infrastructure',)))
            observation = runtime.OwnerAdmission('local', 1002, 'a'*32, base, 64055)
            with patch.object(pilot_execution, '_validate_host'), \
                    patch.object(pilot_execution, '_trusted_ancestors'), \
                    patch.object(runtime, 'observe_owners', return_value=(observation,),
                                 create=True), \
                    patch.object(runtime, 'admit_hosts',
                                 return_value=(HostCapacity('local', tuple(range(8))),)), \
                    patch.object(pilot_execution.python_bootstrap, 'prepare_bundle'), \
                    patch.object(pilot_execution, '_base_recipes', return_value={}), \
                    patch.object(pilot_execution, 'RegctlTransport') as regctl:
                admission = pilot_execution.prepare_invocation(
                    experiment, output_dir=root/'results', repo_root=ROOT)
            self.assertEqual(admission.base_path, base)
            self.assertEqual(admission.uid, 1002)
            self.assertIsNone(admission.regctl)
            self.assertGreater(len(admission.reserved_ips), len(experiment.infrastructure.resources))
            regctl.assert_not_called()

