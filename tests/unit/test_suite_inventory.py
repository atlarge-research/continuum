"""Exercise the actual runner catalogue without starting guests or parsing prose."""

import json
from contextlib import chdir
from pathlib import Path
import subprocess
import unittest

from scripts.test.support.e2e_utils import OPERATIONAL_CASES, discover_config_files

ROOT = Path(__file__).resolve().parents[2]
OLD_MAIN = "59c3ce0ef74777aa33941475ced4bf5f283642f3"


class SuiteInventoryTests(unittest.TestCase):
    """Keep runnable selections and the historical comparison set independently checkable."""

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

    @unittest.skipUnless((ROOT / ".git").exists(), "export has no Git history")
    def test_legacy_configurations_are_accounted_for(self):
        """The old-main tree includes retired sources, even when only one CFG remains here."""
        old = subprocess.check_output(
            [
                "git",
                "--no-replace-objects",
                "ls-tree",
                "-r",
                "--name-only",
                OLD_MAIN,
                "--",
                "configuration/tests",
            ],
            cwd=ROOT,
            text=True,
        )
        historical = {name for name in old.splitlines() if name.endswith(".cfg")}
        self.assertEqual(len(historical), 21)
        shipped = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "configuration/tests").rglob("*.cfg")
        }
        self.assertFalse(shipped - historical, shipped - historical)
