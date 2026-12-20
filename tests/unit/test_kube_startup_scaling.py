"""Exercise multi-worker startup through publication and replay with per-guest replies."""

# pylint: disable=missing-function-docstring
from copy import copy, deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import execution, kube_kata_bindings
from modules.benchmarks.empty import trace
from modules.benchmarks.kube_startup.replay import replay
from tests.unit import kube_startup_phase_fixtures as phases
from tests.unit.test_empty_runtime import CTR_WARNINGS
from tests.unit.test_kube_startup_runtime import SCOPE_COMMAND, StartupWire
from tests.unit.test_mem_usage_replay import MovedResult
from tests.unit.test_mem_usage_runtime import Wire
from tests.unit.test_stress_kata import collector


class ScaledWire(StartupWire):
    """Keep the one controller clock and make PID and device numbers overlap across workers."""

    def __init__(self, parent, workers, **options):
        super().__init__(parent, workers=workers, **options)
        self.cache.waiting['active'] = self.cache.done['succeeded'] = workers
        self.hosts = {}
        self.clock_lock = Lock()
        self.capture_phases = self.locked.experiment.benchmark.config.get('phase_capture')
        for node, (name, state) in zip(self.nodes[1:], self.run.workers.items(), strict=True):
            node['metadata']['labels'] = {'kubernetes.io/hostname': name}
            boot = str(UUID(int=state.guest.vm_id+60))
            node['status']['nodeInfo']['bootID'] = boot
            self.hosts[name] = self._host(state.guest, name, boot)

    def _host(self, guest, name, boot):
        host = copy(self)
        host.run = copy(self.run)
        host.traces = {}
        host.run.worker, host.run.worker_name, host.run.boot = guest, name, boot
        index = guest.vm_id
        if host.run.runtime != 'runc':
            image = SimpleNamespace(owner=host.run.software_owner,
                                    reference=host.run.jaeger_reference)
            host.collector = collector(SimpleNamespace(kata=image), guest)
        host.flannel = deepcopy(self.flannel)
        host.flannel['metadata'].update(uid=str(UUID(int=index+40)), name='flannel-'+name)
        host.flannel['spec']['nodeName'] = name
        host.group = copy(self.group)
        count = self.run.size.pods
        block = slice((index-2)*count, (index-1)*count)
        host.group.pods = self.group.pods[block]
        host.group.apps = self.group.apps[block]
        host.group.sandboxes = self.group.sandboxes[block]
        for offset, pod in enumerate(host.group.pods):
            ip = f'10.244.{index-1}.{3+offset}'
            pod['spec']['nodeName'] = name
            pod['status'].update(hostIP=guest.ip, podIP=ip, podIPs=[{'ip': ip}])
        host.cache = copy(self.cache)
        host.cache.pod, host.cache.ended = deepcopy((self.cache.pod, self.cache.ended))
        cid = f'a{index+900:063x}'
        for pod in (host.cache.pod, host.cache.ended):
            pod['metadata'].update(uid=str(UUID(int=index+10)), name=host.run.name+f'-{index:05d}')
            pod['spec']['nodeName'] = name
            pod['status']['hostIP'] = guest.ip
            app, = pod['status']['containerStatuses']
            app['containerID'] = 'containerd://'+cid
            if 'terminated' in app['state']:
                app['state']['terminated']['containerID'] = app['containerID']
        host.native = type(self.native)(host.run, host.group.pods, host.run.pause)
        host.bind_tasks()
        host.cache.path = host.warm.rows[cid][0]['status']['logPath']
        return host

    def _read_api(self, args):
        if args[:2] != ('get', '--raw'):
            return super()._read_api(args)
        request = urlsplit(args[2])
        if request.path == '/api/v1/pods':
            selector, = parse_qs(request.query)['fieldSelector']
            host = self.hosts[selector.removeprefix('spec.nodeName=')]
            rows = [host.flannel]
            if self.active == self.group.job:
                rows.extend(host.group.pods)
        elif request.path == '/api/v1/namespaces/default/pods' and self.active == self.cache.job:
            rows = [h.cache.ended if self.completed else h.cache.pod for h in self.hosts.values()]
            self.completed = True
        else:
            return super()._read_api(args)
        return {'kind': 'PodList', 'apiVersion': 'v1',
                'metadata': {'resourceVersion': '806'}, 'items': rows}

    def publish(self, *, failure=False):
        if self.capture_phases:
            with phases.clocks(self):
                return super().publish(failure=failure)
        return super().publish(failure=failure)

    def capture(self, argv, payload, timeout, **kwargs):
        if argv[-2].endswith('@'+self.run.controller.ip):
            return super().capture(argv, payload, timeout, **kwargs)
        with self.clock_lock:
            self.now += 0.125
        host, = (h for h in self.hosts.values() if argv[-2].endswith('@'+h.run.worker.ip))
        if self.capture_phases:
            response = phases.reply(host, argv, payload)
            if response is not None:
                return 0, response, b''
        host.active = self.active
        host.native.cleaned = self.native.cleaned
        status, out, error = Wire.capture(host, argv, payload, timeout, **kwargs)
        return status, out, CTR_WARNINGS if argv[-1].endswith(' tasks list') else error


class ScaledStartupTests(MovedResult):
    """Join the shared clock, cache, measured pairs and process cleanup on every worker."""

    reader = staticmethod(replay)

    def check_run(self, wire):
        self.move(wire)
        report = replay(self.root)
        self.assertEqual(report['status'], 'startup_observation_verified', report)
        self.assertFalse(report['scientific_qualified'])
        measured = report['measurement']
        self.assertEqual(canonical_json(measured), self.raw('startup.json'))
        boots = {n: h.run.boot for n, h in wire.hosts.items()}
        self.assertEqual(measured['worker_boot_ids'], boots)
        self.assertEqual(measured['pairs'], {uid: ids for host in wire.hosts.values()
                                            for uid, ids in host.native.pairs.items()})
        vms = [h.run.worker.vm_id for h in wire.hosts.values()]
        for key in ('placements', 'observed_images'):
            self.assertEqual([row['vm_id'] for row in self.result[key]], vms)
        retired = decode_json(self.raw('process-cleanup.json'))['workers']
        self.assertEqual(retired.keys(), wire.hosts.keys())
        runc = wire.run.runtime == 'runc'
        self.assertEqual('phase_clocks' in measured, wire.run.size.pods == 50)
        self.assertEqual('pod_names' in measured, wire.run.size.pods == 50)
        counts = {25: (3, 4), 50: (5, 7)}[wire.run.size.pods]
        for name, host in wire.hosts.items():
            n = (3 if runc else 2)*wire.run.size.pods
            self.assertEqual(retired[name], {'absent': True, 'generations': n,
                                            'boot_id': host.run.boot})
            self.assertEqual(len(host.native.absences), n)
            self.assertEqual(len(host.native.batches), counts[0 if runc else 1])
            self.assertEqual(len(host.warm.batches), 1)

    def test_four_workers(self):
        for arm in ('runc', 'kata-qemu', 'kata-fc'):
            with self.subTest(arm=arm), TemporaryDirectory() as tmp:
                self.check_run(ScaledWire(Path(tmp), 4, arm=arm))

    def test_two_workers(self):
        for small in (False, True):
            for arm in ('runc', 'kata-qemu', 'kata-fc'):
                with self.subTest(arm=arm, small=small), TemporaryDirectory() as tmp:
                    self.check_run(ScaledWire(Path(tmp), 2, arm=arm, small=small, shared=True))
        with TemporaryDirectory() as tmp:
            self.check_run(ScaledWire(Path(tmp), 2, qemu_devmapper=True))
            scopes = [[r for r in self.commands if r['argv'] == list(SCOPE_COMMAND)
                       and r['vm_id'] == vm] for vm in (2, 3)]
            self.assertEqual(list(map(len, scopes)), [7, 7])
            role = scopes[1][-1]['receipt']+'.stdout'
            sample = decode_json(self.raw(role))
            other = decode_json(self.raw(scopes[0][-1]['receipt']+'.stdout'))
            sample['scopes'] = other['scopes']
            self.reject(role, canonical_json(sample))

    def test_worker_must_be_the_actual_guest_for_registry_warnings(self):
        with TemporaryDirectory() as tmp:
            wire = ScaledWire(Path(tmp), 2, small=True)
            run = wire.run
            guest = wire.deployment.bindings[-1]
            (run.directory/'benchmark').mkdir()
            del run.save  # Restore the normal receipt writer in the cache fixture.
            run.deployment = wire.deployment
            with patch.object(execution, 'capture', return_value=(0, b'', CTR_WARNINGS)):
                run.command(guest, kube_kata_bindings.TASKS)
                for other in (copy(guest), run.controller):
                    with self.assertRaisesRegex(ValueError, 'stderr'):
                        run.command(other, kube_kata_bindings.TASKS)

    def test_replay_rejects_reassigned_commands_and_foreign_live_tasks(self):
        with TemporaryDirectory() as tmp:
            self.move(ScaledWire(Path(tmp), 2, small=True))
            protocol = decode_json(self.raw('protocol.json'))
            del protocol['runc_tasks_per_read']
            self.reject('protocol.json', canonical_json(protocol))
            ledger = deepcopy(self.commands)
            reads = [[r for r in ledger if r['argv'][-1] == trace.PROCESSES and r['vm_id'] == vm]
                     for vm in (2, 3)]
            self.assertEqual(list(map(len, reads)), [3, 3])
            first, last = (group[-1]['receipt'] for group in reads)
            reads[1][-1]['vm_id'] = 2
            self.reject('commands.jsonl', b''.join(canonical_json(r)+b'\n' for r in ledger))
            # The same numerical PIDs were used on both machines.
            self.reject(last+'.stdout', self.raw(first+'.stdout'))
            self.reject(first+'.stdin', self.raw(reads[0][0]['receipt']+'.stdin'))
            hosts = list(self.wire.hosts.values())
            role, = (r['receipt']+'.stdout' for r in self.commands
                     if r['vm_id'] == 3 and r['argv'] == list(kube_kata_bindings.TASKS)
                     and self.raw(r['receipt']+'.stdout') == hosts[1].native.table)
            self.reject(role, self.raw(role)+hosts[0].native.table.splitlines(keepends=True)[1])

    def test_interrupted_wait_joins_every_worker_before_propagating(self):
        started, release = Barrier(3, timeout=5), Event()
        pending = {'first': 1, 'second': 2}
        submitted = []

        def observe(name, value):
            started.wait()
            self.assertTrue(release.wait(5))
            return name, value

        def interrupt(reads):
            submitted.extend(reads)
            started.wait()
            release.set()
            raise KeyboardInterrupt

        with patch.object(kube_kata_bindings, 'wait', interrupt):
            with self.assertRaises(KeyboardInterrupt):
                kube_kata_bindings.observe_workers(pending, observe)
        self.assertTrue(all(read.done() for read in submitted))
        self.assertEqual(dict(read.result() for read in submitted), pending)

    def _overlap(self, wire, *, fail=False):
        """Hold one live task table until a later binding on the other guest has completed."""
        both, advanced = Barrier(2, timeout=5), Event()
        delayed = wire.hosts['cloud2operator'].run.worker
        capture = wire.capture

        def interleaved(argv, data, timeout, **kwargs):
            if wire.active == wire.group.job:
                if argv[-1].endswith(' tasks list'):
                    both.wait()
                    if argv[-2].endswith('@'+delayed.ip):
                        self.assertTrue(advanced.wait(5))
                        if fail:
                            return 1, b'', b'unavailable'
                elif data and b'"pids":' in data:
                    advanced.set()
            return capture(argv, data, timeout, **kwargs)

        return patch.object(wire, 'capture', interleaved)

    def test_interleaved_binding_receipts_replay_only_inside_the_worker_window(self):
        with TemporaryDirectory() as tmp:
            wire = ScaledWire(Path(tmp), 2, small=True, arm='kata-qemu')
            with self._overlap(wire):
                self.check_run(wire)
            names = [row['receipt'] for row in self.commands]
            self.assertNotEqual(names, sorted(names))
            # A different VM cannot reuse an ordinal or finish beyond re-admission.
            after = next(i for i, row in reversed(list(enumerate(self.commands)))
                         if row['argv'][3:5] == ['get', 'nodes'])
            for duplicate in (False, True):
                ledger = deepcopy(self.commands)
                if duplicate:
                    ledger[after-1]['receipt'] = ledger[after-2]['receipt']
                else:
                    ledger[after-1], ledger[after] = ledger[after], ledger[after-1]
                self.reject('commands.jsonl', b''.join(canonical_json(r)+b'\n' for r in ledger))

    def test_failed_worker_waits_for_peer_process_checks_before_cleanup(self):
        with TemporaryDirectory() as tmp:
            wire = ScaledWire(Path(tmp), 2, small=True, arm='kata-qemu')
            with self._overlap(wire, fail=True):
                result = wire.publish(failure=True)
            self.assertIn('native command failed', result['outcome']['detail'])
            self.assertIn('Incomplete Kata process coverage', result['workload_cleanup']['detail'])
            self.assertEqual([len(h.native.absences) for h in wire.hosts.values()], [0, 50])
            self.assertEqual(len(wire.deleted), 2)

    def test_one_failed_guest_still_checks_every_generation_and_collector(self):
        with TemporaryDirectory() as tmp:
            wire = ScaledWire(Path(tmp), 2, arm='kata-qemu', small=True)
            first, last = wire.hosts['cloud2operator'], wire.hosts['cloud3operator']
            runtime = first.native.runtime
            visits = []

            def wrong_boot(request):
                raw = runtime(request)
                if request['action'] == 'gone':
                    return canonical_json({**decode_json(raw), 'boot_id': last.run.boot})
                return raw

            capture = wire.capture

            def check_collector(argv, data, timeout, **kwargs):
                if ' docker inspect ' in argv[-1] and len(wire.deleted) == 2:
                    visits.append(argv[-2])
                    if len(visits) == 1:
                        return 1, b'', b'collector unavailable'
                return capture(argv, data, timeout, **kwargs)

            first.native.runtime = wrong_boot
            with patch.object(wire, 'capture', check_collector):
                result = wire.publish(failure=True)
            self.assertFalse(result['acceptance']['passed'])
            self.assertEqual(result['workload_cleanup']['status'], 'failed')
            self.assertNotIn('process-cleanup.json', result['artifacts'])
            self.assertEqual([len(h.native.absences) for h in (first, last)], [50, 50])
            self.assertIn('process absence unconfirmed', result['workload_cleanup']['detail'])
            self.assertIn('native command failed', result['workload_cleanup']['detail'])
            guests = [first.run.worker, last.run.worker]
            self.assertEqual(visits, [g.name+'@'+g.ip for g in guests])
