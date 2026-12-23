"""Unit tests for canonical resume contract metadata."""

import tempfile
import unittest
from pathlib import Path

import yaml

from input.configuration import resume_contract
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.workload_fixtures import pilot_pin_fixture


class ResumeContractTests(unittest.TestCase):
    def test_benchmark_smoke_contract_is_stable_across_resume_phase_configs(self):
        config_paths = [
            "configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml",
            "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml",
            "configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml",
        ]

        root = Path(__file__).resolve().parents[2]
        _, benchmark_pins = pilot_pin_fixture()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            software_path = private / 'software.yaml'
            software_path.write_bytes(
                (root / 'configs/profiles/software/k8s-endpoint-runtime.yaml').read_bytes())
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
