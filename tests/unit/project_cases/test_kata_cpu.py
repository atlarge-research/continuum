"""Resolve all eighteen R07 CPU labels, including the shared one-worker shapes."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit.test_stress_runtime import prepared


ROOT = Path(__file__).resolve().parents[3]
PROJECT = ROOT/'projects/kata-isolation'
SPEC = importlib.util.spec_from_file_location('kata_cpu', PROJECT/'cpu.py')
cpu = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cpu)


class KataCpuTests(unittest.TestCase):
    """Check study labels and totals independently of the benchmark's allowed shapes."""

    def test_all_cases_resolve_with_sibling_profiles_and_preserve_image_and_resources(self):
        """Check the three runtime profiles and the exact matched shapes independently."""
        for arm, runtime in [('runc', 'runc'), ('kata-qemu-overlayfs', 'kata-qemu'),
                             ('kata-fc-devmapper', 'kata-fc')]:
            with self.subTest(runtime=runtime):
                self._check_shapes(arm, runtime)

    def _check_shapes(self, arm, runtime):
        baseline = yaml.safe_load((PROJECT/'r07-cpu-runc-w1-p8.yaml').read_bytes())
        baseline['use']['software'] = f'kata-study-{runtime}-local'
        baseline['benchmark']['id'] = 'cpu-'+runtime
        baseline['benchmark']['config']['runtime'] = runtime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepared(root, runtime=runtime)
            for key, name in baseline['use'].items():
                (root/(key+'.yaml')).rename(root/(name+'.yaml'))
            for scale, totals in [('strong', (8, 8, 8)), ('weak', (8, 16, 32))]:
                for workers, total in zip((1, 2, 4), totals, strict=True):
                    case = f'r07-cpu-{scale}-{arm}-w{workers}'
                    with self.subTest(case=case):
                        path = cpu.generate(case, root)
                        self.assertEqual(path, root/(case+'.yaml'))
                        self.assertEqual(path.stat().st_mode & 0o077, 0)
                        expected = deepcopy(baseline)
                        cluster, = expected['infrastructure']['clusters']
                        cluster['resources']['vms']['count'] = workers+1
                        expected['benchmark']['config']['pods'] = total
                        raw = path.read_bytes()
                        self.assertTrue(raw.startswith(b'---\n'))
                        self.assertIn(b'  targets:\n    - infrastructure\n', raw)
                        self.assertIn(b'  clusters:\n    - id: cloud\n', raw)
                        self.assertEqual(yaml.safe_load(raw), expected)
                        vms = expected['infrastructure']['clusters'][0]['resources']['vms']
                        self.assertEqual(vms['spec']['cores'], 2)
                        self.assertEqual(raw, cpu.render(expected))
                        locked = prepare_lock(resolve_experiment(path))
                        runtimes = load_software_runtimes(locked.experiment, locked.plan,
                                                          repo_root=ROOT)
                        self.assertEqual(len(runtimes), 1)
                        procedure = load_benchmark_runtime(locked, repo_root=ROOT)
                        self.assertEqual(procedure.procedure_id, 'stress')
                        image, = locked.plan.phases[-1].images
                        self.assertEqual(len(image.target_vm_ids), workers)
            self.assertEqual((root/f'r07-cpu-strong-{arm}-w1.yaml').read_bytes(),
                             (root/f'r07-cpu-weak-{arm}-w1.yaml').read_bytes())

    def test_archive_cores_only_changes_the_one_separate_input(self):
        """Keep all 18 matched inputs, including two-worker strong QEMU, independent."""
        case = 'r07-cpu-strong-kata-qemu-overlayfs-w2'
        cases = json.loads((PROJECT/'cases.json').read_bytes())['cases']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for row in cases:
                if row['pass'] == 'cpu' and row['id'] != case:
                    with self.subTest(case=row['id']), self.assertRaises(ValueError):
                        cpu.generate(row['id'], root, archive_cores=True)
            self.assertFalse(list(root.iterdir()))
            default = cpu.generate(case, root)
            distinct = cpu.generate(case, root, archive_cores=True)
            self.assertEqual(distinct.name, case+'-archive-cores.yaml')
            self.assertEqual(distinct.read_bytes(),
                             default.read_bytes().replace(b'cores: 2', b'cores: 4'))
            with self.assertRaises(FileExistsError):
                cpu.generate(case, root, archive_cores=True)

    def test_ambiguous_mislabeled_or_unsupported_selections_never_generate_a_case(self):
        """Both scaling totals are valid framework inputs at two and four workers."""
        rows = json.loads((PROJECT/'cases.json').read_bytes())['cases']
        case_id = 'r07-cpu-strong-runc-w2'
        row, = (case for case in rows if case['id'] == case_id)
        for selection in ([], [row, row], [dict(row, pods_per_worker=8)],
                          [dict(row, workers=4)], [dict(row, scale='weak')],
                          [dict(row, runtime='kata-qemu')],
                          [dict(row, runtime_filesystem='devmapper')]):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                cpu.experiment(case_id, selection)
        fc = 'r07-cpu-strong-kata-fc-devmapper-w2'
        selected, = (case for case in rows if case['id'] == fc)
        with self.assertRaises(ValueError):
            cpu.experiment(fc, [dict(selected, runtime_filesystem='overlayfs')])
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'inputs'
            for name in ('../'+case_id, case_id+'0', 'r07-cpu-strong-kata-fc-overlayfs-w2',
                         'r07-cpu-strong-kata-qemu-devmapper-w2',
                         'r07-start-weak-runc-w2'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    cpu.generate(name, target)
            self.assertFalse(target.exists())
            path = cpu.generate(case_id, target)
            path.write_bytes(b'preserve')
            with self.assertRaises(FileExistsError):
                cpu.generate(case_id, target)
            self.assertEqual(path.read_bytes(), b'preserve')
