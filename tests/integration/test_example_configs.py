"""Plan shipped examples without inheriting operator profiles or contacting a host."""

# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access

import argparse
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from input import input as input_module
from input.configuration import yaml_io, yaml_parser
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit import test_empty_runtime, test_ops_serverless_retained

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / 'configs/experiments'
PROFILES = ROOT / 'configs/profiles'
LEGACY = {
    'bench_edge.yaml',
    'parity/qemu_kubeedge_software/06_kubeedge_software.yaml',
    'parity/qemu_k8s_image/05_kubernetes_image_classification.yaml',
    'parity/qemu_kubeedge_image/06_kubeedge_image_classification.yaml',
}


def _yaml_paths(directory):
    return sorted(path for path in directory.rglob('*')
                  if path.is_file() and path.suffix in {'.yaml', '.yml'})


def _prepare(path, home):
    with mock.patch.dict(os.environ, {'HOME': str(home)}):
        return prepare_lock(resolve_experiment(path))


class ExampleConfigTests(unittest.TestCase):
    def _check_legacy(self, path, home):
        with (mock.patch.dict(os.environ, {'HOME': str(home)}),
              mock.patch('input.configuration.runtime_module_loader.socket_lib.socket') as socket):
            sock = socket.return_value.__enter__.return_value
            sock.getsockname.return_value = ('127.0.0.1', 5000)
            config = input_module.start(argparse.ArgumentParser(), str(path))
        self.assertEqual(config['config_format'], 'yaml')
        self.assertIn('domains', config)
        self.assertIn('sources', config['normalized'])

    def _operator_plan(self, path, temporary):
        if path == test_empty_runtime.CASE:
            home, profiles = test_empty_runtime.operator_profiles(temporary)
            prepared = _prepare(path, home)
            self.assertEqual({source.path for source in prepared.experiment.sources},
                             {path, *profiles.values()})
            procedure = 'empty'
        elif path.parent.name == 'qemu_kube_kata_empty_startup':
            prepared = _prepare(path, test_empty_runtime.kata_operator_profiles(temporary))
            self.assertEqual(prepared.experiment.benchmark.config['applications_per_worker'], 100)
            procedure = 'empty_kata'
        elif path in (test_ops_serverless_retained.SEED, test_ops_serverless_retained.BENCHMARK):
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
                if relative in LEGACY:
                    self._check_legacy(path, home)
                    continue
                if path.parent.name in ('smoke', 'network_validation'):
                    profile = home / '.continuum/configs/profiles/software/operational-none.yaml'
                    profile.parent.mkdir(parents=True)
                    profile.write_bytes((PROFILES / 'software/none.yaml').read_bytes())
                prepared = self._operator_plan(path, home)
                experiment = prepared.experiment
                self.assertEqual(experiment.provider.descriptor.name, 'qemu')
                covered.update(source.path for source in experiment.sources)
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
                    with self.assertRaisesRegex(ValueError, 'image_pins.*publisher and subscriber'):
                        load_benchmark_runtime(prepared, repo_root=ROOT)
        # Keep template checks for profiles that have no direct public composition.
        for directory, validate in (('environment', yaml_parser._validate_environment),
                                    ('software', yaml_parser._validate_software_profile)):
            for path in _yaml_paths(PROFILES / directory):
                if path not in covered:
                    with self.subTest(profile=path.name):
                        validate(yaml_io.load_yaml_source(path)[0], path)

    def test_software_free_infrastructure(self):
        cases = {'infra_only.yaml': 'none', 'parity/qemu/01_infraonly_cloud.yaml': 'none',
                 'parity/qemu/02_infraonly_edge.yaml': 'none-edge',
                 'parity/qemu/03_infraonly_endpoint.yaml': 'none-endpoint',
                 'parity/qemu/04_infraonly_all.yaml': 'none'}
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

    def test_benchmark_smoke_infra_opts_into_resume_prep(self):
        with tempfile.TemporaryDirectory() as directory:
            prepared = _prepare(CASES / 'benchmark_smoke/01_infra_k8s_three_vm.yaml',
                                Path(directory))
        self.assertTrue(prepared.experiment.run.prepare_for_resume)
        self.assertEqual({module.id for module in prepared.experiment.software},
                         {'k8s-main', 'endpoint-runtime'})

    def test_all_shipped_yaml_has_parser_coverage(self):
        configs = ROOT / 'configs'
        covered = [path for folder in ('experiments', 'profiles/environment', 'profiles/software')
                   for path in _yaml_paths(configs / folder)]
        self.assertCountEqual(_yaml_paths(configs), covered)
