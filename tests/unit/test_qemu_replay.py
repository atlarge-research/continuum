"""Offline QEMU replay admission and held cleanup boundaries; no guest effects."""

# Native callbacks execute synchronously inside each subtest's patch scope.
# pylint: disable=cell-var-from-loop

from contextlib import contextmanager, nullcontext
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from infrastructure import replay as guest_replay
from input.configuration.replay_inputs import BUILTIN_TRACE_PAIRS
from input.configuration.resolved_experiment import Network, TraceFile, TracePair, freeze
from modules.infrastructure.qemu import replay
from modules.infrastructure.qemu import runtime
from modules import pilot_execution
from modules.infrastructure.qemu.placement import HostCapacity
from modules.infrastructure.qemu.deployment_state import GuestAllocation, GuestBinding
from tests.unit.test_replay_lifecycle import spec
from tests.unit.test_qemu_runtime import (
    _bound_fixture, _deployment_options, _experiment, _phase_launch,
)


ROOT = Path(__file__).resolve().parents[2]


class QemuReplayTests(unittest.TestCase):
    """Use real input checks and context management with only native boundaries replaced."""

    def settings(self):
        """Select the canonical pinned Verizon pair."""
        return Network(True, '4g_us_verizon_mahimahi', freeze({}),
                       trace_pair=BUILTIN_TRACE_PAIRS['4g_us_verizon_mahimahi'])

    def test_input_identity_binds_helper_recipe_and_both_trace_directions(self):
        """Changing either the supplied trace or helper recipe changes base-cache intent."""
        prepared = replay.prepare_inputs(self.settings(), ROOT)
        self.assertEqual(prepared['build_recipe']['source_revision'],
                         '42c0e016778e1ad61617b33a7c6758e575599b5d')
        self.assertEqual(prepared['traces']['uplink']['sha256'],
                         self.settings().trace_pair.uplink.sha256)
        self.assertEqual(prepared['helper_sha256'], guest_replay.hashlib.sha256(
            (ROOT/'infrastructure/replay.py').read_bytes()).hexdigest())

    def test_custom_trace_bytes_are_verified_before_native_work(self):
        """A supplied digest and a valid positive timestamp schedule are both required."""
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory)/'trace'
            trace.write_bytes(b'0\n1\n')
            digest = 'sha256:'+guest_replay.hashlib.sha256(trace.read_bytes()).hexdigest()
            pair = TracePair(TraceFile(str(trace), digest), TraceFile(str(trace), digest))
            settings = replace(self.settings(), wireless_preset='custom_mahimahi', trace_pair=pair)
            self.assertTrue(replay.prepare_inputs(settings, ROOT)['custom'])
            trace.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                replay.prepare_inputs(settings, ROOT)

    def test_trace_staging_is_readable_after_mahimahi_drops_privileges(self):
        """Exercise the actual upload program's layout policy without executing its writes."""
        namespace = {'__name__': 'continuum_upload_fixture'}
        exec(replay._UPLOAD, namespace)  # pylint: disable=exec-used,protected-access
        identifier = '12345678123442348234123456789abc'
        directories, mode = namespace['layout'](Path(
            '/home/mahimahi/continuum-'+identifier+'-uplink'))
        self.assertEqual(directories, [(Path('/home/mahimahi'), 0o755)])
        self.assertEqual(mode, 0o644)
        directories, mode = namespace['layout'](Path(
            '/run/continuum-replay/'+identifier+'/helper.py'))
        self.assertTrue(all(permissions == 0o700 for _path, permissions in directories))
        self.assertEqual(mode, 0o600)
        with self.assertRaises(ValueError):
            namespace['layout'](Path('/etc/passwd'))

    def test_lost_deployment_guard_prevents_upload_subprocess(self):
        """The one direct SSH byte stream must honor the existing held operation guard."""
        deployment = SimpleNamespace(guard_check=Mock(side_effect=RuntimeError('guard lost')))
        with patch.object(replay.subprocess, 'run') as native:
            with self.assertRaisesRegex(RuntimeError, 'guard lost'):
                replay._upload(  # pylint: disable=protected-access
                    deployment, None, '/unused', b'input', 'a'*64, report={})
        native.assert_not_called()

    def test_source_acquisition_precedes_canonical_base_snapshot(self):
        """A fresh pinned source cache must exist before QEMU freezes its recipe fingerprint."""
        cache = '/private/replay-allocation/.continuum/mahimahi'
        variables = {'continuum_enable_mahimahi': True, 'mahimahi_cache_dir': cache,
                     'mahimahi_repo_dir': cache+'/repo', 'mahimahi_source_dir': cache+'/source'}
        config = {'ssh_pinned_host_keys': True,
                  'infrastructure': {'base_path': '/private/replay-allocation'},
                  'prefetch_image_requirements': [],
                  'qemu_base_recipes': {'base0_alice': runtime.qemu.BaseRecipe((), variables)}}
        events = []
        runner = Mock()
        runner.run_playbook.side_effect = lambda *_args, **_kw: events.append('acquire')
        with patch.object(runtime.qemu, '_prepare_base_images',
                          side_effect=lambda *_args, **_kw: events.append('snapshot')):
            runtime.qemu.base_image(config, (SimpleNamespace(base_names=['base0_alice']),),
                                    runner=runner, base_installer=Mock())
        self.assertEqual(events, ['acquire', 'snapshot'])
        self.assertEqual(runner.run_playbook.call_args.args,
                         ('playbooks/infrastructure/qemu_prepare_replay_source.yml',))
        expected = {key: value for key, value in variables.items() if key.startswith('mahimahi_')}
        self.assertEqual(runner.run_playbook.call_args.kwargs['extra_vars'], expected)

    def test_replay_plan_binds_build_and_helper_into_existing_generic_base(self):
        """The shared infrastructure-only base explicitly installs replay for both clones."""
        experiment = _experiment(Path('/private/replay-allocation'))
        resources = (experiment.infrastructure.resources[0],
                     replace(experiment.infrastructure.resources[1], tier='endpoint'))
        experiment = replace(experiment, infrastructure=replace(
            experiment.infrastructure, resources=resources, network=self.settings()))
        launch = runtime.plan(experiment, (HostCapacity('local', tuple(range(8))),),
                              repo_root=ROOT, username='alice')
        recipes = list(launch.config['qemu_base_recipes'].values())
        self.assertEqual(len(recipes), 1)
        self.assertIs(recipes[0].variables['continuum_enable_mahimahi'], True)
        self.assertEqual(recipes[0].variables['mahimahi_source_dir'],
                         '/private/replay-allocation/.continuum/mahimahi/source')
        self.assertEqual(len(recipes[0].variables['continuum_replay_inputs_sha256']), 64)
        self.assertEqual(launch.config['qemu_replay']['traces']['uplink']['sha256'],
                         self.settings().trace_pair.uplink.sha256)
        name = launch.owners[0].base_names[0]
        metadata = runtime.qemu._expected_base_image_metadata(  # pylint: disable=protected-access
            launch.config, launch.owners, name, timezone='UTC')
        self.assertIs(metadata['base_recipe_inputs']['mahimahi_enabled'], True)
        runtime.qemu.validate_canonical_base_install(launch.config, launch.owners, Mock())
        inventories = []

        def inspect_inventory(_playbook, path, *_args):
            inventories.append(json.loads(path.read_bytes()))

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(pilot_execution, '_python_installation',
                         return_value=SimpleNamespace(ansible_interpreter='/managed/python')),
            patch.object(pilot_execution, 'AnsibleRunner') as runner,
        ):
            runner.return_value.run_scoped_playbook.side_effect = inspect_inventory
            install = pilot_execution._base_installer(  # pylint: disable=protected-access
                launch, Path(directory), Mock(), Mock())
            install(launch.owners[0], name, launch.owners[0].base_ips[0], recipes[0])
        self.assertIs(inventories[0]['all']['vars']['continuum_enable_mahimahi'], True)

    def test_physical_layout_is_derived_before_target_routes_change(self):
        """Retain a non-/16 prefix, routed cloud gateway and disjoint SSH management peer."""
        resources = [SimpleNamespace(vm_id=vm_id, tier=tier) for vm_id, tier in (
            (1, 'endpoint'), (2, 'cloud'), (3, 'edge'))]
        guests = (GuestAllocation(1, 'local', 'endpoint0_alice', '172.20.1.8'),
                  GuestAllocation(2, 'local', 'cloud0_alice', '203.0.113.20'),
                  GuestAllocation(3, 'local', 'edge0_alice', '172.20.1.10'))
        launch = SimpleNamespace(config={
            'qemu_replay': replay.prepare_inputs(self.settings(), ROOT)},
                                 guests=[SimpleNamespace(placement=SimpleNamespace(resource=row))
                                         for row in resources])

        def command(vm_id, argv):
            self.assertEqual(vm_id, 1)
            if argv[:5] == ['ip', '-j', '-4', 'route', 'get']:
                row = {'dev': 'enp7s0', 'prefsrc': '172.20.1.8'}
                if argv[-1] == '203.0.113.20':
                    row['gateway'] = '172.20.1.1'
                return json.dumps([row])
            if argv[0] == 'ip':
                return json.dumps([{'ifname': 'enp7s0', 'addr_info': [
                    {'local': '172.20.1.8', 'prefixlen': 24}]}])
            return '172.20.1.1\n'

        rows = replay._specifications(  # pylint: disable=protected-access
            launch, SimpleNamespace(allocations=guests), command)
        self.assertEqual(len(rows), 1)
        vm_id, actual = rows[0]
        self.assertEqual(vm_id, 1)
        self.assertEqual(actual['address'], '172.20.1.8/24')
        self.assertEqual(actual['interface'], 'enp7s0')
        self.assertEqual(actual['management_destinations'], ['172.20.1.1'])
        self.assertEqual(actual['targets'], [
            {'address': '203.0.113.20', 'gateway': '172.20.1.1'},
            {'address': '172.20.1.10', 'gateway': None},
        ])

    def test_module_selected_cloud_base_does_not_adopt_endpoint_replay_role(self):
        """Cloud software bases retain an explicit false role condition in cache identity."""
        launch = _phase_launch()
        launch.config['qemu_replay'] = replay.prepare_inputs(self.settings(), ROOT)
        name, recipe = next(iter(launch.config['qemu_base_recipes'].items()))
        bound = runtime._bind_recipe(  # pylint: disable=protected-access
            launch.config, name, recipe)
        self.assertIs(bound.variables['continuum_enable_mahimahi'], False)

    def test_replay_scope_closes_before_vm_rollback_on_body_failure(self):
        """The actual deployment context unwinds replay while guest identities still exist."""
        launch = _phase_launch()
        domains = _bound_fixture(launch)
        events = []

        @contextmanager
        def scope(*_args):
            events.append('start')
            try:
                yield
            finally:
                events.append('stop')

        with (
            patch.object(runtime, 'inspect', return_value=frozenset()),
            patch.object(runtime.ansible, 'admit_physical_python', return_value={}),
            patch.object(runtime, 'account_guard'), patch.object(runtime, '_create_workspace'),
            patch.object(runtime.qemu, 'start'),
            patch.object(runtime.qemu, 'bind_new_domains', return_value=(domains, ())),
            patch.object(runtime, '_verify_guest_ssh'),
            patch.object(runtime, 'replay_session', side_effect=scope),
            patch.object(runtime.qemu, 'destroy_bound_domains',
                         side_effect=lambda *_args: events.append('destroy')),
            patch.object(runtime.qemu, 'scrub_unattached_seeds'),
        ):
            with self.assertRaisesRegex(RuntimeError, 'body'):
                with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                    events.append('body')
                    raise RuntimeError('body failed')
        self.assertEqual(events, ['start', 'body', 'stop', 'destroy'])

    def test_portable_replay_snapshot_preserves_post_close_cleanup(self):
        """The portable bundle receives the final report rather than the entry-time snapshot."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, evidence = root/'runtime', root/'result'
            (base/'.continuum').mkdir(parents=True, mode=0o700)
            evidence.mkdir(mode=0o700)
            source = base/'.continuum/replay_validation.json'
            raw = b'{"schema_version":1,"status":"complete","cleanup":"verified"}\n'
            source.write_bytes(raw)
            source.chmod(0o600)
            experiment = _experiment(base)
            experiment = replace(experiment, infrastructure=replace(
                experiment.infrastructure, network=self.settings()))
            progress = SimpleNamespace(primary=None, cleanup_failures=[], uncertain_resources=[])
            pilot_execution._snapshot_final_replay(  # pylint: disable=protected-access
                experiment, SimpleNamespace(base_path=base), evidence, progress)
            self.assertEqual((evidence/'replay_validation.json').read_bytes(), raw)
            self.assertEqual(progress.cleanup_failures, [])
            self.assertIn(('infrastructure.replay_validation', 'replay_validation.json'),
                          pilot_execution._fresh_network_artifacts(  # pylint: disable=protected-access
                              experiment))

    def test_held_scope_stops_every_possible_start_and_retains_primary_failure(self):
        """Lost start replies and body errors cannot skip another endpoint's shutdown."""
        for failure in ('none', 'start', 'body', 'stop', 'body+stop'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                (base/'.continuum').mkdir(mode=0o700)
                launch = SimpleNamespace(config={
                    'infrastructure': {'base_path': directory}, 'qemu_netperf': True,
                    'qemu_replay': replay.prepare_inputs(self.settings(), ROOT),
                })
                specifications = [(1, spec()), (2, spec())]
                seen = []

                def command(vm_id, argv, timeout=30):
                    del timeout
                    action = argv[-2]
                    seen.append((vm_id, action))
                    if failure == 'start' and (vm_id, action) == (2, 'start'):
                        raise RuntimeError('lost start response')
                    if failure in ('stop', 'body+stop') and (vm_id, action) == (2, 'stop'):
                        raise RuntimeError('lost stop response')
                    context = guest_replay.Replay(json.loads(argv[-1]))
                    result = {'invocation_id': context.invocation_id,
                              'spec_sha256': context.digest,
                              'status': 'stopped' if action == 'stop' else 'ready'}
                    return json.dumps({'status': 'ok', 'result': result})

                expected = (self.assertRaisesRegex(RuntimeError, 'lost|body')
                            if failure != 'none' else nullcontext())
                with (
                    patch.object(replay, '_specifications', return_value=specifications),
                    patch.object(replay, '_upload'),
                    patch.object(replay, '_measure') as measure,
                    patch.object(replay, '_command', return_value=command), expected,
                ):
                    binding = GuestBinding(1, 'local', 'alice', 'endpoint0_alice',
                                           spec()['invocation_id'], '172.20.1.8',
                                           base/'endpoint.qcow2', base/'endpoint.iso')
                    deployment = SimpleNamespace(bindings=(binding,), allocations=(
                        GuestAllocation(1, 'local', 'endpoint0_alice', '172.20.1.8'),
                        GuestAllocation(2, 'local', 'endpoint1_alice', '172.20.1.9'),
                    ))
                    with replay.session(launch, deployment):
                        if failure in ('body', 'body+stop'):
                            raise RuntimeError('body failed')
                self.assertEqual([row for row in seen if row[1] == 'stop'],
                                 [(2, 'stop'), (1, 'stop')])
                if failure != 'start':
                    measure.assert_called_once()
                    self.assertEqual(measure.call_args.kwargs['listener_addresses'],
                                     {1: guest_replay.OUTER, 2: guest_replay.OUTER})
                result = json.loads((base/'.continuum/replay_validation.json').read_bytes())
                self.assertEqual(result['bindings'][0]['overlay_path'], str(base/'endpoint.qcow2'))
                self.assertEqual(result['cleanup'],
                                 'failed' if failure in ('stop', 'body+stop') else 'verified')
                self.assertEqual(result['status'], 'complete' if failure == 'none' else 'failed')
                if failure in ('body', 'body+stop'):
                    self.assertEqual(result['failure'], 'RuntimeError: body failed')
