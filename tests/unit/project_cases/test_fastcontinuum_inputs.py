"""Resolve canonical FAST study inputs without guest or image operations."""

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from infrastructure.directed_links import LinkProfile, plan_static_links
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.benchmarks.knative_image_classification import contract, runtime
from modules.infrastructure.qemu.deployment_state import GuestAllocation
from modules.software.knative import runtime as knative_runtime
from modules.software.kubernetes import runtime as kubernetes_runtime
from tests.unit.fast_fixtures import load_project
from tests.unit.test_knative_classification_contract import options


ROOT = Path(__file__).resolve().parents[3]


class FastContinuumInputTests(unittest.TestCase):
    """Check current study inputs and their owned plans without native qualification."""

    def test_reproduce_all_generated_inputs_without_overwriting(self):
        """Hash the original sorted filename, NUL, YAML, NUL sequence for Figures 6 and 7."""
        project = ROOT / 'projects/fastcontinuum-2023'
        analysis = load_project('fastcontinuum-2023')
        cases = analysis.catalog()['cases']
        expected = {case['case'] + '.yaml' for case in cases if case['figure'] in (6, 7)}
        self.assertEqual(len(expected), 67)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'inputs'
            command = [sys.executable, '-I', '-B', str(project / 'inputs.py'), str(output)]
            subprocess.run(command, cwd=temporary, check=True)
            self.assertEqual({path.name for path in output.iterdir()}, expected)
            digest = hashlib.sha256()
            for name in sorted(expected):
                data = (output / name).read_bytes()
                self.assertEqual(data, analysis.experiment_bytes(Path(name).stem), name)
                digest.update(name.encode('utf-8') + b'\0' + data + b'\0')
            self.assertEqual(
                digest.hexdigest(),
                '26fa818d160abc9c77dce044e23eff5399cad198b8406acf30fcc49a5dc1955c',
            )
            first = output / min(expected)
            first.write_bytes(b'local profile selection')
            again = subprocess.run(command, cwd=temporary, check=False, capture_output=True)
            self.assertNotEqual(again.returncode, 0)
            self.assertEqual(first.read_bytes(), b'local profile selection')

    def test_figure7_grid_resources_and_owned_plans(self):
        """All twelve cells retain selected VM policy and bind complete Knative providers."""
        # Synthetic workload pins are parser fixtures, never image provenance or live evidence.
        # pylint: disable=too-many-locals
        analysis = load_project('fastcontinuum-2023')
        catalog = analysis.catalog()
        cases = [case for case in catalog['cases'] if case['figure'] == 7]
        grid = {f'r01-f07-knative-ep{endpoints}-cpu{cpu}': (endpoints, cpu)
                for endpoints in (1, 2, 4, 8) for cpu in (2, 4, 8)}
        self.assertEqual({case['case'] for case in cases}, grid.keys())
        for case in cases:
            with self.subTest(case=case['case']), tempfile.TemporaryDirectory() as temporary:
                endpoints, cpu = grid[case['case']]
                self.assertFalse(case['runtime_ready'])
                self.assertTrue(case['held_gates'])
                target = case['target']
                experiment = yaml.safe_load(analysis.experiment_bytes(case['case']))
                benchmark = experiment['benchmark']
                self.assertEqual(benchmark['id'], case['case'])
                self.assertEqual(benchmark['type'], 'knative_image_classification')
                self.assertEqual(benchmark['assign_to'], {'match': {'tier': 'cloud'}})
                self.assertEqual(experiment['run'], {
                    'targets': ['infrastructure', 'software', 'benchmark'],
                    'registry_refresh': 'missing'})
                self.assertEqual(benchmark['config'], {
                    'count': 150, 'frequency_hz': 5, 'timeout_seconds': 300, 'threads': 1,
                    'min_scale': 1, 'max_scale': 5,
                    'application_worker_cpu': target['function_cpu'],
                    'application_worker_memory': target['function_memory_gib'],
                    'application_endpoint_cpu': target['publisher_cpu'],
                    'application_endpoint_memory': target['publisher_memory_gib']})
                self.assertEqual(experiment['infrastructure']['network'], {
                    'emulation': True, 'wireless_preset': '4g', 'overrides': {}})
                clusters = experiment['infrastructure']['clusters']
                for cluster, role, count in zip(clusters, ('controller', 'worker', 'endpoint'),
                                                (1, 1, target['publishers'])):
                    self.assertEqual(cluster['tier'], 'endpoint' if role == 'endpoint' else 'cloud')
                    self.assertEqual(cluster['resources']['vms'], {
                        'count': count, 'spec': {
                            'cores': target[role + '_vcpus'],
                            'memory_gb': target[role + '_memory_gib'],
                            'cpu_quota': target['endpoint_vm_cpu_quota']
                            if role == 'endpoint' else 1.0}})
                self.assertEqual(len(clusters), 3)
                self.assertEqual(target['publishers'], endpoints)
                self.assertEqual((target['worker_vcpus'], target['worker_memory_gib']), (cpu, cpu))
                self.assertEqual((target['controller_vcpus'], target['controller_memory_gib']),
                                 (cpu, cpu + 2))
                root = Path(temporary)
                environment = {'schema_version': 1, 'kind': 'ContinuumEnvironment', 'provider': {
                    'name': 'qemu', 'config': {'base_path': str(root / 'run'),
                        'guest_release': '22.04', 'cpu_pin': True, 'delete_on_exit': True,
                        'netperf': True}}}
                software = yaml.safe_load((ROOT / 'configs/profiles/software/'
                                          'k8s-knative135.yaml').read_bytes())
                experiment['use'] = {'environment': './environment.yaml',
                                     'software': './software.yaml'}
                benchmark['config']['image_pins'] = options()['image_pins']
                for name, document in (('experiment', experiment), ('environment', environment),
                                       ('software', software)):
                    (root / (name + '.yaml')).write_text(yaml.safe_dump(document))
                prepared = prepare_lock(resolve_experiment(root / 'experiment.yaml'))
                runtime.preflight(prepared)
                scope = contract.planned_scope(prepared.experiment, prepared.plan)
                self.assertEqual((scope.controller_id, scope.worker_ids), (1, (2,)))
                self.assertEqual(scope.endpoint_ids, tuple(range(3, 3 + target['publishers'])))
                phase = next(phase for phase in prepared.plan.phases if phase.phase == 'software')
                for module in prepared.experiment.software:
                    provider_runtime = {'kubernetes': kubernetes_runtime,
                                        'knative': knative_runtime}.get(module.descriptor.name)
                    if provider_runtime:
                        actions = tuple(action for action in phase.actions
                                        if action.owner.id == module.id)
                        provider_runtime.preflight(prepared.experiment, prepared.plan,
                                                   module, actions)
                resources = prepared.experiment.infrastructure.resources
                self.assertEqual([(vm.vm_id, vm.cluster_id, vm.tags.get('role'))
                                  for vm in resources[:2]],
                                 [(1, 'cloud-controller', 'controller'),
                                  (2, 'cloud-worker', 'worker')])
                guests = tuple(GuestAllocation(vm.vm_id, 'local', f'guest{vm.vm_id}',
                                               f'192.168.100.{vm.vm_id}') for vm in resources)
                links = plan_static_links(prepared.experiment.infrastructure.network,
                                          resources, guests)
                endpoint_links = [link for link in links
                                  if (link.source.vm_id <= 2) != (link.target.vm_id <= 2)]
                self.assertEqual(len(endpoint_links), 4 * target['publishers'])
                self.assertTrue(all(link.profile == LinkProfile(45, 5, 7.21)
                                    for link in endpoint_links))
                manifest = contract.service_manifest('continuum-' + 'a' * 32, 'a' * 32,
                    ('worker',), '127.0.0.1:5000/function@sha256:' + '1' * 64,
                    prepared.experiment.benchmark.config)
                template = manifest['spec']['template']
                self.assertEqual(template['metadata']['annotations'][
                    'autoscaling.knative.dev/max-scale'], '5')
                self.assertEqual(template['spec']['containers'][0]['resources']['requests'],
                                 {'cpu': '1000m', 'memory': str(2**30)})
