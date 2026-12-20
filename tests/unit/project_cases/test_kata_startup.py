"""Check the generated inputs against the R07 startup catalog and CLI."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit.test_mem_usage_runtime import PROJECT, ROOT, prepared

SPEC = importlib.util.spec_from_file_location('r07_startup', PROJECT/'startup.py')
startup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(startup)


class KataStartupTests(unittest.TestCase):
    """Keep the original image, software and quota while changing only the selected size."""

    def test_exact_weak_inputs_with_sibling_profiles(self):
        """Generate each case exclusively and exercise the real plan and runtime loaders."""
        for arm, runtime in (('runc', 'runc'), ('kata-qemu-overlayfs', 'kata-qemu'),
                             ('kata-fc-devmapper', 'kata-fc')):
            case = f'r07-start-weak-{arm}-w1'
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = startup.generate(case, root)
                self.assertEqual(path, root/(case+'.yaml'))
                self.assertEqual(path.stat().st_mode & 0o077, 0)
                template = PROJECT/f'r07-start-strong-{arm}-w1.yaml'
                expected = yaml.safe_load(template.read_bytes())
                cluster, = expected['infrastructure']['clusters']
                cluster['resources']['vms']['spec'].update(cores=4, memory_gb=16)
                expected['benchmark']['id'] = case
                expected['benchmark']['config'].update(pods=25, sleep_time=60)
                self.assertEqual(yaml.safe_load(path.read_bytes()), expected)
                self.assertEqual(path.read_bytes(), startup.render(expected))
                prepared(root, arm=runtime)
                for key, name in expected['use'].items():
                    rel = Path('.continuum/configs/profiles')/key/(name+'.yaml')
                    (root/rel).rename(root/rel.name)
                lock = prepare_lock(resolve_experiment(path))
                load_software_runtimes(lock.experiment, lock.plan, repo_root=ROOT)
                loader = load_benchmark_runtime(lock, repo_root=ROOT)
                self.assertEqual(loader.procedure_id, 'kube_startup')
                self.assertEqual(lock.experiment.benchmark.id, case)
                self.assertEqual(lock.experiment.benchmark.config['runtime'], runtime)
                with self.assertRaises(FileExistsError):
                    startup.generate(case, root)
                self.assertEqual(path.read_bytes(), startup.render(expected))

    def test_all_two_and_four_worker_cases_reach_ordinary_admission(self):
        """Check total parallelism, per-VM resources, sleep and all three image roles."""
        cases = json.loads((PROJECT/'cases.json').read_bytes())['cases']
        selected = [c for c in cases if c['pass'] == 'start' and c['workers'] > 1]
        self.assertEqual(len(selected), 13)
        for case in selected:
            arm, workers = case['runtime'], case['workers']
            archive = case['archived_configuration']
            with self.subTest(case=case['id']), TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = startup.generate(case['id'], root)
                options = {}
                if (arm, case['runtime_filesystem']) == ('kata-qemu', 'devmapper'):
                    options = {'profile': 'kata-study-kata-qemu-devmapper-local',
                               'runtime_filesystem': 'devmapper'}
                lock = prepared(root, arm=arm, case=path, **options)
                exp = lock.experiment
                load_software_runtimes(exp, lock.plan, repo_root=ROOT)
                load_benchmark_runtime(lock, repo_root=ROOT)
                self.assertEqual(exp.benchmark.id, case['id'])
                self.assertEqual(exp.benchmark.config['pods'], workers*case['pods_per_worker'])
                self.assertEqual(exp.benchmark.config['sleep_time'], archive['sleep_time'])
                expected = workers == 2 and case['scale'] == 'strong'
                self.assertIs(exp.benchmark.config.get('phase_capture'), True if expected else None)
                self.assertEqual(len(exp.infrastructure.resources), workers+1)
                for guest in exp.infrastructure.resources:
                    self.assertEqual((guest.spec.cores, guest.spec.memory_gb, guest.spec.cpu_quota),
                                     (archive['vcpus_per_vm'], archive['memory_gib_per_vm'], 1))
                targets = tuple(range(2, workers+2))
                images = {i.role: i.target_vm_ids for i in lock.plan.image_declarations}
                self.assertEqual(images['worker'], targets)
                self.assertEqual(images['pause'], (1, *targets))
                if arm != 'runc':
                    self.assertEqual(images['jaeger'], targets)

    def test_checked_in_strong_inputs_are_never_generated(self):
        """Check each tracked shape without serializing its original YAML again."""
        cases = json.loads((PROJECT/'cases.json').read_bytes())['cases']
        for arm in startup.ARMS:
            label = f'r07-start-strong-{arm}-w1'
            with self.subTest(case=label):
                row, document = startup.select(label, cases)
                self.assertIsNone(document)
                self.assertEqual(row['pods_per_worker'], 100)
                with self.assertRaisesRegex(ValueError, 'checked-in'):
                    startup.experiment(label, cases)

    def test_catalog_disagreements_and_unsupported_labels_are_rejected(self):
        """Reject a label that disagrees with any of its execution inputs."""
        cases = json.loads((PROJECT/'cases.json').read_bytes())['cases']
        case = 'r07-start-weak-kata-qemu-overlayfs-w1'
        row, = (r for r in cases if r['id'] == case)
        for entries in ([], [row, row]):
            with self.assertRaises(ValueError):
                startup.experiment(case, entries)
        for label in ('r07-start-strong-kata-qemu-overlayfs-w1', case.replace('w1', 'w2'),
                      case.replace('overlayfs', 'devmapper'), '../'+case):
            with self.subTest(label=label), self.assertRaises(ValueError):
                startup.experiment(label, [dict(row, id=label)])
        for key, value in (('workers', True), ('scale', 'strong'), ('runtime', 'runc'),
                           ('runtime_filesystem', 'devmapper'), ('pods_per_worker', 25.0),
                           ('vcpus_per_vm', 8), ('memory_gib_per_vm', 64), ('sleep_time', 180),
                           ('resource_manager', 'kubecontrol'), ('application', 'empty'),
                           ('cpu_pin', False), ('declared_runtime_filesystem', None)):
            changed = deepcopy(row)
            target = changed if key in row else changed['archived_configuration']
            target[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                startup.experiment(case, [changed])
