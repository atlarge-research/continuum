"""Kata VMM, shim and snapshot evidence for 100 sleeping application Pods."""

# pylint: disable=missing-function-docstring
from functools import partial
from types import SimpleNamespace
import unittest
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks.empty.descriptor import IMAGE_PIN
from modules.benchmarks.empty_kata import devmapper, runtime as kata
from modules.benchmarks.kube_sleep_cache import Worker as SleepWorker
from modules.benchmarks.mem_usage import bindings
from modules.benchmarks.mem_usage.workload import MemoryRun
from tests.unit import test_stress_firecracker as fc
from tests.unit import test_stress_kata as qemu
from tests.unit.test_mem_usage_bindings import PAUSE, Worker, measured_pods


class KataWorker(Worker):
    """Use the sleep workload's CRI specs and the two Kata runtime transports."""

    def __init__(self, run, pods, pause=PAUSE):
        super().__init__(run, pods, pause)
        self.table = b'TASK PID STATUS\n'
        self.devmapper = run.snapshotter == 'devmapper'
        self.configuration = fc.CONFIG if run.runtime == 'kata-fc' else qemu.CONFIG
        if run.runtime == 'kata-qemu' and self.devmapper:
            self.configuration += b'sandbox_cgroup_only=true\n'
        self.devices = 0
        self.native = []
        engine = 'io.containerd.'+run.runtime+'.v2'
        routes = self.config['config']['containerd']['runtimes']
        routes['kata-qemu'] = {'runtimeType': qemu.KATA, 'snapshotter': ''}
        routes[run.runtime] = {'runtimeType': engine, 'options': None,
            'snapshotter': 'devmapper' if self.devmapper else '', 'runtimePath': '',
            'runtimeEngine': '', 'runtimeRoot': '', 'baseRuntimeSpec': ''}
        worker = SimpleNamespace(warming=False, runtime=run.runtime, reference=run.reference,
                                 hosts={'worker': SimpleNamespace(uuid=run.boot)})
        for index, pod in enumerate(pods):
            cid, _ = self.pairs[pod['metadata']['uid']]
            row = self.rows[cid]
            pid = 1500+2*index
            for source, container in ((row[0], row[3]), (row[1], row[2])):
                source['info'].update(runtimeType=engine, runtimeOptions=None, pid=pid,
                                      snapshotter=run.snapshotter)
                container.update(Runtime={'Name': engine, 'Options': None},
                                 Snapshotter=run.snapshotter)
            row[1]['info']['runtimeHandler'] = row[1]['status']['runtimeHandler'] = run.runtime
            row[4:6] = qemu.replies(worker, dict(pod, spec={'nodeName': 'worker'}), pid)[4:6]
            for role in ('shim', 'vmm'):
                process = row[5][role]
                process['executable_sha256'] = run.hashes[process['executable']]
            self.table += row[4].partition(b'\n')[2]

    def drift(self, *args, **kwargs):
        response = self.command(*args, **kwargs)
        if len(self.batches) == 1:
            if self.devmapper:
                self.devices = 0
            else:
                self.configuration = qemu.CONFIG+b'\n'
        return response

    def command(self, guest, arguments, *, payload=None, timeout=30):
        run = self.run
        program = (kata.trace.BINDINGS,)
        if self.devmapper:
            program = devmapper.batch_program(run.software_owner, run.worker.uuid,
                                              runtime=run.runtime)
        python = ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c')
        if guest is run.worker and arguments == python+program and timeout == 45:
            cids = decode_json(payload)['cids']
            self.batches.append(cids)
            data = [self.rows[cid] for cid in cids]
            if self.devmapper:
                owner = SimpleNamespace(kata=SimpleNamespace(owner=run.software_owner))
                doc, _, self.native = fc.firecracker_batch(owner, guest, data, start=self.devices)
                self.devices += len(data)
            else:
                doc, _, self.native = qemu.batch(guest, data)
            doc['boot_id'] = run.boot
            doc['configuration'] = qemu.encoded(self.configuration)
            return canonical_json(doc)
        if guest is run.worker and arguments == python+(kata.trace.NATIVE,):
            assert decode_json(payload) == {'pids': [self.rows[cid][0]['info']['pid']
                                                    for cid in self.batches[-1]]}
            return canonical_json(self.native)
        return super().command(guest, arguments, payload=payload, timeout=timeout)


def fixture(arm='kata-qemu'):
    pods = measured_pods()
    hashes = {**qemu.HASHES, kata.FC_EXECUTABLE: kata.FIRECRACKER_SHA256}
    run = SimpleNamespace(worker=SimpleNamespace(uuid=str(UUID(int=3))), runtime=arm,
        boot=str(UUID(int=1)), config_digest=IMAGE_PIN['config_digest'], reference='pinned',
        request={'spec': {'parallelism': 100}},
        snapshotter='devmapper' if arm == 'kata-fc' else 'overlayfs',
        cache={'container_id': 'a'*64, 'sandbox_id': 'b'*64, 'pod_uid': str(UUID(int=2))},
        hashes=hashes, software_owner='software.module:stock')
    worker = KataWorker(run, pods)
    state = SleepWorker(run.worker, run.boot, kata.configuration_digest(worker.configuration, arm))
    run.check_measured = partial(MemoryRun.check_measured, run)
    run.command = worker.command
    run.cids = set(worker.rows)
    run.sids = set(worker.shims)
    return pods, worker, bindings.KataBindings(run, state, PAUSE)


class KataMemoryBindingTests(unittest.TestCase):
    """Require one current VMM and parent, with each recorded generation retired."""

    def test_both_runtimes_have_100_pairs_and_200_processes(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm):
                pods, worker, proof = fixture(arm)
                proof.verify(pods, worker.pairs)
                self.assertEqual(list(map(len, worker.batches)), [8]*12+[4])
                self.assertEqual(len(proof.generations), 200)
                with self.assertRaisesRegex(ValueError, 'task still present'):
                    proof.verify_absence()
                self.assertEqual(worker.absences, proof.generations)
                worker.absences.clear()
                worker.cleaned = True
                proof.verify_absence()
                self.assertEqual(worker.absences, proof.generations)
                self.assertEqual({row['pid'] for row in worker.absences}, set(range(1499, 1699)))
                self.assertEqual(len(worker.absences), 200)
                worker.live.add(1697)
                with self.assertRaisesRegex(ValueError, 'absence'):
                    proof.verify_absence()

    def test_reboot_during_cleanup_rejects_all_later_groups(self):
        pods, worker, proof = fixture()
        proof.verify(pods, worker.pairs)
        worker.cleaned = True
        proof.worker.boot = worker.run.boot = str(UUID(int=999))
        with self.assertRaisesRegex(ValueError, 'absence'):
            proof.verify_absence()
        self.assertEqual(worker.absences, proof.generations)

    def test_selected_route_must_match(self):
        for change in ({'runtimeType': fc.ENGINE}, {'runtimePath': '/other'},
                       {'options': {}}, {'snapshotter': 'devmapper'}, None):
            pods, worker, proof = fixture()
            selected = worker.config['config']['containerd']['runtimes']['kata-qemu']
            if change is None:
                del selected['options']
            else:
                selected.update(change)
            with self.subTest(change=change), self.assertRaises((ValueError, KeyError)):
                proof.verify(pods, worker.pairs)
            self.assertFalse(worker.batches)

    def test_bad_process_generation_keeps_valid_siblings_for_cleanup(self):
        for role, key, value in (('shim', 'start_ticks', True), ('shim', 'start_ticks', 2**63),
                                 ('vmm', 'start_ticks', 2**63), ('shim', 'pid', 2**31),
                                 ('vmm', 'pid', 2**31)):
            with self.subTest(role=role, key=key, value=value):
                pods, worker, proof = fixture()
                native = worker.rows['0'*64][5]
                missing = native[role]['pid']
                native[role][key] = value
                if role == 'shim' and key == 'pid':
                    native['vmm']['ppid'] = value
                with self.assertRaisesRegex(ValueError, 'Incomplete or reused'):
                    proof.verify(pods, worker.pairs)
                worker.cleaned = True
                with self.assertRaisesRegex(ValueError, 'coverage'):
                    proof.verify_absence()
                self.assertEqual({row['pid'] for row in worker.absences},
                                 set(range(1499, 1515))-{missing})

    def test_noninteger_vmm_parent_rejects_the_join_but_retains_both_generations(self):
        pods, worker, proof = fixture()
        worker.rows['0'*64][5]['vmm']['ppid'] = 1499.0
        with self.assertRaisesRegex(ValueError, 'parent'):
            proof.verify(pods, worker.pairs)
        worker.cleaned = True
        with self.assertRaisesRegex(ValueError, 'coverage'):
            proof.verify_absence()
        self.assertEqual({row['pid'] for row in worker.absences}, set(range(1499, 1515)))

    def test_changed_boot_or_executable_or_pid_never_proves_the_batch(self):
        for path, replacement in ((('boot_id',), str(UUID(int=8))),
                                  (('shim', 'executable_sha256'), '0'*64),
                                  (('vmm', 'ppid'), 1499),
                                  (('vmm', 'pid'), 1500),
                                  (('kvm_fds',), ['anon_inode:kvm-vm'])):
            pods, worker, proof = fixture()
            native = worker.rows[f'{8:064x}'][5]
            target = native if len(path) == 1 else native[path[0]]
            target[path[-1]] = replacement
            with self.subTest(path=path), self.assertRaises(ValueError):
                proof.verify(pods, worker.pairs)
            worker.cleaned = True
            with self.assertRaisesRegex(ValueError, 'coverage'):
                proof.verify_absence()
            self.assertIn(1530, {row['pid'] for row in worker.absences})

    def test_cannot_reuse_a_shim_across_groups(self):
        pods, worker, proof = fixture()
        native = worker.rows[f'{8:064x}'][5]
        native['shim']['pid'] = native['vmm']['ppid'] = 1499
        with self.assertRaises(ValueError):
            proof.verify(pods, worker.pairs)

    def test_changed_workload_snapshot_and_kata_options(self):
        for path, value in (((0, 'info', 'runtimeOptions'), {}),
                            ((0, 'info', 'runtimeSpec', 'process', 'args'), ['sleep', '2']),
                            ((1, 'info', 'runtimeHandler'), ''),
                            ((2, 'Runtime', 'Options'), {}),
                            ((7, 'Kind'), 'Committed')):
            pods, worker, proof = fixture()
            target = worker.rows['0'*64]
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                proof.verify(pods, worker.pairs)

    def test_configuration_or_device_drift_across_groups(self):
        for arm in ('kata-qemu', 'kata-fc'):
            pods, worker, proof = fixture(arm)
            worker.run.command = worker.drift
            reason = 'device' if arm == 'kata-fc' else 'configuration'
            with self.subTest(arm=arm), self.assertRaisesRegex(ValueError, reason):
                proof.verify(pods, worker.pairs)

    def test_pool_identity_cannot_change_even_with_a_valid_receipt(self):
        pods, worker, proof = fixture('kata-fc')

        def command(guest, arguments, **kwargs):
            raw = worker.command(guest, arguments, **kwargs)
            if devmapper.BINDINGS in arguments and len(worker.batches) == 2:
                doc = decode_json(raw)
                record = doc['pool'][0]
                pool = fc.parsed(record)
                pool['receipt']['files']['meta']['inode'] = 9999
                pool['loops']['meta']['backing_inode'] = 9999
                record['stdout'] = qemu.encoded(pool)
                return canonical_json(doc)
            return raw

        worker.run.command = command
        with self.assertRaisesRegex(ValueError, 'pool changed'):
            proof.verify(pods, worker.pairs)
        self.assertEqual(len(proof.generations), 32)

    def test_returned_order_and_task_pid_are_independent_requirements(self):
        pods, worker, proof = fixture()
        worker.table = worker.table.replace(b' 1500 RUNNING', b' 7900 RUNNING')
        with self.assertRaisesRegex(ValueError, 'PID differ'):
            proof.verify(pods, worker.pairs)
        pods, worker, proof = fixture()
        first, second = worker.rows['0'*64], worker.rows[f'{1:064x}']
        first[5], second[5] = second[5], first[5]
        with self.assertRaisesRegex(ValueError, 'VMM'):
            proof.verify(pods, worker.pairs)
        self.assertEqual(len(proof.generations), 16)

    def test_final_replacement_cannot_pass_cleanup_with_200_records(self):
        for role, pid, missing in (('vmm', 2500, 1698), ('shim', 1499, 1697)):
            with self.subTest(role=role):
                pods, worker, proof = fixture()
                last = worker.rows[f'{99:064x}'][5]
                last[role]['pid'] = pid
                if role == 'shim':
                    last['vmm']['ppid'] = pid
                with self.assertRaises(ValueError):
                    proof.verify(pods, worker.pairs)
                worker.cleaned = True
                worker.live.add(missing)
                with self.assertRaisesRegex(ValueError, 'coverage'):
                    proof.verify_absence()
                self.assertEqual(len(worker.absences), 200)
                self.assertNotIn(missing, {row['pid'] for row in worker.absences})
