"""Regression tests for shipped YAML experiment examples."""

# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access

import argparse
import tempfile
import unittest
import yaml
from pathlib import Path
from unittest import mock

from input import input as input_module
from input.configuration import yaml_io, yaml_parser
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit import test_empty_runtime, test_ops_serverless_retained


class ExampleConfigTests(unittest.TestCase):
    class _FakeHostIpSocket:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def connect(self, _target):
            return None

        def getsockname(self):
            return ("127.0.0.1", 5000)

    def setUp(self):
        self._socket_patcher = mock.patch(
            "input.configuration.runtime_module_loader.socket_lib.socket",
            side_effect=lambda *_args, **_kwargs: self._FakeHostIpSocket(),
        )
        self._socket_patcher.start()

    def tearDown(self):
        self._socket_patcher.stop()

    def _repo_root(self):
        return Path(__file__).resolve().parents[2]

    @staticmethod
    def _yaml_paths(directory):
        return sorted(
            path for path in directory.rglob("*")
            if path.is_file() and path.suffix in {".yaml", ".yml"}
        )

    def test_shipped_experiment_examples_parse(self):
        root = self._repo_root()
        experiment_paths = self._yaml_paths(root / "configs" / "experiments")

        self.assertTrue(experiment_paths, "expected shipped experiment examples")

        for experiment_path in experiment_paths:
            with self.subTest(experiment=str(experiment_path.relative_to(root))):
                if experiment_path.parent.name in (
                    'smoke', 'benchmark_smoke', 'network_validation'
                ):
                    with tempfile.TemporaryDirectory() as temporary:
                        home = Path(temporary)
                        profile = home / '.continuum/configs/profiles/software/operational-none.yaml'
                        profile.parent.mkdir(parents=True)
                        profile.write_text(yaml.safe_dump({'kind': 'ContinuumSoftware',
                            'schema_version': 1, 'software': {'modules': []}}))
                        with mock.patch.object(yaml_io.Path, 'home', return_value=home):
                            prepared = prepare_lock(resolve_experiment(experiment_path))
                    self.assertEqual(prepared.experiment.provider.descriptor.name, 'qemu')
                    if experiment_path.parent.name == 'network_validation':
                        self.assertFalse(prepared.experiment.software)
                        self.assertTrue(prepared.experiment.provider.config['netperf'])
                        topology = prepared.experiment.infrastructure
                        self.assertEqual([vm.tier for vm in topology.resources],
                                         ['cloud', 'edge', 'endpoint'])
                        self.assertTrue(topology.network.emulation)
                        self.assertEqual(topology.network.wireless_preset, '4g')
                    if experiment_path.name.startswith('03_'):
                        # Public selection is deliberately not executable without private A3 pins.
                        with self.assertRaises((KeyError, ValueError)):
                            load_benchmark_runtime(prepared, repo_root=root)
                    continue
                if experiment_path == test_empty_runtime.CASE:
                    # This shipped module case uses canonical syntax and explicit operator inputs.
                    with tempfile.TemporaryDirectory() as temporary:
                        home, profiles = test_empty_runtime.operator_profiles(Path(temporary))
                        with mock.patch.object(yaml_io.Path, 'home', return_value=home):
                            prepared = prepare_lock(resolve_experiment(experiment_path))
                        runtime = load_benchmark_runtime(prepared, repo_root=root)
                        self.assertEqual(runtime.procedure_id, 'empty')
                        self.assertEqual({source.path for source in prepared.experiment.sources},
                                         {experiment_path, *profiles.values()})
                    continue
                if experiment_path.parent.name == 'qemu_kube_kata_empty_startup':
                    with tempfile.TemporaryDirectory() as temporary:
                        home = test_empty_runtime.kata_operator_profiles(Path(temporary))
                        with mock.patch.object(yaml_io.Path, 'home', return_value=home):
                            prepared = prepare_lock(resolve_experiment(experiment_path))
                        self.assertEqual(load_benchmark_runtime(prepared,
                            repo_root=root).procedure_id, 'empty_kata')
                        self.assertEqual(prepared.experiment.benchmark.config[
                            'applications_per_worker'], 100)
                    continue
                if experiment_path == (root / 'configs/experiments/parity/qemu_k8s_nobench'
                                       / '09_kubernetes_nobench.yaml'):
                    # Explicit stock image pins belong to the canonical software runtime.
                    prepared = prepare_lock(resolve_experiment(experiment_path))
                    self.assertEqual(prepared.experiment.run.targets,
                                     ('infrastructure', 'software'))
                    runtimes = load_software_runtimes(prepared.experiment, prepared.plan,
                                                      repo_root=root)
                    self.assertEqual({owner.id: runtime.module_type
                                      for owner, runtime in runtimes.items()}, {
                        'k8s-main': 'kubernetes', 'endpoint-runtime': 'endpoint_runtime',
                        'observability-main': 'observability',
                    })
                    continue
                if experiment_path in (test_ops_serverless_retained.SEED,
                                       test_ops_serverless_retained.BENCHMARK):
                    # Required private locators are copied explicitly; never invent public images.
                    with tempfile.TemporaryDirectory() as temporary:
                        home, copies = test_ops_serverless_retained.operator_cases(Path(temporary))
                        selected = copies[0 if experiment_path == test_ops_serverless_retained.SEED
                                          else 1]
                        with mock.patch.object(yaml_io.Path, 'home', return_value=home):
                            prepared = prepare_lock(resolve_experiment(selected))
                        self.assertFalse(prepared.experiment.provider.config['delete_on_exit'])
                        if prepared.experiment.benchmark is not None:
                            runtime = load_benchmark_runtime(prepared, repo_root=root)
                            self.assertEqual(runtime.procedure_id, 'knative_image_classification')
                    continue
                parser = argparse.ArgumentParser(prog="example-config-test")
                cfg = input_module.start(parser, str(experiment_path))
                self.assertEqual(cfg["config_format"], "yaml")
                self.assertIn("normalized", cfg)
                self.assertIn("domains", cfg)
                self.assertIn("sources", cfg["normalized"])

    def test_all_shipped_yaml_has_parser_coverage(self):
        """Keep new configuration locations from bypassing the parser checks in this class."""
        configs = self._repo_root() / "configs"
        covered = [
            path
            for folder in ("experiments", "profiles/environment", "profiles/software")
            for path in self._yaml_paths(configs / folder)
        ]
        self.assertCountEqual(self._yaml_paths(configs), covered)

    def test_benchmark_smoke_infra_opts_into_resume_prep(self):
        root = self._repo_root()
        experiment_path = (
            root
            / "configs"
            / "experiments"
            / "benchmark_smoke"
            / "01_infra_k8s_three_vm.yaml"
        )
        parser = argparse.ArgumentParser(prog="benchmark-smoke-infra-config-test")

        cfg = input_module.start(parser, str(experiment_path))

        self.assertTrue(cfg["domains"]["run"]["prepare_for_resume"])
        self.assertTrue(cfg["module"]["resource_manager"])

    def test_shipped_environment_profiles_validate(self):
        root = self._repo_root()
        profile_paths = self._yaml_paths(root / "configs" / "profiles" / "environment")

        self.assertTrue(profile_paths, "expected shipped environment profiles")

        for profile_path in profile_paths:
            with self.subTest(profile=str(profile_path.relative_to(root))):
                payload = yaml_io.load_yaml(profile_path)
                yaml_parser._validate_environment(payload, profile_path)

    def test_shipped_software_profiles_validate(self):
        root = self._repo_root()
        profile_paths = self._yaml_paths(root / "configs" / "profiles" / "software")

        self.assertTrue(profile_paths, "expected shipped software profiles")

        for profile_path in profile_paths:
            with self.subTest(profile=str(profile_path.relative_to(root))):
                if profile_path == test_ops_serverless_retained.PROFILE:
                    with tempfile.TemporaryDirectory() as temporary:
                        _copies, (seed, _bench) = test_ops_serverless_retained.resolved(
                            Path(temporary))
                        self.assertEqual({module.descriptor.name
                                          for module in seed.experiment.software},
                                         {'kubernetes', 'knative', 'endpoint_runtime'})
                        self.assertIsNone(seed.experiment.benchmark)
                    continue
                payload = yaml_io.load_yaml(profile_path)
                yaml_parser._validate_software_profile(payload, profile_path)
