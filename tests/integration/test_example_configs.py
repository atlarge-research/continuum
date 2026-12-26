"""Plan shipped examples without inheriting operator profiles or contacting a host."""

# pylint: disable=missing-class-docstring,missing-function-docstring

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from input.configuration import yaml_io
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit import test_empty_runtime, test_ops_serverless_retained
from tests.unit.workload_fixtures import pilot_pin_fixture

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / 'configs/experiments'
PROFILES = ROOT / 'configs/profiles'


def _yaml_paths(directory):
    return sorted(path for path in directory.rglob('*')
                  if path.is_file() and path.suffix in {'.yaml', '.yml'})


def _prepare(path, home):
    with mock.patch.dict(os.environ, {'HOME': str(home)}):
        return prepare_lock(resolve_experiment(path))


def _pinned_mqtt(experiment, home):
    """Supply private image roles and opt into fresh benchmark teardown."""
    case, _ = yaml_io.load_yaml_source(experiment.sources[0].path)
    environment, _ = yaml_io.load_yaml_source(experiment.sources[1].path)
    environment['provider']['config']['delete_on_exit'] = True
    profile = home / 'environment.yaml'
    profile.write_text(yaml.safe_dump(environment))
    case['use']['environment'] = str(profile)
    case['benchmark']['config']['image_pins'] = pilot_pin_fixture()[1]
    private = home / 'experiment.yaml'
    private.write_text(yaml.safe_dump(case))
    return _prepare(private, home)


class ExampleConfigTests(unittest.TestCase):
    def _operator_plan(self, path, temporary):
        kata = path.parent.name == 'qemu_kube_kata_empty_startup'
        if path == test_empty_runtime.CASE or kata:
            home, profiles = test_empty_runtime.operator_profiles(temporary, kata=kata)
            prepared = _prepare(path, home)
            self.assertEqual({source.path for source in prepared.experiment.sources},
                             {path, *profiles.values()})
            selected, = prepared.experiment.software
            self.assertEqual(selected.id, 'kube-kata-main' if kata else 'kubecontrol-main')
            self.assertEqual(selected.config['kube_deployment'], 'pod' if kata else 'call')
            self.assertTrue(selected.config['cache_worker'])
            load_software_runtimes(prepared.experiment, prepared.plan, repo_root=ROOT)
            if kata:
                config = prepared.experiment.benchmark.config
                self.assertEqual(config['applications_per_worker'], 100)
                self.assertEqual(selected.config['resource_metrics'],
                                 {'kubelet_insecure_tls': True})
                self.assertNotIn('clock_witness', selected.config)
            procedure = 'empty_kata' if kata else 'empty'
        elif path in (test_ops_serverless_retained.SEED, test_ops_serverless_retained.BENCHMARK):
            yaml_io.load_yaml_source(path)
            home, copies = test_ops_serverless_retained.operator_cases(temporary)
            seed = path == test_ops_serverless_retained.SEED
            prepared = _prepare(copies[0 if seed else 1], home)
            self.assertFalse(prepared.experiment.provider.config['delete_on_exit'])
            if seed:
                self.assertEqual({item.descriptor.name for item in prepared.experiment.software},
                                 {'kubernetes', 'knative', 'endpoint_runtime'})
                self.assertIsNone(prepared.experiment.benchmark)
                return prepared
            procedure = 'knative_image_classification'
        else:
            return _prepare(path, temporary)
        self.assertEqual(load_benchmark_runtime(prepared, repo_root=ROOT).procedure_id, procedure)
        return prepared

    def test_shipped_experiment_examples_plan(self):
        cases = _yaml_paths(CASES)
        self.assertTrue(cases)
        covered = set()
        for path in cases:
            relative = path.relative_to(CASES).as_posix()
            with self.subTest(case=relative), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                prepared = self._operator_plan(path, home)
                experiment = prepared.experiment
                self.assertEqual(experiment.provider.descriptor.name, 'qemu')
                covered.update(source.path for source in experiment.sources)
                for module in experiment.software:
                    if module.descriptor.name in ('kubecontrol', 'kube_kata'):
                        template = module.descriptor.name.replace('_', '-')
                        covered.add(PROFILES / f'software/{template}.yaml')
                if path.parent.name == 'network_validation':
                    self.assertFalse(experiment.software)
                    self.assertTrue(experiment.provider.config['netperf'])
                    topology = experiment.infrastructure
                    self.assertEqual([vm.tier for vm in topology.resources],
                                     ['cloud', 'edge', 'endpoint'])
                    self.assertTrue(topology.network.emulation)
                    self.assertEqual(topology.network.wireless_preset, '4g')
                if path.parent.name == 'qemu_k8s_nobench':
                    self.assertEqual(experiment.run.targets, ('infrastructure', 'software'))
                    runtimes = load_software_runtimes(experiment, prepared.plan, repo_root=ROOT)
                    self.assertEqual({owner.id: runtime.module_type
                                      for owner, runtime in runtimes.items()}, {
                        'k8s-main': 'kubernetes', 'endpoint-runtime': 'endpoint_runtime',
                        'observability-main': 'observability',
                    })
                if path.parent.name == 'benchmark_smoke' and path.name.startswith('03_'):
                    runtime = load_benchmark_runtime(prepared, repo_root=ROOT)
                    self.assertEqual(runtime.procedure_id, 'image_classification')
                    self.assertEqual({row.role: row.target_vm_ids
                                      for row in prepared.plan.phases[-1].images},
                                     {'subscriber': (2,), 'publisher': (3,)})
        self._plan_unreferenced_profiles(covered)

    def _plan_unreferenced_profiles(self, covered):
        templates = {role: PROFILES / role / 'template.yaml'
                     for role in ('environment', 'software')}
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            document, _ = yaml_io.load_yaml_source(CASES / 'template.yaml')
            document['use'] = {role: str(path) for role, path in templates.items()}
            case = home / 'experiment.yaml'
            case.write_text(yaml.safe_dump(document))
            example = _prepare(case, home).experiment
            paths = [source.path for source in example.sources[1:]]
            self.assertCountEqual(paths, templates.values())
            covered.update(paths)
        for profile in sorted(set(_yaml_paths(PROFILES)) - covered):
            with self.subTest(profile=profile.name), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                if profile.parent.name == 'environment':
                    document, _ = yaml_io.load_yaml_source(CASES / 'infra_only.yaml')
                    document['use']['environment'] = str(profile)
                elif profile.name == 'kubeedge.yaml':
                    document, _ = yaml_io.load_yaml_source(CASES / 'bench_edge.yaml')
                    clusters = document['infrastructure']['clusters']
                    self.assertEqual(clusters.pop()['tier'], 'endpoint')
                    document['use']['software'] = str(profile)
                else:
                    document, _ = yaml_io.load_yaml_source(CASES / 'bench_cloud.yaml')
                    document['use']['software'] = str(profile)
                case = home / 'experiment.yaml'
                case.write_text(yaml.safe_dump(document))
                prepared = _prepare(case, home)
                self.assertIn(profile, [item.path for item in prepared.experiment.sources])
                if profile.name == 'kubeedge.yaml':
                    self._check_edge(prepared, (1, 2), ())

    def test_software_free_infrastructure(self):
        cases = {'infra_only.yaml': 'none', 'parity/qemu/01_infraonly_cloud.yaml': 'none',
                 'parity/qemu/02_infraonly_edge.yaml': 'none-edge',
                 'parity/qemu/03_infraonly_endpoint.yaml': 'none-endpoint',
                 'parity/qemu/04_infraonly_all.yaml': 'none',
                 'smoke/infra_one_vm.yaml': 'none',
                 'smoke/network_netperf_two_vm.yaml': 'none',
                 'network_validation/bench_net_4g.yaml': 'none'}
        for name, profile in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                prepared = _prepare(CASES / name, Path(directory))
                experiment = prepared.experiment
                self.assertEqual(experiment.sources[2].path, PROFILES / f'software/{profile}.yaml')
                self.assertEqual(prepared.plan.targets, ('infrastructure',))
                self.assertFalse(experiment.run.prepare_for_resume)
                self.assertFalse(experiment.software)
                self.assertIsNone(experiment.benchmark)

    def test_endpoint_runtime_and_private_local_image(self):
        cases = {'bench_endpoint.yaml': (1,),
                 'parity/qemu_endpoint_software/08_endpoint_runtime.yaml': (1, 2),
                 'parity/qemu_endpoint_image/08_endpoint_image_classification.yaml': (1,)}
        for name, ids in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                path, home = CASES / name, Path(directory)
                prepared = _prepare(path, home)
                experiment = prepared.experiment
                self.assertEqual(experiment.sources[2].path,
                                 PROFILES / 'software/endpoint-runtime.yaml')
                self.assertEqual(experiment.provider.config['delete_on_exit'],
                                 name != 'bench_endpoint.yaml')
                module, = experiment.software
                self.assertEqual(module.assigned_vm_ids, ids)
                runtimes = load_software_runtimes(experiment, prepared.plan, repo_root=ROOT)
                (key, runtime), = runtimes.items()
                self.assertEqual((key.id, runtime.module_type),
                                 ('endpoint-runtime', 'endpoint_runtime'))
                if path.parent.name != 'qemu_endpoint_image':
                    self.assertEqual(prepared.plan.targets, ('infrastructure', 'software'))
                    continue
                endpoint, = experiment.infrastructure.resources
                self.assertEqual((endpoint.spec.cores, endpoint.spec.memory_gb,
                                  endpoint.spec.cpu_quota), (2, 3, 0.75))
                options = experiment.benchmark.config
                self.assertEqual((options['frequency'], options['duration']), (5, 300))
                network = experiment.infrastructure.network
                self.assertTrue(network.emulation)
                self.assertEqual(network.wireless_preset, '4g')
                self.assertFalse(network.endpoint_pairs)
                self.assertFalse(prepared.plan.phases[-1].images)
                with self.assertRaisesRegex(ValueError, 'image_pins.*combined'):
                    load_benchmark_runtime(prepared, repo_root=ROOT)
                document, _ = yaml_io.load_yaml_source(path)
                document['benchmark']['config']['image_pins'] = {'combined': {
                    'source_ref': 'docker.io/example/combined@sha256:' + 'a'*64,
                    'config_digest': 'sha256:' + 'b'*64,
                }}
                copy = home / path.name
                copy.write_text(yaml.safe_dump(document))
                pinned = _prepare(copy, home)
                image, = pinned.plan.phases[-1].images
                self.assertEqual((image.role, image.target_vm_ids), ('combined', (1,)))
                runtime = load_benchmark_runtime(pinned, repo_root=ROOT)
                self.assertEqual(runtime.procedure_id, 'image_classification')
                # The historical pair of independent local applications is outside this route.
                document['infrastructure']['clusters'][0]['resources']['vms']['count'] = 2
                copy.write_text(yaml.safe_dump(document))
                with self.assertRaisesRegex(ValueError, 'combined image requires exactly one'):
                    _prepare(copy, home)

    def _check_stock_pins(self, module):
        stock, _ = yaml_io.load_yaml_source(
            PROFILES / 'software/k8s-observability-endpoint-runtime.yaml')
        reference = stock['software']['modules'][0]['config']
        for key in ('image_pins', 'flannel_manifest_sha256'):
            self.assertEqual(module.config[key], reference[key])

    def test_stock_kubernetes_profiles(self):
        cases = {'smoke/software_k8s_two_vm.yaml': 'k8s',
                 'template.yaml': 'k8s-endpoint-runtime'}
        for name, profile in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                prepared = _prepare(CASES / name, Path(directory))
                experiment = prepared.experiment
                self.assertEqual(experiment.sources[2].path, PROFILES / f'software/{profile}.yaml')
                self.assertEqual(len(prepared.plan.phases[1].images), 9)
                self._check_stock_pins(experiment.software[0])
                load_software_runtimes(experiment, prepared.plan, repo_root=ROOT)

    def test_unpinned_kubernetes_profile_refused_at_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            case, _ = yaml_io.load_yaml_source(CASES / 'template.yaml')
            software, _ = yaml_io.load_yaml_source(PROFILES / 'software/k8s-endpoint-runtime.yaml')
            options = software['software']['modules'][0]['config']
            del options['image_pins'], options['flannel_manifest_sha256']
            profile = home / 'software.yaml'
            profile.write_text(yaml.safe_dump(software))
            case['use']['software'] = str(profile)
            private = home / 'experiment.yaml'
            private.write_text(yaml.safe_dump(case))
            prepared = _prepare(private, home)
            with self.assertRaisesRegex(ValueError, 'stock and Flannel inputs'):
                load_software_runtimes(prepared.experiment, prepared.plan, repo_root=ROOT)

    def _check_edge(self, prepared, managed, endpoints):
        experiment = prepared.experiment
        self.assertEqual(experiment.provider.config['guest_release'], '22.04')
        edge = experiment.software[0]
        self.assertEqual(edge.assigned_vm_ids, managed)
        self.assertEqual(edge.descriptor.name, 'kubeedge')
        self._check_stock_pins(edge)
        self.assertEqual(len(prepared.plan.phases[1].images), 13)
        runtimes = load_software_runtimes(experiment, prepared.plan, repo_root=ROOT)
        self.assertCountEqual([runtime.module_type for runtime in runtimes.values()],
                              ['kubeedge', 'endpoint_runtime'] if endpoints else ['kubeedge'])
        if endpoints:
            self.assertEqual(experiment.software[1].assigned_vm_ids, endpoints)

    def test_kubeedge_placements(self):
        cases = {'bench_edge.yaml': ((1, 2), (3,), True),
                 'parity/qemu_kubeedge_software/06_kubeedge_software.yaml':
                     ((1, 2, 3), (4, 5), False),
                 'parity/qemu_kubeedge_image/06_kubeedge_image_classification.yaml':
                     ((1, 2, 3), (4, 5), False)}
        for name, (managed, endpoints, emulation) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                path = CASES / name
                prepared = _prepare(path, Path(directory))
                experiment = prepared.experiment
                self.assertEqual(experiment.sources[1].path,
                                 PROFILES / 'environment/local-qemu-22.04.yaml')
                self.assertEqual(experiment.sources[2].path,
                                 PROFILES / 'software/kubeedge-endpoint-runtime.yaml')
                self.assertEqual(experiment.infrastructure.network.emulation, emulation)
                self.assertFalse(experiment.provider.config['delete_on_exit'])
                if path.parent.name != 'qemu_kubeedge_image':
                    self.assertEqual(prepared.plan.targets, ('infrastructure', 'software'))
                self._check_edge(prepared, managed, endpoints)

    def test_private_mqtt_examples_preflight_with_pins_and_teardown(self):
        cases = {'parity/qemu_k8s_image/05_kubernetes_image_classification.yaml':
                     ((1, 2), (2,), (3, 4), 30),
                 'parity/qemu_kubeedge_image/06_kubeedge_image_classification.yaml':
                     ((2, 3), (2, 3), (4, 5), 300)}
        for name, (assigned, workers, endpoints, duration) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                path, home = CASES / name, Path(directory)
                public = _prepare(path, home)
                self.assertEqual(public.plan.targets, ('infrastructure', 'software', 'benchmark'))
                experiment = public.experiment
                self.assertFalse(experiment.provider.config['delete_on_exit'])
                self.assertEqual(experiment.benchmark.assigned_vm_ids, assigned)
                config = experiment.benchmark.config
                self.assertEqual((config['frequency'], config['duration']), (5, duration))
                self.assertFalse(public.plan.phases[-1].images)
                with self.assertRaisesRegex(ValueError, 'image_pins.*publisher and subscriber'):
                    load_benchmark_runtime(public, repo_root=ROOT)
                cloud = path.parent.name == 'qemu_k8s_image'
                env = experiment.provider.config
                self.assertEqual(env['netperf'], cloud)
                self.assertEqual(experiment.infrastructure.network.emulation, cloud)
                self.assertEqual(experiment.infrastructure.network.wireless_preset, '4g')
                if cloud:
                    self.assertEqual((env['ip']['middle'], env['ip']['middle_base']), (101, 91))
                pinned = _pinned_mqtt(experiment, home)
                self.assertTrue(pinned.experiment.provider.config['delete_on_exit'])
                load_software_runtimes(pinned.experiment, pinned.plan, repo_root=ROOT)
                runtime = load_benchmark_runtime(pinned, repo_root=ROOT)
                self.assertEqual(runtime.procedure_id, 'image_classification')
                self.assertEqual({row.role: row.target_vm_ids
                                  for row in pinned.plan.phases[-1].images},
                                 {'subscriber': workers, 'publisher': endpoints})

    def test_benchmark_smoke_infra_opts_into_resume_prep(self):
        with tempfile.TemporaryDirectory() as directory:
            prepared = _prepare(CASES / 'benchmark_smoke/01_infra_k8s_three_vm.yaml',
                                Path(directory))
        self.assertTrue(prepared.experiment.run.prepare_for_resume)
        self.assertEqual({module.id for module in prepared.experiment.software},
                         {'k8s-main', 'endpoint-runtime'})

    def test_all_shipped_yaml_has_plan_coverage(self):
        configs = ROOT / 'configs'
        covered = [path for folder in ('experiments', 'profiles/environment', 'profiles/software')
                   for path in _yaml_paths(configs / folder)]
        self.assertCountEqual(_yaml_paths(configs), covered)
