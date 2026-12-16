"""Exercise the actual runner catalogue without starting guests or parsing prose."""

import json
from contextlib import chdir
from pathlib import Path
import unittest

from scripts.test.support.e2e_utils import OPERATIONAL_CASES, discover_config_files

ROOT = Path(__file__).resolve().parents[2]


class SuiteInventoryTests(unittest.TestCase):
    """Keep runnable selections in sync with the suite definitions."""

    def test_registered_suites_select_their_cases(self):
        """Use the runner's exclusions and selection order for the actual suite directories."""
        with chdir(ROOT):
            config = json.loads(Path("scripts/test/test_config.json").read_bytes())
            selections = {
                name: discover_config_files(suite["directories"], config["exclude_patterns"])
                for name, suite in config["test_suites"].items()
            }
            smoke = [
                path
                for child, paths in OPERATIONAL_CASES.items()
                if child != "benchmark_k8s_resume"
                for path in paths
            ]
            self.assertEqual(selections, {
                "smoke": sorted(smoke),
                "benchmark_smoke": list(OPERATIONAL_CASES["benchmark_k8s_resume"]),
                "network_validation": ["configs/experiments/network_validation/bench_net_4g.yaml"],
                "qemu_k8s_nobench_parity": [
                    "configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml"
                ],
            })
