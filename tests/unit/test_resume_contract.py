"""Unit tests for canonical resume contract metadata."""

import tempfile
import unittest
from pathlib import Path

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime


class ResumeContractTests(unittest.TestCase):
    def test_benchmark_smoke_contract_is_stable_across_resume_phase_configs(self):
        config_paths = [
            "configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml",
            "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml",
            "configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml",
        ]

        root = Path(__file__).resolve().parents[2]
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


if __name__ == "__main__":
    unittest.main()
