"""Unit tests for canonical resume contract metadata."""

import argparse
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from input import input as input_module
from input.configuration import resume_contract
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.workload_fixtures import pilot_pin_fixture


class ResumeContractTests(unittest.TestCase):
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

    def _parse_config(self, relative_path):
        parser = argparse.ArgumentParser(prog="resume-contract-test")
        return input_module.start(parser, str(self._repo_root() / relative_path))

    def test_benchmark_smoke_contract_is_stable_across_resume_phase_configs(self):
        config_paths = [
            "configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml",
            "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml",
            "configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml",
        ]

        root = self._repo_root()
        kube_pins, benchmark_pins = pilot_pin_fixture()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            software = yaml.safe_load(
                (root / 'configs/profiles/software/k8s-endpoint-runtime.yaml').read_bytes())
            software['software']['modules'][0]['config']['image_pins'] = kube_pins
            software_path = private / 'software.yaml'
            software_path.write_text(yaml.safe_dump(software), encoding='utf-8')
            prepared = []
            for index, relative in enumerate(config_paths):
                document = yaml.safe_load((root / relative).read_bytes())
                environment_path = root / 'configs/profiles/environment' / (
                    document['use']['environment']+'.yaml')
                environment = yaml.safe_load(environment_path.read_bytes())
                environment['provider']['config']['base_path'] = str(private / 'runtime')
                environment_path = private / f'environment-{index}.yaml'
                environment_path.write_text(yaml.safe_dump(environment), encoding='utf-8')
                document['use'] = {'environment': str(environment_path),
                                   'software': str(software_path)}
                if 'benchmark' in document:
                    document['benchmark']['config']['image_pins'] = benchmark_pins
                path = private / Path(relative).name
                path.write_text(yaml.safe_dump(document), encoding='utf-8')
                prepared.append(prepare_lock(resolve_experiment(path)))

            self.assertEqual([item.experiment.run.targets for item in prepared],
                             [('infrastructure',), ('software',), ('benchmark',)])
            self.assertEqual([item.experiment.run.required_prior_phase for item in prepared],
                             [None, 'infrastructure', 'software'])
            self.assertEqual([item.experiment.provider.config['delete_on_exit']
                              for item in prepared], [False, False, True])
            self.assertEqual(len({item.resume_fingerprint for item in prepared}), 1)
            self.assertEqual(load_benchmark_runtime(prepared[-1], repo_root=root).procedure_id,
                             'image_classification')

    def test_contract_hash_changes_on_real_topology_drift(self):
        config = self._parse_config(
            "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml"
        )
        original = resume_contract.build_persisted_resume_contract(config)["hash"]

        config["normalized"]["infrastructure"]["clusters"][0]["resources"]["vms"]["count"] = 3
        changed = resume_contract.build_persisted_resume_contract(config)["hash"]

        self.assertNotEqual(original, changed)

    def test_provider_base_path_and_delete_intent_are_excluded(self):
        config = self._parse_config(
            "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml"
        )
        original = resume_contract.build_persisted_resume_contract(config)["hash"]

        provider_config = config["normalized"]["provider"]["config"]
        provider_config["base_path"] = "/tmp/different"
        provider_config["delete_on_exit"] = not provider_config["delete_on_exit"]
        changed = resume_contract.build_persisted_resume_contract(config)["hash"]

        self.assertEqual(original, changed)

    def test_persisted_contract_requires_integer_schema_version(self):
        """Reject wrong version types even when contract details and hash are valid."""
        section = resume_contract.persisted_resume_contract_from_details({"test": "contract"})
        self.assertEqual(
            resume_contract.validate_persisted_resume_contract(section)[1],
            {"test": "contract"},
        )
        for label, version in (
            ("missing", None), ("null", None), ("string", "1"),
            ("boolean", True), ("float", 1.0), ("unsupported", 2),
        ):
            with self.subTest(case=label):
                malformed = dict(section)
                if label == "missing":
                    del malformed["schema_version"]
                else:
                    malformed["schema_version"] = version
                with self.assertRaisesRegex(ValueError, r"resume_contract.schema_version"):
                    resume_contract.validate_persisted_resume_contract(malformed)


if __name__ == "__main__":
    unittest.main()
