"""Resolve the six R07 runc CPU labels, including the shared one-worker shape."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.test_stress_runtime import prepared


ROOT = Path(__file__).resolve().parents[3]
PROJECT = ROOT/'projects/kata-isolation'
SPEC = importlib.util.spec_from_file_location('kata_cpu', PROJECT/'cpu.py')
cpu = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cpu)


class KataCpuTests(unittest.TestCase):
    """Check study labels and totals independently of the benchmark's allowed shapes."""

    def test_all_cases_resolve_with_sibling_profiles_and_preserve_image_and_resources(self):
        """Only the number of VMs and total Pods can vary from the one-worker input."""
        baseline = yaml.safe_load((PROJECT/'r07-cpu-runc-w1-p8.yaml').read_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepared(root)
            for key, name in baseline['use'].items():
                (root/(key+'.yaml')).rename(root/(name+'.yaml'))
            for scale, totals in [('strong', (8, 8, 8)), ('weak', (8, 16, 32))]:
                for workers, total in zip((1, 2, 4), totals, strict=True):
                    case = f'r07-cpu-{scale}-runc-w{workers}'
                    with self.subTest(case=case):
                        path = cpu.generate(case, root)
                        self.assertEqual(path, root/(case+'.yaml'))
                        self.assertEqual(path.stat().st_mode & 0o077, 0)
                        expected = deepcopy(baseline)
                        cluster, = expected['infrastructure']['clusters']
                        cluster['resources']['vms']['count'] = workers+1
                        expected['benchmark']['config']['pods'] = total
                        self.assertEqual(yaml.safe_load(path.read_bytes()), expected)
                        locked = prepare_lock(resolve_experiment(path))
                        procedure = load_benchmark_runtime(locked, repo_root=ROOT)
                        self.assertEqual(procedure.procedure_id, 'stress')
                        image, = locked.plan.phases[-1].images
                        self.assertEqual(len(image.target_vm_ids), workers)
            self.assertEqual((root/'r07-cpu-strong-runc-w1.yaml').read_bytes(),
                             (root/'r07-cpu-weak-runc-w1.yaml').read_bytes())

    def test_ambiguous_mislabeled_or_unsupported_selections_never_generate_a_case(self):
        """Both scaling totals are valid framework inputs at two and four workers."""
        rows = json.loads((PROJECT/'cases.json').read_bytes())['cases']
        case_id = 'r07-cpu-strong-runc-w2'
        row, = (case for case in rows if case['id'] == case_id)
        for selection in ([], [row, row], [dict(row, pods_per_worker=8)],
                          [dict(row, workers=4)], [dict(row, scale='weak')],
                          [dict(row, runtime_filesystem='devmapper')]):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                cpu.experiment(case_id, selection)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'inputs'
            for name in ('../'+case_id, case_id+'0', 'r07-cpu-strong-kata-qemu-overlayfs-w2',
                         'r07-start-weak-runc-w2'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    cpu.generate(name, target)
            self.assertFalse(target.exists())
            path = cpu.generate(case_id, target)
            path.write_bytes(b'preserve')
            with self.assertRaises(FileExistsError):
                cpu.generate(case_id, target)
            self.assertEqual(path.read_bytes(), b'preserve')
