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
from tests.unit import test_owned_plan


class CanonicalInvocationTests(unittest.TestCase):
    def test_standalone_classification_uses_its_own_valid_pins_without_operational_a3_policy(self):
        import yaml
        from input.configuration.resolved_lock import prepare_lock, _intent
        from input.configuration.resolve_experiment import resolve_experiment
        from modules.runtime_dispatch import load_benchmark_runtime
        from scripts.test.support import e2e_utils
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        settings = json.loads(prepare_lock(fixture._pinned_experiment()).serialized)[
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
            binding = e2e_utils.canonical_case_mapping(str(source), None)
            self.assertEqual(binding['experiment'], str(source))

    def test_public_unspecified_attachment_accepts_explicit_mcs_values_but_constraints_reject(self):
        import yaml
        from tests.unit import test_pilot_execution
        from scripts.test.support import e2e_utils
        fixture = test_pilot_execution.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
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
        self.assertEqual(e2e_utils.canonical_case_mapping(str(public), mapping)['experiment'],
                         str(actual))
        selected = yaml.safe_load(selected_env.read_bytes())
        for key, value in (('bridge', 'virbr0'), ('gateway', '192.168.100.1')):
            with self.subTest(key=key):
                selected['provider']['config'][key] = value
                selected_env.write_text(yaml.safe_dump(selected))
                with self.assertRaisesRegex(ValueError, 'provider/resource'):
                    e2e_utils.canonical_case_mapping(str(public), mapping)
                selected['provider']['config'].pop(key)
        selected_env.write_text(yaml.safe_dump(selected))
        actual_document = yaml.safe_load(actual.read_bytes())
        actual_document['infrastructure']['network']['emulation'] = True
        actual.write_text(yaml.safe_dump(actual_document))
        with self.assertRaisesRegex(ValueError, 'protocol or resources'):
            e2e_utils.canonical_case_mapping(str(public), mapping)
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

    def test_cli_is_canonical_without_environment_selector(self):
        with patch.dict('os.environ', {}, clear=True), patch.object(
            continuum, '_run_canonical', return_value=0, create=True,
        ) as run:
            self.assertEqual(continuum.cli(['case.yaml', '--output-dir', '/private/results']), 0)
        run.assert_called_once_with('case.yaml', output_dir='/private/results', verbose=False,
                                    handoff={})

    def test_allocation_views_do_not_include_base_addresses_in_retained_scope(self):
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        experiment = fixture._pinned_experiment()
        experiment = replace(experiment, provider=replace(experiment.provider,
            config={**experiment.provider.config, 'base_path': '/tmp/canonical-view-fixture'}))
        from modules.infrastructure.qemu.placement import HostCapacity
        launch = runtime._plan_guests(experiment, (HostCapacity('local', tuple(range(8))),),
                                     Path(__file__).resolve().parents[2], 'runner')
        self.assertEqual(launch.workload_addresses, frozenset(g.ip for g in launch.guests))
        self.assertLess(launch.workload_addresses, launch.addresses)

    def test_preparation_consumes_only_selected_tools_and_derives_route_addresses(self):
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original = fixture._pinned_experiment()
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
                    experiment, output_dir=root/'results', repo_root=Path(__file__).resolve().parents[2])
            self.assertEqual(admission.base_path, base)
            self.assertEqual(admission.uid, 1002)
            self.assertIsNone(admission.regctl)
            self.assertGreater(len(admission.reserved_ips), len(experiment.infrastructure.resources))
            regctl.assert_not_called()

