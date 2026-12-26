"""Offline QEMU replay admission and held cleanup boundaries; no guest effects."""

# Native callbacks execute synchronously inside each subtest's patch scope.
# pylint: disable=cell-var-from-loop

from contextlib import contextmanager, nullcontext
from dataclasses import replace
import json
import base64
import gzip
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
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
from tests.unit.pilot_fixtures import successful_play
from tests.unit.test_replay_lifecycle import spec
from tests.unit import test_replay_evidence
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

    @staticmethod
    def _allocation(network):
        experiment = _experiment(Path('/private/replay-allocation'))
        cloud, other = experiment.infrastructure.resources
        return replace(experiment, infrastructure=replace(
            experiment.infrastructure, resources=(cloud, replace(other, tier='endpoint')),
            network=network))

    def test_custom_trace_bytes_are_verified_before_native_work(self):
        """Check each direction once per plan, including changes during a host probe."""
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory)/'trace'
            trace.write_bytes(b'0\n1\n')
            digest = 'sha256:'+guest_replay.hashlib.sha256(trace.read_bytes()).hexdigest()
            downlink = Path(directory)/'downlink'
            downlink.write_bytes(trace.read_bytes())
            pair = TracePair(TraceFile(str(trace), digest), TraceFile(str(downlink), digest))
            settings = replace(self.settings(), wireless_preset='custom_mahimahi', trace_pair=pair)
            experiment = self._allocation(settings)
            capacities = (HostCapacity('local', tuple(range(8))),)
            with patch.object(guest_replay, 'validate_trace',
                              wraps=guest_replay.validate_trace) as check:
                launch = runtime.plan(experiment, capacities, repo_root=ROOT, username='alice')
            self.assertCountEqual([c.args for c in check.call_args_list],
                                  [(str(trace), digest), (str(downlink), digest)])
            self.assertTrue(launch.config['qemu_replay']['custom'])

            def change_trace(*_args):
                downlink.write_bytes(b'0\n2\n')
                return capacities

            with patch.object(runtime, 'admit_hosts', side_effect=change_trace) as probe:
                with self.assertRaisesRegex(ValueError, 'trace bytes'):
                    runtime.prepare(experiment, repo_root=ROOT)
                probe.assert_called_once()
                probe.reset_mock()
                with self.assertRaisesRegex(ValueError, 'trace bytes'):
                    runtime.prepare(experiment, repo_root=ROOT)
                probe.assert_not_called()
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
        experiment = self._allocation(self.settings())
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

        def inspect_inventory(_playbook, path, *_args, **_kwargs):
            inventories.append(json.loads(path.read_bytes()))
            return successful_play()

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
                    'infrastructure': {'base_path': directory}, 'qemu_netperf': False,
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
                measure.assert_not_called()
                result = json.loads((base/'.continuum/replay_validation.json').read_bytes())
                self.assertEqual(result['bindings'][0]['overlay_path'], str(base/'endpoint.qcow2'))
                self.assertEqual(result['cleanup'],
                                 'failed' if failure in ('stop', 'body+stop') else 'verified')
                self.assertEqual(result['status'], 'complete' if failure == 'none' else 'failed')
                if failure in ('body', 'body+stop'):
                    self.assertEqual(result['failure'], 'RuntimeError: body failed')

    def test_finite_validation_stops_and_collects_before_ordinary_replay_and_measurement(self):
        """Unknown validation cleanup never authorizes the ordinary benchmark invocation."""
        # pylint: disable=protected-access
        for failure in (None, 'probe', 'management', 'observer', 'stop', 'collect', 'diagnostic'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                (base/'.continuum').mkdir(mode=0o700)
                launch = SimpleNamespace(config={
                    'infrastructure': {'base_path': directory}, 'qemu_netperf': True,
                    'qemu_replay': replay.prepare_inputs(self.settings(), ROOT),
                })
                specifications = [(1, spec()), (2, spec())]
                events = []

                def command(vm_id, argv, timeout=30):
                    del timeout
                    values = json.loads(argv[-1])
                    validation = values.get('validation', False)
                    action = argv[-2]
                    events.append((vm_id, action, validation))
                    if action == 'collect_diagnostic':
                        if failure == 'diagnostic':
                            raise RuntimeError('diagnostic collection broke')
                        raw = b'final raw bytes after validation failure\n'
                        files = {'uplink.log': {
                            'bytes': len(raw), 'sha256': replay.hashlib.sha256(raw).hexdigest(),
                            'gzip_base64': base64.b64encode(gzip.compress(raw)).decode()}}
                        return json.dumps({'status': 'ok', 'result': {
                            'invocation_id': values['invocation_id'],
                            'spec_sha256': guest_replay.Replay(values).digest,
                            'files': files, 'diagnostic_only': True,
                            'unavailable': {name: 'not produced before failure' for name in (
                                'downlink.log', 'physical.pcap', 'tun.pcap', 'physical.stderr',
                                'tun.stderr', 'observation.json')}}})
                    if failure == 'stop' and vm_id == 2 and action == 'stop' and validation:
                        raise RuntimeError('uncertain validation stop')
                    context = guest_replay.Replay(values)
                    return json.dumps({'status': 'ok', 'result': {
                        'invocation_id': context.invocation_id, 'spec_sha256': context.digest,
                        'status': 'stopped' if action == 'stop' else 'ready'}})

                def validate(_deployment, transport, vm_id, values, entry, **_kwargs):
                    if vm_id == 2 and failure in ('probe', 'management', 'observer', 'diagnostic'):
                        primary = 'probe' if failure == 'diagnostic' else failure
                        raise RuntimeError('failed validation '+primary)
                    entry['stop'] = replay._invoke(transport, vm_id, 'stop', values)
                    entry['cleanup'] = 'verified'
                    events.append((vm_id, 'collect', True))
                    if vm_id == 2 and failure == 'collect':
                        raise RuntimeError('failed validation collection')
                    entry['raw_files'] = {}

                deployment = SimpleNamespace(bindings=(), allocations=(
                    GuestAllocation(1, 'local', 'endpoint0_alice', '172.20.1.8'),
                    GuestAllocation(2, 'local', 'endpoint1_alice', '172.20.1.9')))
                expected = (self.assertRaisesRegex(RuntimeError, 'validation')
                            if failure else nullcontext())
                with (patch.object(replay, '_specifications', return_value=specifications),
                      patch.object(replay, '_upload'),
                      patch.object(replay, '_finite_validation', side_effect=validate),
                      patch.object(replay, '_measure', side_effect=lambda *_args, **_kwargs:
                                   events.append((0, 'measure', False))) as measure,
                      patch.object(replay, '_command', return_value=command), expected):
                    with replay.session(launch, deployment):
                        events.append((0, 'body', False))
                ordinary = [row for row in events if row[1] == 'start' and not row[2]]
                if failure:
                    self.assertEqual(ordinary, [])
                    measure.assert_not_called()
                else:
                    self.assertLess(events.index((2, 'collect', True)),
                                    events.index((1, 'start', False)))
                    self.assertLess(events.index((2, 'start', False)),
                                    events.index((0, 'measure', False)))
                    measure.assert_called_once()
                    self.assertEqual(measure.call_args.kwargs['listener_addresses'],
                                     {1: guest_replay.OUTER, 2: guest_replay.OUTER})
                result = json.loads((base/'.continuum/replay_validation.json').read_bytes())
                self.assertEqual(result['cleanup'], 'failed' if failure == 'stop' else 'verified')
                if failure and failure != 'stop':
                    diagnostic = result['finite_validation'][1]['diagnostic_collection']
                    if failure == 'diagnostic':
                        self.assertEqual(result['failure'], 'RuntimeError: failed validation probe')
                        self.assertEqual(diagnostic['status'], 'unavailable')
                        self.assertIn('diagnostic collection broke',
                                      result['secondary_failures'][0])
                        captured = getattr(expected, 'exception', None)
                        self.assertTrue(any('diagnostic collection broke' in note
                                            for note in getattr(captured, '__notes__', ())))
                    else:
                        self.assertEqual(diagnostic['status'], 'diagnostic_only')
                        row = diagnostic['raw_files']['uplink.log']
                        self.assertEqual(gzip.decompress(base64.b64decode(row['gzip_base64'])),
                                         b'final raw bytes after validation failure\n')
                        self.assertNotIn('proof', result['finite_validation'][1])

    def test_each_finite_validation_failure_closes_observer_and_never_collects_before_stop(self):
        """Use actual proof orchestration with finite native transport responses replaced."""
        # pylint: disable=protected-access
        for failure in (None, 'settle', 'budget', 'probe', 'quiet', 'management', 'observer',
                        'stop', 'collect', 'proof'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                values = {**spec(), 'validation': True}
                values['targets'] = values['targets'][:1]
                context = guest_replay.Replay(values)
                raw, original, _exchanges, management, before, after = (
                    test_replay_evidence.fixture())
                line = (' -A FORWARD -s {source}/32 -d {destination}/32 '
                        '-i {incoming} -o {outgoing} '
                        '-m comment --comment '+context.comment+' -j ACCEPT\n')
                def counters(count, length):
                    return ''.join(f'[{count}:{length}]'+line.format(
                        source=source, destination=destination,
                        incoming=incoming, outgoing=outgoing)
                        for source, destination, incoming, outgoing in (
                            ('10.0.0.2', '172.20.1.10', 'tun7', 'enp7s0'),
                            ('172.20.1.10', '10.0.0.2', 'enp7s0', 'tun7')))
                queues = {'uplink': {'arrivals': 2, 'departures': 2},
                          'downlink': {'arrivals': 2, 'departures': 2}}
                start = {**original['proof_start'], 'raw': counters(0, 0), 'queues': {
                    'uplink': {'arrivals': 0, 'departures': 0},
                    'downlink': {'arrivals': 0, 'departures': 0}}}
                before = {**before, 'raw': counters(2, 219), 'queues': queues}
                after = {**after, 'raw': counters(2, 219), 'queues': queues}
                raw['observation.json'] = json.dumps({
                    'tun': 'tun7', 'before': {'raw': counters(0, 0), 'end_ms': 1000000},
                    'after': {'raw': counters(2, 219), 'start_ms': 1000075},
                    'queue_framing': original['queue_framing'],
                    'physical_interface': original['physical_interface']}).encode()
                payload = (b'continuum replay management bypass\n' * 32)[:512]
                management.update(payload_base64=base64.b64encode(payload).decode(),
                                  bytes=len(payload),
                                  sha256=replay.hashlib.sha256(payload).hexdigest())
                if failure == 'management':
                    management['sha256'] = '0' * 64
                if failure == 'quiet':
                    before = {**before, 'queues': {'uplink': {'arrivals': 3, 'departures': 2}}}
                observer = Mock()
                observer.deadline = time.monotonic() + (0 if failure == 'budget' else 60)
                if failure == 'observer':
                    observer.close.side_effect = RuntimeError('observer failure')
                def command(_vm_id, argv, **_kwargs):
                    if argv[0] == 'ping' and failure == 'probe':
                        raise RuntimeError('probe failure')
                    return json.dumps(management) if argv[0] == '/usr/bin/python3' else ''
                deployment = SimpleNamespace(allocations=(
                    GuestAllocation(1, 'local', 'endpoint0_alice', '172.20.1.8'),
                    GuestAllocation(2, 'local', 'cloud0_alice', '172.20.1.10')))
                entry = {'cleanup': 'unverified', 'observer_ready': {'tun': 'tun7'}}
                expected = (self.assertRaises((RuntimeError, ValueError, TimeoutError))
                            if failure else nullcontext())
                with (expected, patch.object(replay, '_Observer', return_value=observer),
                      patch.object(replay, '_settle', return_value=start,
                                   side_effect=TimeoutError('settle budget')
                                   if failure == 'settle' else None),
                      patch.object(replay, '_snapshot', side_effect=[before, before, after]),
                      patch.object(replay.time, 'sleep'),
                      patch.object(replay, 'uuid4', side_effect=[SimpleNamespace(hex='12'*16),
                                                                SimpleNamespace(hex='34'*16)]),
                      patch.object(replay, '_invoke', side_effect=RuntimeError('stop failure')
                                   if failure == 'stop' else None) as stop,
                      patch.object(replay, '_collect_validation', return_value=(raw, {}, {}),
                                   side_effect=RuntimeError('collect failure')
                                   if failure == 'collect' else None) as collect,
                      patch.object(replay.replay_evidence, 'prove',
                                   side_effect=ValueError('proof failure') if failure == 'proof'
                                   else replay.replay_evidence.prove) as prove):
                    replay._finite_validation(deployment, command, 1, values, entry,
                                              report={'commands': []},
                                              path=root/'replay_validation.json')
                observer.close.assert_called_once()
                if not failure:
                    self.assertEqual(prove.call_args.kwargs['targets'],
                                     tuple(replay.guest_replay.Replay(values).targets))
                    self.assertEqual(entry['proof']['physical_scope'], {
                        'policy': 'selected-routes-v1', 'targets': ['172.20.1.10']})
                if failure in ('settle', 'budget', 'probe', 'quiet', 'management', 'observer'):
                    stop.assert_not_called()
                    collect.assert_not_called()
                elif failure == 'stop':
                    collect.assert_not_called()
                else:
                    stop.assert_called_once()
                    collect.assert_called_once()

    def test_settle_uses_continuous_drained_queue_and_owned_counter_stability(self):
        """Startup activity resets settling; no traffic is discarded to manufacture quiet."""
        # pylint: disable=protected-access
        for mode, deadline in (('startup', 50), ('noisy', 50), ('short', 9)):
            clock = [0.0]
            context = SimpleNamespace(comment='owned', targets=['192.168.190.2'],
                                      interface='ens2')
            def snapshot(*_args, **_kwargs):
                count = int(clock[0]) if mode == 'noisy' else min(3, int(clock[0]))
                return {'raw': str(count), 'queues': {
                    'uplink': {'arrivals': count, 'departures': count},
                    'downlink': {'arrivals': count, 'departures': count}},
                    'start_ms': 1000000 + clock[0] * 1000,
                    'end_ms': 1000001 + clock[0] * 1000}
            def advance(seconds):
                clock[0] += seconds
            with (self.subTest(mode=mode),
                  patch.object(replay.time, 'monotonic', side_effect=lambda: clock[0]),
                  patch.object(replay.time, 'sleep', side_effect=advance),
                  patch.object(replay, '_snapshot', side_effect=snapshot),
                  patch.object(replay.replay_evidence, 'counters',
                               side_effect=lambda raw, *_args: {'owned': (int(raw), 0)})):
                if mode == 'startup':
                    result = replay._settle(Mock(), 2, context, 'tun7', deadline)
                    self.assertEqual(clock[0], 13)
                    self.assertEqual(result['queues']['uplink']['arrivals'], 3)
                else:
                    with self.assertRaises(TimeoutError):
                        replay._settle(Mock(), 2, context, 'tun7', deadline)
                    self.assertLessEqual(clock[0], min(30, deadline))

    def test_finalized_collection_is_bounded_hashed_private_and_portable_in_report(self):
        """Existing report-only snapshots retain the compressed bytes as well as local file refs."""
        # pylint: disable=protected-access
        files = {name: ('native '+name).encode() for name in (
            'uplink.log', 'downlink.log', 'physical.pcap', 'tun.pcap',
            'physical.stderr', 'tun.stderr', 'observation.json')}
        rows = {name: {'bytes': len(raw), 'sha256': replay.hashlib.sha256(raw).hexdigest(),
                       'gzip_base64': base64.b64encode(gzip.compress(raw)).decode()}
                for name, raw in files.items()}
        for failure in (None, 'sha256', 'missing', 'oversized'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                copied = json.loads(json.dumps(rows))
                if failure == 'sha256':
                    copied['uplink.log']['sha256'] = '0' * 64
                elif failure == 'missing':
                    del copied['uplink.log']
                elif failure == 'oversized':
                    copied['uplink.log'] = {'bytes': replay.replay_evidence.CAP,
                        'sha256': 'a' * 64, 'gzip_base64': base64.b64encode(gzip.compress(
                            b'a' * replay.replay_evidence.CAP)).decode()}
                report = {'commands': [{'stdout': ['large transport response']}],
                          'finite_validation': []}
                destination = Path(directory)/'evidence'/'validation'
                expected = self.assertRaises(ValueError) if failure else nullcontext()
                with (patch.object(replay, '_invoke', return_value={'result': {'files': copied}}),
                      expected):
                    decoded, references, unavailable = replay._collect_validation(
                        Mock(), 1, spec(), destination, report)
                    self.assertEqual(decoded, files)
                    self.assertEqual(unavailable, {})
                    portable = json.loads(json.dumps(references))
                    for name, row in portable.items():
                        self.assertEqual(gzip.decompress(base64.b64decode(row['gzip_base64'])),
                                         files[name])
                        self.assertEqual(Path(row['path']).stat().st_mode & 0o777, 0o600)
                    self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(destination.parent.stat().st_mode & 0o777, 0o700)
                self.assertNotEqual(report['commands'][-1]['stdout'], ['large transport response'])

    def test_diagnostic_collection_preserves_exact_file_cap_as_diagnostic_only(self):
        """A file-limit failure retains the whole closed file, without qualifying its contents."""
        # pylint: disable=protected-access
        raw = b'a' * replay.replay_evidence.CAP
        result = {'diagnostic_only': True, 'files': {'uplink.log': {
            'bytes': len(raw), 'sha256': replay.hashlib.sha256(raw).hexdigest(),
            'gzip_base64': base64.b64encode(gzip.compress(raw)).decode()}},
            'unavailable': {name: 'not produced' for name in (
                'downlink.log', 'physical.pcap', 'tun.pcap', 'physical.stderr',
                'tun.stderr', 'observation.json')}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(replay, '_invoke', return_value={'result': result}):
            decoded, references, unavailable = replay._collect_validation(
                Mock(), 1, {**spec(), 'validation': True}, Path(directory)/'evidence'/'diagnostic',
                {'commands': []}, diagnostic=True)
        self.assertEqual(decoded['uplink.log'], raw)
        self.assertEqual(references['uplink.log']['bytes'], len(raw))
        self.assertIn('observation.json', unavailable)

    def test_collection_acknowledgements_are_bound_to_the_exact_owned_invocation(self):
        """A foreign complete or partial collection cannot replace this invocation's bytes."""
        # pylint: disable=protected-access
        values = {**spec(), 'validation': True}
        for action in ('collect', 'collect_diagnostic'):
            command = Mock(return_value=json.dumps({'status': 'ok', 'result': {
                'invocation_id': values['invocation_id'], 'spec_sha256': '0' * 64}}))
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, 'invocation'):
                replay._invoke(command, 1, action, values)
