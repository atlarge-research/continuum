"""Verify moved startup measurements against native commands and owner clock boundaries."""

# pylint: disable=missing-function-docstring
from base64 import b64decode, b64encode
from copy import deepcopy
from functools import partialmethod
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import execution, kube_sleep, result_bundle
from modules.benchmarks.analysis import sha
from modules.benchmarks.empty import trace
from modules.benchmarks.empty_kata import cgroups, devmapper, runtime as kata
from modules.benchmarks.kube_sleep_replay import StoredWorkerMixin
from modules.benchmarks.kube_sleep_runtime import WorkerProcedure
from modules.benchmarks.kube_startup import workload
from modules.benchmarks.kube_startup.replay import replay
from tests.unit.test_kube_startup_runtime import KATA_LOG, StartupWire
from tests.unit.test_mem_usage_replay import MovedResult
from tests.unit.test_stress_inputs import RUN_ID, replace_artifact


class PagedWire(StartupWire):
    """Return the last measured Pod on a continuation page of the first complete poll."""

    remainder = None

    def _read_api(self, args):
        if self.remainder:
            assert args[:2] == ('get', '--raw') and args[2].endswith('&continue=next')
            reply, self.remainder = self.remainder, None
            return reply
        reply = super()._read_api(args)
        if self.active == self.group.job and self.lists == 2 and reply['kind'] == 'PodList':
            self.remainder = {**reply, 'items': reply['items'][-1:]}
            reply['items'] = reply['items'][:-1]
            reply['metadata'] = {**reply['metadata'], 'continue': 'next'}
        return reply


class StartupReplayTests(MovedResult):
    """Keep the original timing proof and use the startup reader for every substitution."""

    reader = staticmethod(replay)

    def setUp(self):
        # pylint: disable-next=consider-using-with
        home = self.enterContext(TemporaryDirectory())
        self.move(PagedWire(Path(home), shared=True))
        self.clock = decode_json(self.raw('owner-clock.json'))
        report = self.reader(self.root)
        self.assertEqual(report['status'], 'startup_observation_verified', report)
        self.assertEqual(report['native_commands'], len(self.commands))
        self.assertEqual(canonical_json(report['measurement']), self.raw('startup.json'))

    def test_exact_paged_poll_and_both_registry_modes_without_transport_or_writes(self):
        last = self.clock['intervals'][-1]
        self.assertEqual(last['last_command'], last['first_command']+1)
        self.assertEqual(self.result['metrics']['startup.observed_ns'], 10**9)
        self.assertEqual(self.result['metrics']['startup.poll_width_ns'], 875000000)
        with TemporaryDirectory() as home:
            wire = StartupWire(Path(home))
            wire.publish()
            root = wire.root.rename(Path(home)/'renamed')
            with (patch.object(execution, 'capture', side_effect=AssertionError),
                  patch.object(kube_sleep.time, 'sleep', side_effect=AssertionError),
                  patch.object(workload.StartupRun, 'stamp', side_effect=AssertionError),
                  patch.object(workload.StartupRun, 'save', side_effect=AssertionError)):
                for directory in (root, self.root):
                    report = replay(directory)
                    self.assertEqual(report['status'], 'startup_observation_verified', report)
                    self.assertFalse(report['scientific_qualified'])
                    self.assertEqual(report['run_id'], RUN_ID)
                    self.assertEqual(len(report['measurement']['pairs']), 100)
                    self.assertEqual(canonical_json(report['measurement']),
                                     (directory/'benchmark/startup.json').read_bytes())

    def test_clock_must_match_submission_and_every_complete_list(self):
        rows = self.clock['intervals']
        for change in ({'clock': 'CLOCK_REALTIME'}, {'intervals': rows[:-1]},
                       {'intervals': rows+[rows[-1]]}, {'intervals': rows*61}):
            with self.subTest(change=list(change)):
                self.reject('owner-clock.json', canonical_json({**self.clock, **change}))
        for index, key, value in ((0, 'first_command', rows[0]['first_command']-1),
                                  (2, 'last_command', rows[-1]['first_command']),
                                  (0, 'before_ns', True), (2, 'before_ns', 1.0),
                                  (1, 'after_ns', rows[1]['after_ns']+1),
                                  (2, 'after_ns', rows[0]['before_ns']+180*10**9)):
            with self.subTest(index=index, key=key):
                altered = deepcopy(self.clock)
                altered['intervals'][index][key] = value
                self.reject('owner-clock.json', canonical_json(altered))

    def test_workload_and_timer_are_replayed_from_native_replies(self):
        first, incomplete, complete = self.clock['intervals']
        role = f"command-{first['first_command']:04d}.stdin"
        request = decode_json(self.raw(role))
        app, = request['spec']['template']['spec']['containers']
        app['resources']['requests']['cpu'] = '40m'
        self.reject(role, canonical_json(request))
        role = f"command-{incomplete['first_command']:04d}.stdout"
        rows = decode_json(self.raw(role))
        rows['items'].pop()
        self.reject(role, canonical_json(rows))
        role = f"command-{complete['last_command']:04d}.stdout"
        reply = decode_json(self.raw(role))
        changed = deepcopy(reply)
        changed['metadata']['resourceVersion'] = 'other'
        self.reject(role, canonical_json(changed))
        pod, = reply['items']
        app, = pod['status']['containerStatuses']
        app['state']['running']['startedAt'] = '2026-01-01T10:00:01Z'
        self.reject(role, canonical_json(reply))

    def test_ready_records_processes_and_removal_must_support_the_observation(self):
        role = self.stream('get', '--raw', index=-3)
        reply = decode_json(self.raw(role))
        self.assertEqual(len(reply['items']), 100)
        reply['items'][0]['status']['containerStatuses'][0]['ready'] = False
        self.reject(role, canonical_json(reply))
        role = self.stream('delete', '--raw', index=-1, suffix='stdin')
        removal = decode_json(self.raw(role))
        removal['preconditions']['uid'] = RUN_ID
        self.reject(role, canonical_json(removal))
        role = self.commands[-1]['receipt']+'.stdout'
        self.reject(role, canonical_json({**decode_json(self.raw(role)), 'alive': [900]}))

    def test_grouped_task_protocol_requests_and_order_are_bound(self):
        protocol = decode_json(self.raw('protocol.json'))
        self.assertEqual(protocol.pop('runc_tasks_per_read'), 20)
        self.reject('protocol.json', canonical_json(protocol))
        for value in (19, 20.0):
            changed = {**protocol, 'runc_tasks_per_read': value}
            self.reject('protocol.json', canonical_json(changed))
        reads = [r['receipt'] for r in self.commands if r['argv'][-1] == trace.PROCESSES]
        self.assertEqual(len(reads), 10)
        role = reads[-1]+'.stdin'
        pids = decode_json(self.raw(role))['pids']
        self.reject(role, canonical_json({'pids': pids[::-1]}))
        role = reads[-1]+'.stdout'
        rows = decode_json(self.raw(role))
        self.assertEqual([row['host_pid'] for row in rows], pids)
        for changed in (rows[:-1], rows+[rows[-1]], rows[::-1]):
            self.reject(role, canonical_json(changed))
        scope = rows[0]['cgroup']
        other = rows[2]['cgroup'].rsplit('/', 1)[0]+'/'+scope.rsplit('/', 1)[1]
        for changed in (other, scope.replace('burstable', 'besteffort'),
                        scope.replace('.scope', '-other.scope'), '0::/other.scope\n'+scope):
            self.reject(role, canonical_json([{**rows[0], 'cgroup': changed}, *rows[1:]]))
        rows[0]['executable_sha256'] = '1'*64
        self.reject(role, canonical_json(rows))

    def test_moved_scalar_protocol_keeps_the_original_native_program(self):
        with TemporaryDirectory() as home:
            scalar = partialmethod(WorkerProcedure.prepare, grouped=False)
            with patch.object(WorkerProcedure, 'prepare', scalar):
                self.move(StartupWire(Path(home), small=True))
            self.assertNotIn('runc_tasks_per_read', decode_json(self.raw('protocol.json')))
            digest = '758d4032517a198bb060a8f101f5e79f04b87814917cb8761d32f1a9750d8c16'
            reads = [r['receipt'] for r in self.commands if sha(r['argv'][-1].encode()) == digest
                     and decode_json(self.raw(r['receipt']+'.stdin'))['action'] == 'process']
            self.assertEqual(len(reads), 50)
            report = replay(self.root)
            self.assertEqual(report['status'], 'startup_observation_verified', report)
            role = reads[0]+'.stdout'
            native = decode_json(self.raw(role))
            self.reject(role, canonical_json({**native, 'executable_sha256': '1'*64}))
            short = '0::/'+native['cgroup'].rsplit('/', 1)[1]
            self.reject(role, canonical_json({**native, 'cgroup': short}))

    def test_derived_results_and_summary_are_recomputed(self):
        for role in ('protocol.json', 'startup.json', 'process-cleanup.json'):
            with self.subTest(role=role):
                doc = decode_json(self.raw(role))
                key = {'protocol.json': 'poll_seconds', 'startup.json': 'observed_ns',
                       'process-cleanup.json': 'generations'}[role]
                doc[key] += 1
                self.reject(role, canonical_json(doc))
        for field, key in (('metrics', 'startup.poll_width_ns'), ('counts', 'pods.running'),
                           ('resolved_inputs', 'sleep_time')):
            changed = deepcopy(self.result)
            changed[field][key] += 1
            (self.root/'result.json').write_bytes(canonical_json(changed)+b'\n')
            with self.subTest(field=field):
                self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
                self.assertEqual(replay(self.root)['status'], 'held')

    def test_preloading_clock_data_does_not_count_as_regenerating_it(self):
        save = StoredWorkerMixin.save

        def skip_clock(run, name, raw):
            if name == 'owner-clock.json':
                return raw
            return save(run, name, raw)

        with patch.object(StoredWorkerMixin, 'save', skip_clock):
            report = replay(self.root)
        self.assertEqual(report['status'], 'held')
        self.assertIn('regeneration', report['reason'])
        self.assertNotIn('measurement', report)

    def test_cleanup_failure_with_full_clock_evidence_provides_no_measurement(self):
        changed = deepcopy(self.result)
        changed['workload_cleanup'] = {'status': 'failed', 'detail': 'failed'}
        changed['acceptance']['passed'] = False
        (self.root/'result.json').write_bytes(canonical_json(changed))
        self.assertFalse(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        with patch.object(workload.StartupRun, 'create', side_effect=AssertionError):
            report = replay(self.root)
        self.assertEqual(report['status'], 'held')
        self.assertNotIn('measurement', report)


class SmallStartupReplayTests(MovedResult):
    """Recover the small workload from the lock before validating the cache and native pairs."""

    reader = staticmethod(replay)

    def test_paged_small_runs_verify_node_sizing_and_every_native_batch(self):
        for arm in ('runc', 'kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm), TemporaryDirectory() as tmp:
                self.move(PagedWire(Path(tmp), arm=arm, small=True))
                report = replay(self.root)
                self.assertEqual(report['status'], 'startup_observation_verified', report)
                self.assertEqual(len(report['measurement']['pairs']), 25)
                self.assertEqual(canonical_json(report['measurement']), self.raw('startup.json'))
                role = self.stream('get', 'nodes', index=-1)
                nodes = decode_json(self.raw(role))
                nodes['items'][0]['status']['capacity']['cpu'] = '8'
                self.reject(role, canonical_json(nodes))
                role = self.stream('ps', index=-2)
                cri = decode_json(self.raw(role))
                self.assertEqual(len(cri['containers']), 25)
                cri['containers'][-1]['podSandboxId'] = cri['containers'][0]['podSandboxId']
                self.reject(role, canonical_json(cri))
                removals = []
                for row in self.commands:
                    role = row['receipt']+'.stdin'
                    if role in self.result['artifacts']:
                        request = decode_json(self.raw(role))
                        if isinstance(request, dict) and request.get('action') == 'gone':
                            removals.append((role, request['processes']))
                self.assertEqual([len(group) for _, group in removals],
                                 [30, 30, 15] if arm == 'runc' else [30, 20])
                role, last = removals[-1]
                last[-1]['start_ticks'] += 1
                self.reject(role, canonical_json({'action': 'gone', 'processes': last}))


class KataStartupReplayTests(MovedResult):
    """The moved reader verifies the archived application and each active Kata generation."""

    reader = staticmethod(replay)

    def cache_binding(self):
        programs = (kata.trace.BINDINGS, self.wire.run.worker.uuid)
        cache = next(row for row in self.commands if row['argv'][-1] in programs)
        role = cache['receipt']+'.stdout'
        batch = decode_json(self.raw(role))
        self.assertEqual(len(batch['containers']), 1)
        return role, batch

    def test_both_runtimes_replay_without_transport_and_reject_rehashed_evidence(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(runtime=arm), TemporaryDirectory() as tmp:
                self.move(StartupWire(Path(tmp), arm=arm, shared=True))
                with (patch.object(execution, 'capture', side_effect=AssertionError),
                      patch.object(kata, 'verify_archive', side_effect=AssertionError)):
                    report = replay(self.root)
                self.assertEqual(report['status'], 'startup_observation_verified', report)
                self.assertEqual(report['native_commands'], len(self.commands))
                self.assertFalse(report['scientific_qualified'])
                self.assertEqual(canonical_json(report['measurement']), self.raw('startup.json'))
                protocol = decode_json(self.raw('protocol.json'))
                self.assertNotIn('runc_tasks_per_read', protocol)
                protocol['runc_tasks_per_read'] = 20
                self.reject('protocol.json', canonical_json(protocol))
                role, batch = self.cache_binding()
                read = batch['containers'][0]['commands'][1]
                self.assertEqual(read['argv'][:2], ['crictl', 'inspectp'])
                sandbox = decode_json(b64decode(read['stdout'], validate=True))
                sandbox['info']['pid'] = 0
                read['stdout'] = b64encode(canonical_json(sandbox)).decode()
                self.reject(role, canonical_json(batch))

                role = self.stream('inspecti')
                image = decode_json(self.raw(role))
                image['info']['imageSpec']['config']['Cmd'] = ['sh', '-c', 'sleep 10']
                self.reject(role, canonical_json(image))

                log = next(row for row in self.commands if row['argv'][-1] == trace.NATIVE
                           and decode_json(self.raw(row['receipt']+'.stdin'))['action'] == 'log')
                role = log['receipt']+'.stdout'
                changed = KATA_LOG.replace(b'10Z stdout F End', b'08Z stdout F End')
                record = decode_json(self.raw(role))
                record.update(bytes=len(changed), data=b64encode(changed).decode(),
                              sha256=sha(changed))
                self.reject(role, canonical_json(record))

                native = [r for r in self.commands if r['argv'][-1] == kata.trace.NATIVE]
                role = native[-1]['receipt']+'.stdout'
                rows = decode_json(self.raw(role))
                rows[-1]['shim']['start_ticks'] += 1
                self.reject(role, canonical_json(rows))

    def test_qemu_replays_each_scope_and_the_requested_snapshotter(self):
        with TemporaryDirectory() as tmp:
            self.move(StartupWire(Path(tmp), qemu_devmapper=True, shared=True))
            with (patch.object(execution, 'capture', side_effect=AssertionError),
                  patch.object(cgroups, 'observe', side_effect=AssertionError)):
                report = replay(self.root)
            self.assertEqual(report['status'], 'startup_observation_verified', report)
            self.assertEqual(report['native_commands'], len(self.commands))
            self.assertFalse(report['scientific_qualified'])
            argv = list(cgroups.command())
            probes = [row['receipt'] for row in self.commands if row['argv'] == argv]
            self.assertEqual(len(probes), 13)
            role = probes[-1]+'.stdout'
            sample = decode_json(self.raw(role))
            self.reject(role, canonical_json(dict(sample, boot_after='different')))
            self.reject(role, canonical_json(dict(sample, scopes=sample['scopes'][:-1])))
            changed = deepcopy(sample)
            changed['scopes'][-1]['properties'] = sample['scopes'][0]['properties']
            self.reject(role, canonical_json(changed))
            sample['scopes'][-1]['after'][-1]['start_ticks'] += 1
            self.reject(role, canonical_json(sample))
            role = 'protocol.json'
            protocol = decode_json(self.raw(role))
            del protocol['options']['runtime_filesystem']
            self.reject(role, canonical_json(protocol))
            del self.result['resolved_inputs']['runtime_filesystem']
            (self.root/'result.json').write_bytes(canonical_json(self.result))
            self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
            self.assertEqual(replay(self.root)['status'], 'held')

    def test_scope_cannot_also_contain_a_task_from_another_batch(self):
        with TemporaryDirectory() as tmp:
            self.move(StartupWire(Path(tmp), qemu_devmapper=True))
            self.assertEqual(replay(self.root)['status'], 'startup_observation_verified')
            argv = list(cgroups.command())
            probes = [row['receipt']+'.stdout' for row in self.commands if row['argv'] == argv]
            for target, source in ((0, -1), (-1, 0)):
                role = probes[target]
                other = decode_json(self.raw(probes[source]))['scopes'][0]['before']
                for which, tid in (('procs', other[0]['tid']), ('threads', other[1]['tid'])):
                    sample = decode_json(self.raw(role))
                    scope = sample['scopes'][0]
                    scope[which] += str(tid)+'\n'
                    if which == 'procs':
                        scope['threads'] += str(tid)+'\n'
                    with self.subTest(target=target, which=which):
                        self.reject(role, canonical_json(sample))
            sample = decode_json(self.raw(probes[0]))
            scope = sample['scopes'][0]
            scope['procs'] += str(scope['before'][-1]['tid'])+'\n'
            self.reject(probes[0], canonical_json(sample))

    def test_consistently_disabled_sandbox_policy_is_still_held(self):
        with TemporaryDirectory() as tmp:
            self.move(StartupWire(Path(tmp), qemu_devmapper=True))
            self.assertEqual(replay(self.root)['status'], 'startup_observation_verified')
            disabled = self.wire.native.configuration.replace(
                b'sandbox_cgroup_only=true', b'sandbox_cgroup_only=false')
            direct = grouped = 0
            for row in self.commands:
                role = row['receipt']+'.stdout'
                if row['argv'] == ['sudo', '-n', 'cat', kata.CONFIG]:
                    replace_artifact(self.root, self.result, role, disabled)
                    direct += 1
                elif devmapper.QEMU_BINDINGS in row['argv']:
                    batch = decode_json(self.raw(role))
                    batch['configuration'] = b64encode(disabled).decode()
                    replace_artifact(self.root, self.result, role, canonical_json(batch))
                    grouped += 1
            self.assertEqual((direct, grouped), (3, 14))
            (self.root/'result.json').write_bytes(canonical_json(self.result))
            self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
            report = replay(self.root)
            self.assertEqual(report['status'], 'held')
            self.assertIn('sandbox cgroup', report['reason'])

    def test_devmapper_pool_must_survive_cache_retirement(self):
        for options in ({'arm': 'kata-fc'}, {'qemu_devmapper': True}):
            with self.subTest(options=options), TemporaryDirectory() as tmp:
                self.move(StartupWire(Path(tmp), **options))
                self.assertEqual(replay(self.root)['status'], 'startup_observation_verified')
                role, batch = self.cache_binding()
                owner = batch['pool'][0]
                pool = decode_json(b64decode(owner['stdout'], validate=True))
                pool['status']['metadata']['used_blocks'] += 1
                owner['stdout'] = b64encode(canonical_json(pool)).decode()
                self.reject(role, canonical_json(batch))
                pool['status']['metadata']['used_blocks'] -= 1
                pool['receipt']['files']['meta']['inode'] = 9999
                pool['loops']['meta']['backing_inode'] = 9999
                owner['stdout'] = b64encode(canonical_json(pool)).decode()
                self.reject(role, canonical_json(batch))
