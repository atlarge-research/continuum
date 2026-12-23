"""Offline contracts for the exact seven-VM retained Knative release case."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

from infrastructure.pinned_image_registry import PreparedImageBatch
from input.configuration import yaml_io
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from modules import pilot_execution as pilot
from modules.infrastructure.qemu import runtime as qemu
from modules.infrastructure.qemu.placement import HostCapacity
from modules.infrastructure.qemu.deployment_state import (
    GuestAllocation, GuestBinding, OwnerWorkspace, load_resume_state,
)
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from modules.software.phase_execution import retained_runtimes

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT/'configs/experiments/ops-serverless-retained-knative-seed.yaml'
BENCHMARK = ROOT/'configs/experiments/ops-serverless-retained-knative.yaml'
PROFILE = ROOT/'configs/profiles/software/k8s-knative135.yaml'
WORKER = 'operator@worker.invalid'


def operator_cases(root):
    """Use inert private locators and documentation addresses, never physical admission."""
    base = root/'workspace'
    base.mkdir(mode=0o700)
    home = root/'operator-home'
    environment = {'kind': 'ContinuumEnvironment', 'schema_version': 1,
        'provider': {'name': 'qemu', 'config': {
            'base_path': str(base), 'cpu_pin': True, 'delete_on_exit': False,
            'guest_release': '22.04', 'external_physical_machines': [WORKER],
            'placement': {str(i): 'local' if i <= 4 else WORKER for i in range(1, 8)},
            'ip': {'prefix': '192.0', 'middle': 2, 'middle_base': 3}, 'netperf': False,
            'tools': {key: str(root/key) for key in ('regctl', 'flannel_manifest',
                                                   'guest_python_bundle',
                                                   'guest_python_manifest')}}}}
    profile = home/'.continuum/configs/profiles/environment/ops-serverless-retained-env.yaml'
    profile.parent.mkdir(parents=True)
    profile.write_text(yaml.safe_dump(environment))
    copies = []
    for original in (SEED, BENCHMARK):
        document = yaml.safe_load(original.read_bytes())
        pins = document.get('benchmark', {}).get('config', {}).get('image_pins', {})
        for role, pin in pins.items():
            pin['source_ref'] = 'oci-archive:'+str(root/(role+'.oci.tar'))+'@'+ \
                pin['source_ref'].partition('@')[2]
        copy = root/original.name
        copy.write_text(yaml.safe_dump(document))
        copies.append(copy)
    return home, tuple(copies)


def resolved(root):
    home, copies = operator_cases(root)
    with patch.object(yaml_io.Path, 'home', return_value=home):
        locks = tuple(prepare_lock(resolve_experiment(path)) for path in copies)
    return copies, locks


def launch_plan(lock):
    recipes = pilot._base_recipes(lock.experiment, lock, repo_root=ROOT)
    return qemu.plan(lock.experiment, (HostCapacity('local', tuple(range(20))),
        HostCapacity(WORKER, tuple(range(6)))), repo_root=ROOT,
        username='operator', base_recipes=recipes)


def deployment_fixture(lock, plan):
    """Typed inert bindings exercise metadata contracts, never claim live identity."""
    base = Path(lock.experiment.provider.config['base_path'])
    images = base/'.continuum/images'
    images.mkdir(parents=True)
    owners = tuple(OwnerWorkspace(owner, 'operator', base) for owner in ('local', WORKER))
    guests = tuple(GuestBinding(row.placement.resource.vm_id, row.placement.owner_id,
        'operator', row.name, str(UUID(int=row.placement.resource.vm_id+100)), row.ip,
        images/(row.name+'.qcow2'), images/('user_data_'+row.name+'.img')) for row in plan.guests)
    known = base/'.continuum/known_hosts'
    write_private_receipt(known, b'inert unit fixture public trust\n', 'fixture')
    return qemu.Deployment(owners, tuple(GuestAllocation(row.vm_id, row.owner_id, row.name, row.ip)
        for row in guests), guests, (), base/'.continuum/key', known, guest_release='22.04')


def produce_inert_software_leg(lock, plan, deployment):
    """Run the actual fresh coordinator/receipt writer with only physical effects replaced."""
    base = Path(lock.experiment.provider.config['base_path'])
    evidence = base.with_name('results')
    evidence.mkdir(mode=0o700)
    admission = SimpleNamespace(base_path=base, evidence_root=evidence, uid=os.geteuid(),
        registry_port=5000, registry_namespace=None, regctl=base/'regctl',
        base_recipes=pilot._base_recipes(lock.experiment, lock, repo_root=ROOT),
        guest_python_bundle=base/'guest.tar.gz',
        guest_python_manifest=base/'guest.json', flannel_manifest=base/'flannel.yaml',
        max_declared_blob_bytes=8*1024**3, reserved_ips=tuple(sorted(plan.addresses)),
        bridge='fixture', gateway='192.0.2.1', libvirt_uid=64055, local_host=None,
        physical_hosts=(qemu.OwnerAdmission(WORKER, 1004, 'a'*32, base, 64055),))
    declarations = tuple(image for phase in lock.plan.phases
                         if phase.phase in lock.plan.targets for image in phase.images)
    batch = PreparedImageBatch(declarations, 'missing', {})
    @contextmanager
    def deployed(*_args, **_kwargs):
        yield deployment
    @contextmanager
    def owned(*_args, **_kwargs):
        yield SimpleNamespace(assert_live=lambda: None)
    replacements = {
        '_invocation': Mock(return_value=admission), '_validate_host': Mock(),
        '_record_invocation': Mock(), '_read_flannel': Mock(return_value=b'inert fixture'),
        '_base_installer': Mock(), '_workload_python': Mock(return_value={}),
        '_software_python': Mock(return_value={}), 'execute_software': Mock(),
        'AnsibleRunner': Mock(), 'RegctlTransport': Mock(side_effect=lambda _path: ExitStack()),
        'preflight_pinned_images': Mock(return_value=batch),
        'require_cold_blob_budget': Mock(), 'preflight_owned_registry': Mock(),
        'stage_pinned_images': Mock(return_value=()), 'owned_registry': owned,
        'registry_forwards': owned,
    }
    with ExitStack() as stack:
        for name, replacement in replacements.items():
            stack.enter_context(patch.object(pilot, name, replacement))
        stack.enter_context(patch.object(pilot.python_bootstrap, 'prepare_bundle',
                                        return_value=object()))
        stack.enter_context(patch.object(pilot.qemu_runtime, 'prepare', return_value=plan))
        stack.enter_context(patch.object(pilot.qemu_runtime, 'deploy', side_effect=deployed))
        result = pilot._run_fresh_phase_experiment(lock.experiment, lock, admission,
            repo_root=ROOT, attest_sshd=lambda *_args: (), run_id=UUID(int=200))
    return admission, batch, result


class OpsServerlessRetainedTests(unittest.TestCase):
    def test_current_platform_pins_and_private_workload_inputs_remain_explicit(self):
        with tempfile.TemporaryDirectory() as temporary:
            _paths, (seed, bench) = resolved(Path(temporary))
            runtimes = load_software_runtimes(seed.experiment, seed.plan, repo_root=ROOT)
            self.assertEqual(len(runtimes), 3)
            metadata = json.loads((ROOT/'modules/software/knative/source_manifest.json')
                                  .read_bytes())
            serving, = (module for module in seed.experiment.software
                        if module.descriptor.name == 'knative')
            self.assertEqual(dict(serving.config['image_pins']), metadata['image_metadata']['pins'])
            self.assertEqual((metadata['serving_version'], metadata['kourier_version']),
                             ('1.24.0', '1.24.0'))
            kube, = (module for module in seed.experiment.software
                     if module.descriptor.name == 'kubernetes')
            self.assertEqual(kube.config['kube_version'], 'v1.35.0')
            self.assertEqual(kube.config['flannel_manifest_sha256'],
                             '8ed2000245afcb87a85419059bace600f184a89acf48700fb7efb460bf58193c')
            self.assertEqual(len(seed.plan.phases[1].images), 16)
            self.assertEqual({image.role: image.target_vm_ids
                              for image in bench.plan.phases[2].images},
                             {'function': (1, 2, 3), 'publisher': (4, 5, 6, 7)})
            self.assertEqual(bench.experiment.benchmark.config['image_pins']['function']
                ['source_ref'].partition('@')[2],
                'sha256:81338afaf8c749a006f07cf525db45e2613af0a897e3c3cc429c721d522ceb9c')
            self.assertEqual(bench.experiment.benchmark.config['image_pins']['publisher']
                ['source_ref'].partition('@')[2],
                'sha256:ce7c90e00367203c653f8ef05f9345b67f0bfe017852d86a38024d3f7f8a40cc')
            self.assertEqual(bench.experiment.benchmark.config['image_pins']['function']
                ['config_digest'],
                'sha256:2484ccabc3da6443b51dd5197080d6e2886835d839827ac9f803e323f8d99c83')
            self.assertEqual(bench.experiment.benchmark.config['image_pins']['publisher']
                ['config_digest'],
                'sha256:63096830f26700821999af80e37a54217d4c0c12521e3fecd8a47d19ab3d7249')
            # Missing actual tools still fail before effects; planning is lexical.
            with self.assertRaises((FileNotFoundError, ValueError)):
                pilot.consumed_tools(seed.experiment, seed)

    def test_missing_private_environment_and_wrong_cohort_do_not_fall_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(yaml_io.Path, 'home', return_value=root), \
                    self.assertRaises(FileNotFoundError):
                resolve_experiment(SEED)
            _paths, (seed, bench) = resolved(root)
            changed = replace(bench.experiment, provider=replace(bench.experiment.provider,
                config={**bench.experiment.provider.config, 'placement': {'1': 'local'}}))
            with self.assertRaises(ValueError):
                launch_plan(prepare_lock(changed))
            modules = tuple(replace(module, config={**module.config, 'kube_version': 'v1.27.0'})
                if module.descriptor.name == 'kubernetes' else module
                for module in seed.experiment.software)
            changed = replace(seed.experiment, software=modules)
            with self.assertRaises(ValueError):
                load_software_runtimes(changed, prepare_lock(changed).plan, repo_root=ROOT)

    def test_actual_phase_dispatch_stops_at_the_existing_physical_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, paths = operator_cases(root)
            for index, source in enumerate(paths):
                with patch.object(yaml_io.Path, 'home', return_value=home), \
                        patch.object(pilot, 'prepare_invocation', return_value=object()), \
                        patch.object(pilot, '_invocation',
                                     side_effect=RuntimeError('inert boundary')), \
                        patch.object(pilot, '_run_fresh_phase_experiment',
                                     wraps=pilot._run_fresh_phase_experiment) as fresh, \
                        patch.object(pilot, '_run_retained_benchmark',
                                     wraps=pilot._run_retained_benchmark) as retained, \
                        self.assertRaisesRegex(RuntimeError, 'inert boundary'):
                    pilot.run_pilot(source, repo_root=ROOT, attest_sshd=lambda *_args: ())
                self.assertEqual((fresh.call_count, retained.call_count), (1, 0) if index == 0
                                 else (0, 1))

    def test_two_real_cases_resolve_dispatch_and_preserve_exact_intent(self):
        with tempfile.TemporaryDirectory() as temporary:
            _paths, (seed, bench) = resolved(Path(temporary))
            self.assertEqual(seed.experiment.run.targets, ('infrastructure', 'software'))
            self.assertEqual(bench.experiment.run.targets, ('benchmark',))
            self.assertEqual(bench.experiment.run.required_prior_phase, 'software')
            self.assertEqual(seed.resume_fingerprint, bench.resume_fingerprint)
            self.assertEqual(seed.experiment.provider, bench.experiment.provider)
            self.assertEqual(seed.experiment.infrastructure, bench.experiment.infrastructure)
            self.assertEqual(seed.experiment.software, bench.experiment.software)
            self.assertIsNone(seed.experiment.benchmark)
            self.assertIsNotNone(bench.experiment.benchmark)
            self.assertFalse(seed.experiment.provider.config['delete_on_exit'])
            self.assertEqual(load_benchmark_runtime(bench, repo_root=ROOT).procedure_id,
                             'knative_image_classification')
            self.assertEqual(len(retained_runtimes(bench.experiment, bench.plan,
                                                 repo_root=ROOT)), 3)
            options = bench.experiment.benchmark.config
            self.assertEqual((options['min_scale'], options['max_scale'],
                              options['timeout_seconds']),
                             (1, 1, 900))
            self.assertEqual((options['count'], options['frequency_hz'], options['threads']),
                             (150, 5, 1))
            self.assertTrue(all(options[key] == 1 for key in (
                'application_worker_cpu', 'application_worker_memory',
                'application_endpoint_cpu', 'application_endpoint_memory')))
            resources = bench.experiment.infrastructure.resources
            self.assertEqual((sum(vm.spec.cores for vm in resources),
                              sum(vm.spec.memory_gb for vm in resources)), (26, 20))
            self.assertEqual([vm.vm_id for vm in resources if vm.tier == 'endpoint'], [4, 5, 6, 7])
            self.assertEqual([vm.vm_id for vm in resources if vm.tags.get('role') == 'worker'],
                             [2, 3])
            self.assertTrue(all((vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota) ==
                ((6, 4, 1.0) if vm.tier == 'cloud' else (2, 2, .5)) for vm in resources))
            self.assertEqual(options['count']*len([vm for vm in resources
                                                   if vm.tier == 'endpoint']), 600)
            self.assertFalse(bench.experiment.infrastructure.network.emulation)
            self.assertFalse(bench.experiment.provider.config['netperf'])

    def test_pure_plan_preserves_placement_and_retained_workload_bindings(self):
        with tempfile.TemporaryDirectory() as temporary:
            _paths, (seed, bench) = resolved(Path(temporary))
            plan = launch_plan(seed)
            expected = {i: 'local' if i <= 4 else WORKER for i in range(1, 8)}
            self.assertEqual({guest.placement.resource.vm_id: guest.placement.owner_id
                              for guest in plan.guests}, expected)
            self.assertEqual(len(plan.guests), 7)
            deployment = deployment_fixture(seed, plan)
            admission, images, result = produce_inert_software_leg(seed, plan, deployment)
            self.assertEqual(result.phase_completed, 'software')
            self.assertEqual(result.guests, 'intentionally-retained')
            state = load_resume_state(bench.experiment, bench,
                                       deployment.owners, deployment.allocations)
            consumer = admission.evidence_root/UUID(int=201).hex
            consumer.mkdir(mode=0o700)
            path = result.directory/'phase_leg.json'
            receipt = json.loads(path.read_bytes())
            failed = admission.evidence_root/UUID(int=202).hex
            failed.mkdir(mode=0o700)
            write_private_receipt(failed/'experiment_lock.json', seed.serialized, 'prior lock')
            write_private_receipt(failed/'phase_leg.json', canonical_json({
                **receipt, 'run_id': str(UUID(hex=failed.name)),
                'primary_failure_type': 'RuntimeError',
            })+b'\n', 'failed prior attempt without a snapshot')

            prior = pilot._admit_prior_software(bench.experiment, seed, state,
                                                admission, consumer, images=images)
            self.assertEqual(prior.prior.serialized, seed.serialized)
            self.assertEqual(prior.state.guests, deployment.bindings)
            self.assertEqual(len(prior.state.guests), 7)
            self.assertEqual((consumer/'retained/software_leg.json').read_bytes(),
                             (result.directory/'phase_leg.json').read_bytes())
            write_private_receipt(path, canonical_json({**receipt, 'unexpected': 1})+b'\n',
                                  'inert extra field')
            self.assertEqual(pilot.read_fresh_phase_result(
                result.directory, seed, run_id=result.run_id)['unexpected'], 1)
            with self.assertRaisesRegex(ValueError, 'predecessor evidence'):
                pilot._admit_prior_software(bench.experiment, seed, state,
                                            admission, consumer, images=images)

            receipt['primary_failure_type'] = 'RuntimeError'
            write_private_receipt(path, canonical_json(receipt)+b'\n', 'inert tampering')
            with self.assertRaisesRegex(ValueError, 'one exact successful'):
                pilot._admit_prior_software(bench.experiment, seed, state,
                                            admission, consumer, images=images)
