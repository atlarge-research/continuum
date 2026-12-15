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
            selections = {}
            parity = Path("configs/experiments/parity")
            aliases = {
                "qemu_infra": "qemu",
                "qemu_kubecontrol_empty_trace": "qemu_kubecontrol_empty",
            }
            excluded = config["exclude_patterns"]
            for name, suite in config["test_suites"].items():
                with self.subTest(suite=name):
                    directories = suite["directories"]
                    self.assertTrue(directories)
                    cases = (discover_config_files([d], excluded) for d in directories)
                    self.assertTrue(all(cases), directories)
                    selections[name] = discover_config_files(directories, excluded)
                    if name.endswith("_parity"):
                        family = name.removesuffix("_parity")
                        self.assertEqual(
                            list(map(Path, directories)), [parity / aliases.get(family, family)]
                        )

            selected = {
                path
                for name, paths in selections.items()
                if name.endswith("_parity")
                for path in paths
            }
            self.assertEqual(selected, set(discover_config_files([str(parity)], ["template.yaml"])))
            # The two host scenarios exercise different checks on the same input.
            self.assertEqual(
                selections["qemu_kubecontrol_empty_parity"],
                selections["qemu_kubecontrol_empty_trace_parity"],
            )
            self.assertIn(
                "configs/experiments/network_validation/bench_net_4g.yaml",
                selections["network_validation"],
            )
            self.assertEqual(
                set(selections["smoke"]),
                {
                    case
                    for child, cases in OPERATIONAL_CASES.items()
                    if child != "benchmark_k8s_resume"
                    for case in cases
                },
            )
            self.assertEqual(
                tuple(selections["benchmark_smoke"]), OPERATIONAL_CASES["benchmark_k8s_resume"]
            )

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
