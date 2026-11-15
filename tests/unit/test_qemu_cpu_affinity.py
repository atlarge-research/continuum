"""Exercise admitted workload pins and native effective affinity without host effects."""

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from input.configuration.resolved_experiment import freeze
from infrastructure.qemu import generate, qemu
from modules.infrastructure.qemu import cpu_affinity, runtime
from modules.infrastructure.qemu.placement import HostCapacity
from tests.unit import test_qemu_runtime as fixture


def planned(root):
    experiment = fixture._experiment(root)
    options = {**experiment.provider.config, 'cpu_pin': True,
               'external_physical_machines': ['alice@worker'],
               'placement': {'1': 'local', '2': 'alice@worker'}}
    experiment = replace(experiment, provider=replace(experiment.provider, config=freeze(options)))
    return experiment, runtime.plan(
        experiment, (HostCapacity('local', (2, 4)), HostCapacity('alice@worker', (1, 3, 5))),
        repo_root=Path(__file__).resolve().parents[2], username='alice',
        owner_admissions=(runtime.OwnerAdmission('alice@worker', 1004, 'b' * 32,
                                                Path('/actual/root'), 64055),))


class QemuCpuAffinityTests(unittest.TestCase):
    def native_fixture(self, root):
        _experiment, launch = planned(root)
        Path(launch.config['tmp_dir']).parent.mkdir(mode=0o700)
        launch.config['_qemu_guard_check'] = Mock()
        domains = tuple(qemu.BoundDomain(
            guest.placement.owner_id, f'00000000-0000-0000-0000-{index:012d}',
            guest.name, ('/owned/disk', '/owned/seed'))
            for index, guest in enumerate(launch.guests, 1))
        outputs = {}
        for guest, domain in zip(launch.guests, domains):
            outputs[domain.uuid] = ''.join(
                f'VCPU: {index}\nCPU: {cpu}\nState: running\nCPU time: 0.1s\n'
                f'CPU Affinity: {"-" * cpu}y{"-" * (7 - cpu)}\n\n'
                for index, cpu in enumerate(guest.placement.cpu_pins))
        for owner in launch.owners:
            owner.process_on_owner = Mock(side_effect=lambda _config, argv, **_kwargs:
                                           [(outputs[argv[-1]].splitlines(), [])])
        return launch, domains, outputs

    def test_public_pinned_plan_renders_exact_per_owner_vcpu_maps_and_quotas(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _experiment, launch = planned(root)
            self.assertEqual([guest.placement.cpu_pins for guest in launch.guests],
                             [(2, 4), (1, 3, 5)])
            Path(launch.config['tmp_dir']).mkdir(parents=True)
            Path(launch.config['ssh_key']).parent.mkdir(parents=True)
            Path(launch.config['ssh_key'] + '.pub').write_text('ssh-rsa fixture')
            generate.start(launch.config, launch.owners, guests=launch.guests,
                           bridge_gateway=('br0', '192.168.100.1'))
            for guest in launch.guests:
                xml = ElementTree.parse(Path(launch.config['tmp_dir']) /
                                        ('domain_' + guest.name + '.xml'))
                self.assertEqual([(int(pin.get('vcpu')), int(pin.get('cpuset')))
                                  for pin in xml.findall('./cputune/vcpupin')],
                                 list(enumerate(guest.placement.cpu_pins)))
                self.assertEqual(xml.findtext('./cputune/quota'),
                                 str(int(100000 * guest.placement.resource.spec.cpu_quota)))
            for owner in launch.owners:
                for name in owner.base_names:
                    xml = ElementTree.parse(Path(launch.config['tmp_dir']) /
                                            ('domain_' + name + '.xml'))
                    self.assertEqual(xml.findall('./cputune/vcpupin'), [])

    def test_pinned_capacity_refusal_never_reaches_workspace_or_guest_effects(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'uncreated'
            experiment, _launch = planned(root)
            with patch.object(runtime, '_create_workspace') as create, \
                 self.assertRaisesRegex(ValueError, 'available CPU IDs'):
                runtime.plan(experiment, (HostCapacity('local', (2,)),
                    HostCapacity('alice@worker', (1, 3, 5))),
                    repo_root=Path(__file__).resolve().parents[2], username='alice')
            create.assert_not_called()
            self.assertFalse(root.exists())

    def test_actual_native_masks_are_guarded_bracketed_and_preserved_across_checks(self):
        with tempfile.TemporaryDirectory() as temporary:
            launch, domains, _outputs = self.native_fixture(Path(temporary))
            with patch.object(qemu, 'verify_bound_domains') as verify:
                cpu_affinity.observe(launch, domains)
                cpu_affinity.observe(launch, domains)
            self.assertEqual(verify.call_count, 8)
            rows = [json.loads(row) for row in (Path(launch.config['tmp_dir']).parent /
                    'cpu_affinity.jsonl').read_text().splitlines()]
            self.assertEqual([row['status'] for row in rows], ['verified', 'verified'])
            self.assertEqual([query['uuid'] for query in rows[0]['queries']],
                             [domain.uuid for domain in domains])
            for query in rows[0]['queries']:
                self.assertEqual(query['argv'][:2], ['env', 'LC_ALL=C'])
                self.assertIn('CPU Affinity:', query['stdout'])
                self.assertEqual(query['stderr'], '')
            self.assertGreater(launch.config['_qemu_guard_check'].call_count, 4)

    def test_wrong_native_mask_or_retained_binding_drift_preserves_failure(self):
        for reason in ('wrong-mask', 'binding-drift', 'missing-vcpu', 'lost-guard', 'query-error'):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temporary:
                launch, domains, outputs = self.native_fixture(Path(temporary))
                if reason == 'wrong-mask':
                    outputs[domains[0].uuid] = outputs[domains[0].uuid].replace('--y-----', 'yyy-----')
                elif reason == 'missing-vcpu':
                    outputs[domains[0].uuid] = outputs[domains[0].uuid].split('\n\n')[0]
                elif reason == 'lost-guard':
                    launch.config['_qemu_guard_check'].side_effect = RuntimeError('guard lost')
                elif reason == 'query-error':
                    launch.owners[0].process_on_owner.side_effect = None
                    launch.owners[0].process_on_owner.return_value = [([], ['native error'])]
                with patch.object(qemu, 'verify_bound_domains') as verify:
                    if reason == 'binding-drift':
                        verify.side_effect = RuntimeError('retained identity changed')
                    with self.assertRaises((ValueError, RuntimeError)):
                        cpu_affinity.observe(launch, domains)
                row = json.loads((Path(launch.config['tmp_dir']).parent /
                                  'cpu_affinity.jsonl').read_text())
                self.assertEqual(row['status'], 'failed')
                self.assertTrue(row['error'])
                if reason in ('wrong-mask', 'missing-vcpu', 'query-error'):
                    self.assertTrue(row['queries'][0]['stdout'] or row['queries'][0]['stderr'])

    def test_native_parser_refuses_ambiguous_or_incomplete_output(self):
        good = 'VCPU: 0\nCPU Affinity: --y-\n'
        self.assertEqual(cpu_affinity.masks(good), {0: (2,)})
        for output in ('', 'CPU Affinity: y', good + good,
                       good + 'CPU Affinity: --y-', 'VCPU: 0\n',
                       'VCPU: 0\nCPU Affinity: ----',
                       'VCPU: 0\nCPU Affinity: 2', good + 'unframed data'):
            with self.subTest(output=output), self.assertRaises(ValueError):
                cpu_affinity.masks(output)

    def test_unpinned_runtime_issues_no_native_query_or_evidence_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            launch, domains, _outputs = self.native_fixture(Path(temporary))
            launch.config['infrastructure']['cpu_pin'] = False
            cpu_affinity.observe(launch, domains)
            for owner in launch.owners:
                owner.process_on_owner.assert_not_called()
            self.assertFalse((Path(launch.config['tmp_dir']).parent / 'cpu_affinity.jsonl').exists())

    def test_fresh_native_mismatch_cleans_all_owners_before_any_phase_or_on_final_drift(self):
        for failure in ('initial', 'final', None):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                launch, domains, outputs = self.native_fixture(Path(temporary))
                guard = Mock()
                launch.config['_qemu_guard_check'] = guard
                if failure == 'initial':
                    outputs[domains[0].uuid] = 'VCPU: 0\nCPU Affinity: yyyyyyyy\n'
                with (patch.object(runtime, '_record_owner_roots'),
                      patch.object(runtime, '_inspect_owners', return_value={
                          owner.name: frozenset() for owner in launch.owners}),
                      patch.object(runtime, '_owner_guards') as guards,
                      patch.object(runtime.ansible, 'admit_physical_python', return_value={}),
                      patch.object(runtime.host_transport, 'query'),
                      patch.object(runtime, '_create_workspace'),
                      patch.object(qemu, 'start'),
                      patch.object(runtime, '_bind_owners', return_value=(domains, ())),
                      patch.object(qemu, 'verify_bound_domains'),
                      patch.object(runtime, '_verify_guest_ssh') as ssh,
                      patch.object(qemu, 'destroy_bound_domains') as destroy,
                      patch.object(qemu, 'scrub_unattached_seeds')):
                    guards.return_value.__enter__.return_value = guard
                    def execute():
                        with runtime.deploy(launch, base_installer=Mock(),
                                            **fixture._deployment_options(launch)):
                            self.assertNotEqual(failure, 'initial')
                            if failure == 'final':
                                outputs[domains[0].uuid] = 'VCPU: 0\nCPU Affinity: yyyyyyyy\n'
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, 'affinity differs'):
                            execute()
                    else:
                        execute()
                    self.assertEqual(ssh.call_count, 0 if failure == 'initial' else 1)
                    self.assertEqual([call.args[2] for call in destroy.call_args_list],
                                     [(domains[0],), (domains[1],)])

    def test_retained_entry_and_exit_compare_native_masks_to_current_admitted_plan(self):
        for drift in (False, True):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                launch, domains, outputs = self.native_fixture(root)
                experiment, _ = planned(root)
                experiment = replace(experiment, run=replace(
                    experiment.run, targets=('software',), required_prior_phase='infrastructure'))
                state = SimpleNamespace(guests=tuple(SimpleNamespace(
                    owner_id=domain.owner_id, uuid=domain.uuid, name=domain.name,
                    overlay_path=domain.disks[0], cloud_init_path=domain.disks[1])
                    for domain in domains))
                finish = Mock()
                with (patch.object(runtime, '_plan_guests', return_value=launch),
                      patch.object(runtime, '_record_owner_roots'),
                      patch.object(runtime, '_owner_guards') as guards,
                      patch.object(runtime, '_inspect_workspace_root'),
                      patch.object(runtime.host_transport, 'query'),
                      patch.object(runtime, '_load_retained_state', return_value=state),
                      patch.object(runtime, '_verify_retained_ssh_files'),
                      patch.object(runtime, '_verify_guest_ssh'),
                      patch.object(qemu, 'verify_bound_domains')):
                    guards.return_value.__enter__.return_value = launch.config['_qemu_guard_check']
                    admission = runtime.OwnerAdmission('alice@worker', 1004, 'b' * 32,
                                                        Path('/actual/root'), 64055)
                    def execute():
                        with runtime.admit_retained(experiment, (), repo_root=root,
                            reserved_ips={guest.ip for guest in launch.guests},
                            on_verified_exit=finish, owner_admissions=(admission,)):
                            if drift:
                                outputs[domains[0].uuid] = 'VCPU: 0\nCPU Affinity: yyyyyyyy\n'
                    if drift:
                        with self.assertRaisesRegex(RuntimeError, 'affinity differs'):
                            execute()
                        finish.assert_not_called()
                    else:
                        execute()
                        finish.assert_called_once()
                rows = (Path(launch.config['tmp_dir']).parent /
                        'cpu_affinity.jsonl').read_text().splitlines()
                self.assertEqual([json.loads(row)['status'] for row in rows],
                                 ['verified', 'failed' if drift else 'verified'])
