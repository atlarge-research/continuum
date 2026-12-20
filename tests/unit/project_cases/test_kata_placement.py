"""Join moved R07 measurements to the original QEMU placement observations."""

# pylint: disable=missing-function-docstring,protected-access
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from infrastructure.qemu import qemu
from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.analysis import sha
from modules.infrastructure.qemu import cpu_affinity
from modules.infrastructure.qemu.placement import place_resources, HostCapacity
from tests.unit.project_cases import test_kata_cpu_results as cpu
from tests.unit.project_cases import test_kata_memory_results as memory
from tests.unit.project_cases import test_kata_startup_results as startup
from tests.unit.test_stress_inputs import replace_artifact


placement = cpu.results.results.project_module('placement')
MACHINE = 'a'*32


def _cpu_result(root):
    path = cpu._moved(root)
    result = decode_json((path/'result.json').read_bytes())
    invocation = decode_json((path/'invocation.json').read_bytes())
    invocation['owners'][0]['machine_id'] = MACHINE
    replace_artifact(path, result, 'infrastructure.invocation', canonical_json(invocation)+b'\n')
    (path/'result.json').write_bytes(canonical_json(result)+b'\n')
    return path, result


def _masks(pins):
    return [line for n, cpu_id in enumerate(pins) for line in
            (f'VCPU: {n}', 'CPU Affinity: '+'-'*cpu_id+'y'+'-'*(39-cpu_id))]


def _observe(root, inputs):
    """Use the framework writer with inert guest transports and disjoint physical cores."""
    resources = inputs.experiment.infrastructure.resources
    host = HostCapacity('local', tuple(range(1, 40, 2)))
    rows = place_resources(resources, [host], cpu_pin=True)
    guests, domains, replies = [], [], {}
    images = Path(inputs.experiment.provider.config['base_path'])/'.continuum/images'
    for guest, row in zip((inputs.controller, *inputs.workers), rows, strict=True):
        guests.append(SimpleNamespace(name=guest.name, placement=row))
        disks = str(images/(guest.name+'.qcow2')), str(images/f'user_data_{guest.name}.img')
        domains.append(qemu.BoundDomain('local', guest.uuid, guest.name, disks))
        replies[guest.uuid] = _masks(row.cpu_pins)

    def capture(_config, argv, **_kwargs):
        scheduler = ['Scheduler: posix', 'vcpu_period: 100000', 'vcpu_quota: 100000']
        return [(scheduler if 'schedinfo' in argv else replies[argv[-1]], [])]

    config = {'tmp_dir': str(root/'tmp'), 'infrastructure': {'cpu_pin': True},
              '_qemu_guard_check': lambda: None}
    owner = SimpleNamespace(name='local', process_on_owner=capture)
    launch = SimpleNamespace(config=config, owners=[owner], guests=guests)
    with patch.object(qemu, 'verify_bound_domains'):
        cpu_affinity.observe(launch, domains)
        cpu_affinity.observe(launch, domains)
    topology = root/'host.txt'
    topology.write_text(MACHINE+'\n# CPU,Core,Socket,Online\n'+''.join(
        f'{i},{i%20},{i//20},Y\n' for i in range(1, 40, 2)))
    return topology, root/'cpu_affinity.jsonl'


def _pin(path):
    return path, sha(path.read_bytes())


class PlacementReplayTests(unittest.TestCase):
    """Match every supported study to native observations from the QEMU writer."""

    def test_native_observations_follow_all_three_replays(self):
        for name, reader, build in (('cpu', cpu.results, _cpu_result),
                                    ('memory', memory.memory, memory._moved),
                                    ('startup', startup.study, startup._moved)):
            with self.subTest(study=name), TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, result = build(root)
                inputs = reader.verified_inputs(path)[0]
                host, log = _observe(root, inputs)
                output = root/'placement'
                placement.render(name, path, _pin(host), _pin(log), output)
                raw = (output/'placement.json').read_bytes()
                report = decode_json(raw)
                self.assertEqual(report['run_id'], result['run_id'])
                self.assertEqual(report['canonical_result_sha256'], _pin(path/'result.json')[1])
                self.assertEqual(report['host_sha256'], sha(MACHINE.encode()))
                self.assertEqual(report['affinity_sha256'], _pin(log)[1])
                self.assertEqual(report['topology_sha256'], _pin(host)[1])
                self.assertNotIn(MACHINE.encode(), raw)
                self.assertEqual(len(report['observations']), 2)
                self.assertFalse(report['scientific_qualified'])
                self.assertEqual([g['uuid'] for g in report['guests']],
                                 [inputs.controller.uuid, *(w.uuid for w in inputs.workers)])
                self.assertEqual([cpu_id for g in report['guests'] for cpu_id in g['pins']],
                                 list(range(1, 13 if name == 'cpu' else 33, 2)))
                with self.assertRaises((FileExistsError, ValueError)):
                    placement.render(name, path, _pin(host), _pin(log), output)
                self.assertEqual((output/'placement.json').read_bytes(), raw)


class AffinityEvidenceTests(unittest.TestCase):
    """Treat the topology and affinity files as independent external inputs."""

    def setUp(self):
        # enterContext releases the private fixture even if construction fails.
        # pylint: disable=consider-using-with
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path, _ = _cpu_result(self.root)
        self.inputs = cpu.results.verified_inputs(self.path)[0]
        self.host, self.log = _observe(self.root, self.inputs)
        self.raw = self.host.read_bytes()
        self.rows = [decode_json(line) for line in self.log.read_bytes().splitlines()]

    def _verify(self, rows, host=None):
        data = b''.join(canonical_json(row)+b'\n' for row in rows)
        return placement.observations(self.inputs, self.raw if host is None else host, data)

    def test_either_guest_or_its_native_command_can_be_wrong(self):
        self._verify(self.rows)
        for modify in (
                lambda q: q.update(vm_id=True),
                lambda q: q.update(owner_id='other'),
                lambda q: q.update(uuid=self.inputs.workers[0].uuid),
                lambda q: q.update(name=self.inputs.workers[0].name),
                lambda q: q['disks'].reverse(),
                lambda q: q['argv'].pop(),
                lambda q: q.update(stderr='warning'),
                lambda q: q.update(planned_pins=[True, 3]),
                lambda q: q.update(stdout=q['stdout'].replace('-y-', '--y', 1)),
                lambda q: q['observed_masks'].update({'0': [True]}),
                lambda q: q['scheduler'].update(status='failed'),
                lambda q: q['scheduler']['argv'].remove('--live'),
                lambda q: q['scheduler'].update(stderr='warning'),
                lambda q: q['scheduler']['observed'].update(vcpu_quota=100000.0),
                lambda q: q['scheduler']['expected'].update(vcpu_period=0),
                lambda q: q['scheduler'].update(stdout='Scheduler: posix')):
            rows = deepcopy(self.rows)
            modify(rows[-1]['queries'][0])
            with self.subTest(change=modify), self.assertRaises(ValueError):
                self._verify(rows)

    def test_incomplete_overlapping_or_failed_rows_are_never_filtered(self):
        a, b = self.rows
        for rows in ([b], [b, a], [a, b, dict(b, status='failed')],
                     [a, dict(b, started_ns=a['started_ns'])],
                     [dict(a, status='failed'), b], [a, dict(b, error='failed')],
                     [dict(a, queries=a['queries'][:-1]), b],
                     [a, dict(b, queries=[a['queries'][0]]*3)]):
            with self.assertRaises(ValueError):
                self._verify(rows)

    def test_host_or_online_physical_core_mismatch(self):
        for original, changed in ((MACHINE, 'b'*32), ('11,11,0,Y', '11,1,0,Y'),
                                  ('5,5,0,Y', '5,5,0,N'), ('5,5,0,Y', '1,5,0,Y'),
                                  ('5,5,0,Y', '5,5,0,unknown')):
            with self.subTest(override=changed), self.assertRaises(ValueError):
                self._verify(self.rows, self.raw.replace(original.encode(), changed.encode()))

    def test_coherent_pin_drift_and_equivalent_quota_ratio_do_not_pass(self):
        rows = deepcopy(self.rows)
        changed = rows[-1]['queries'][2]
        changed.update(planned_pins=[9, 13], observed_masks={'0': [9], '1': [13]},
                       stdout='\n'.join(_masks([9, 13])))
        with self.assertRaises(ValueError):
            self._verify(rows)
        rows = deepcopy(self.rows)
        for entry in rows:
            scheduler = entry['queries'][1]['scheduler']
            scheduler['stdout'] = scheduler['stdout'].replace('100000', '50000')
            for key in ('expected', 'observed'):
                scheduler[key].update(vcpu_period=50000, vcpu_quota=50000)
        with self.assertRaises(ValueError):
            self._verify(rows)

    def test_wrong_digest_link_or_changed_result_never_writes_placement(self):
        output = self.root/'output'
        link = self.root/'alias'
        link.symlink_to(self.host)
        for evidence in ((self.host, '0'*64), _pin(link)):
            with self.assertRaises(ValueError):
                placement.render('cpu', self.path, evidence, _pin(self.log), output)
            self.assertFalse(output.exists())
        (self.path/'benchmark/commands.jsonl').write_bytes(b'wrong')
        with self.assertRaises((OSError, ValueError)):
            placement.render('cpu', self.path, _pin(self.host), _pin(self.log), output)
        self.assertFalse(output.exists())
