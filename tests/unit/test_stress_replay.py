"""End-to-end native stress replay, independent of the original guests and working tree."""

# pylint: disable=missing-function-docstring,protected-access
import base64
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis, result_bundle
from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.replay import _ledger, replay, verified_inputs
from tests.unit import test_stress_kata
from tests.unit.stress_replay_fixtures import Native, native_bundle
from tests.unit.test_stress_inputs import RUN_ID, moved_inputs, replace_artifact
from tests.unit.test_stress_runtime import pod_reply, run_fixture


class StressReplayTests(unittest.TestCase):
    """Drive the same Job, runtime, CPU and teardown checks from saved bytes."""

    def test_native_replay_needs_no_guest_state_subprocess_sleep_or_writes(self):
        for workers in (1, 2):
            with self.subTest(workers=workers), TemporaryDirectory() as tmp:
                path = native_bundle(Path(tmp), workers)
                with (patch.object(runtime.execution, 'capture', side_effect=AssertionError),
                      patch.object(runtime.time, 'clock_gettime_ns', side_effect=AssertionError),
                      patch.object(runtime.time, 'sleep', side_effect=AssertionError),
                      patch.object(runtime._Run, '_write', side_effect=AssertionError)):
                    report = replay(path)
                self.assertEqual(report['status'], 'discrete_samples_verified', report)
                self.assertEqual(report['run_id'], RUN_ID)
                self.assertEqual(report['workers'], workers)
                self.assertEqual(report['pods'], 8)
                self.assertEqual(report['cpu_samples'], 3)
                self.assertEqual(report['missing_pod_entries'], 8)
                self.assertEqual(report['worker_scrapes']['repeats'], 2*workers)
                self.assertEqual(sum(report['pod_scrapes']['distinct'].values()), 8)
                self.assertGreater(report['poll_width_ns'], 0)
                self.assertFalse(report['continuous_coverage'] or report['scientific_qualified'])

    def test_both_kata_routes_replay_without_the_release_archive_or_original_guests(self):
        for arm in ('kata-qemu', 'kata-fc'):
            for shared in (False, True):
                with self.subTest(runtime=arm, shared=shared), TemporaryDirectory() as tmp:
                    path = native_bundle(Path(tmp), arm=arm, shared=shared)
                    with (patch.object(runtime.kata_cpu, 'verify_archive',
                                       side_effect=AssertionError),
                          patch.object(runtime.kata, 'archive_hashes', side_effect=AssertionError),
                          patch.object(runtime.execution, 'capture', side_effect=AssertionError),
                          patch.object(runtime.time, 'sleep', side_effect=AssertionError),
                          patch.object(runtime._Run, '_write', side_effect=AssertionError)):
                        report = replay(path)
                    self.assertEqual(report['status'], 'discrete_samples_verified', report)
                    self.assertEqual(report['runtime'], arm)
                    self.assertEqual((report['workers'], report['pods']), (2, 8))
                    self.assertFalse(report['continuous_coverage']
                                     or report['scientific_qualified'])

    def test_even_consistent_replies_cannot_share_a_collector_between_workers(self):
        collector = test_stress_kata.collector

        def reused(run, guest):
            return dict(collector(run, guest), Id='e'*64)

        with TemporaryDirectory() as tmp:
            with patch.object(test_stress_kata, 'collector', reused):
                path = native_bundle(Path(tmp), arm='kata-qemu')
            report = replay(path)
            self.assertEqual(report['status'], 'held')
            self.assertIn('collector identity reused', report['reason'])

    def test_retries_charge_mandatory_waits_without_using_replay_speed(self):
        for missing in (19, 20):
            with self.subTest(missing=missing), TemporaryDirectory() as tmp:
                report = replay(native_bundle(Path(tmp), missing=missing))
                if missing == 19:
                    self.assertEqual(report['status'], 'discrete_samples_verified', report)
                else:
                    self.assertEqual(report['status'], 'held')
                    self.assertIn('deadline', report['reason'])

    def test_each_cleanup_has_its_own_two_minute_wait_budget(self):
        for polls in (239, 240):
            with self.subTest(polls=polls), TemporaryDirectory() as tmp:
                report = replay(native_bundle(Path(tmp), 1, deletion_polls=polls))
                if polls == 239:
                    self.assertEqual(report['status'], 'discrete_samples_verified', report)
                else:
                    self.assertEqual(report['status'], 'held')
                    self.assertIn('cleanup unverified', report['reason'])

    def test_a_warmup_process_cannot_reappear_after_confirmed_absence(self):
        ticks = Native.ticks
        for pid in (500, 200):
            def reuse(host, current, repeated=pid):
                return current if current == repeated else ticks(host, current)
            with self.subTest(pid=pid), TemporaryDirectory() as tmp, patch.object(
                    Native, 'ticks', reuse):
                report = replay(native_bundle(Path(tmp), 1))
                self.assertEqual(report['status'], 'held')
                self.assertIn('generation', report['reason'])

    def test_only_ordered_members_of_the_generation_probe_can_be_alive(self):
        with TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            worker, = run.workers
            run.nodes[worker.vm_id] = {'boot_id': RUN_ID}
            processes = [{'pid': pid, 'start_ticks': 55} for pid in (501, 502)]
            for alive in ([503], [502, 501], [501, 501], [501.0], [False], [501], []):
                reply = {'boot_id': RUN_ID, 'alive': alive, 'absent': not alive}
                with self.subTest(alive=alive), patch.object(
                        run, 'command', return_value=canonical_json(reply)):
                    if alive in ([501], []) and (not alive or isinstance(alive[0], int)):
                        self.assertEqual(run._probe_absent(worker, processes), not alive)
                    else:
                        with self.assertRaises(ValueError):
                            run._probe_absent(worker, processes)

    def test_checked_inputs_remain_usable_after_the_result_directory_moves(self):
        with TemporaryDirectory() as tmp:
            directory = native_bundle(Path(tmp))
            inputs, summary = verified_inputs(directory)
            self.assertEqual(summary, replay(directory))
        self.assertEqual(inputs.document('completed.json')['timing'], summary['timing'])
        self.assertEqual(inputs.document('cpu-samples.json')['samples'], inputs.samples)
        self.assertEqual(inputs.result['run_id'], summary['run_id'])
        self.assertEqual(inputs.controller.versions['kernelVersion'], '5.15.0-test')
        for guest in inputs.workers:
            self.assertEqual(guest.versions, inputs.controller.versions)

    def test_summary_without_its_commands_is_held(self):
        with TemporaryDirectory() as tmp:
            directory = moved_inputs(Path(tmp))
            with self.assertRaises((KeyError, ValueError)):
                verified_inputs(directory)
            report = replay(directory)
            self.assertEqual(report['status'], 'held')
            self.assertNotIn('timing', report)

    def test_running_container_is_stable_even_before_the_binding_poll(self):
        with TemporaryDirectory() as tmp:
            run = run_fixture(Path(tmp))
            pod = pod_reply(run, 0)
            uid = pod['metadata']['uid']
            status = pod['status']
            run.assigned[uid] = pod['spec']['nodeName']
            run._check_status(uid, status)
            for change in ({'containerID': 'containerd://'+'f'*64}, {'state': {'waiting': {}}},
                           {'state': {'running': None}}, {'restartCount': 0.0}):
                altered = deepcopy(status)
                altered['containerStatuses'][0].update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    run._check_status(uid, altered)
            with self.assertRaises(ValueError):
                run._check_status(uid, {'phase': 'Pending'})

    def test_job_successes_can_lag_but_must_include_transferred_pod_uids(self):
        rows = [{'metadata': {'uid': uid}, 'status': {'phase': 'Succeeded'}}
                for uid in (RUN_ID, 'a'+RUN_ID[1:])]

        def advance(prior, count, pending):
            job = {'metadata': {}, 'status': {'succeeded': count,
                    'uncountedTerminatedPods': {'succeeded': pending}}}
            self.assertFalse(runtime.job_complete(job, 4))
            return runtime._successes(job, rows, prior)

        first = advance(None, 0, [RUN_ID])
        with self.assertRaises(ValueError):
            advance(first, 0, [RUN_ID, RUN_ID])
        with self.assertRaises(ValueError):
            advance(first, 0, [])
        second = advance(first, 1, [])
        with self.assertRaises(ValueError):
            advance(second, 0, [])
        with self.assertRaises(ValueError):
            advance(second, 1, [RUN_ID])
        self.assertEqual(advance(second, 2, [])[0], 2)

    def test_uncounted_uid_cannot_explain_an_earlier_success(self):
        def advance(prior, total, count, pending=()):
            rows = [{'metadata': {'uid': uid}, 'status': {'phase': 'Succeeded'}}
                    for uid in 'abcd'[:total]]
            job = {'status': {'succeeded': count,
                              'uncountedTerminatedPods': {'succeeded': pending}}}
            return runtime._successes(job, rows, prior)

        first = advance(None, 1, 1)
        with self.assertRaises(ValueError):
            advance(first, 2, 1, ['a'])
        # Either A or B may have explained the first count, until A becomes pending.
        initial = advance(None, 2, 1)
        narrowed = advance(initial, 3, 1, ['a'])
        self.assertEqual(advance(narrowed, 4, 2, ['c'])[0], 2)
        with self.assertRaises(ValueError):
            advance(narrowed, 4, 2, ['b'])

    def test_per_worker_completion_order_alone_cannot_prove_serial_reads(self):
        def row(index, vm):
            return canonical_json({'receipt': f'command-{index:04d}', 'vm_id': vm})+b'\n'

        self.assertEqual(len(_ledger(row(2, 3)+row(1, 2)+row(3, 2))), 3)
        # Worker 3 reserved number 3 before worker 2 finished number 1.
        # Number 2 therefore cannot also belong to worker 2.
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            _ledger(row(3, 3)+row(1, 2)+row(2, 2))
        for raw in (b'\n'*1537, row(1, 2).rstrip(), row(2, 2)+row(1, 2)):
            with self.subTest(prefix=raw[:64]), self.assertRaises(ValueError):
                _ledger(raw)


class StressSubstitutionTests(unittest.TestCase):
    """Every mutation has a fresh manifest hash and still passes the generic reader."""

    def setUp(self):
        self._load('runc')

    def _load(self, arm):
        tmp = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.root = native_bundle(Path(tmp), arm=arm, shared=arm != 'runc')
        self.result = result_bundle.load_result_bundle(self.root)
        self.rows = [analysis.decode(line) for line in self._raw('commands.jsonl').splitlines()]

    def _raw(self, role):
        return (self.root/self.result['artifacts'][role]['path']).read_bytes()

    def _reject(self, changes, *, run_id=RUN_ID):
        original = {key: self._raw(key) for key in changes}
        record = deepcopy(self.result)
        record['run_id'] = run_id
        for key, raw in changes.items():
            self.assertNotEqual(raw, original[key])
            replace_artifact(self.root, record, key, raw)
        path = self.root/'result.json'
        path.write_bytes(canonical_json(record)+b'\n')
        try:
            self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
            report = replay(self.root)
            self.assertEqual(report['status'], 'held', report)
            self.assertNotIn('timing', report)
        finally:
            for role, raw in original.items():
                (self.root/self.result['artifacts'][role]['path']).write_bytes(raw)
            path.write_bytes(canonical_json(self.result)+b'\n')

    def test_match_live_kubernetes_nodes_before_trusting_their_identities(self):
        key = next(r['receipt']+'.stdout' for r in self.rows
                   if r['argv'][3:5] == ['get', 'nodes'])
        for target in ('list', 'node'):
            for field in ('apiVersion', 'kind'):
                doc = analysis.decode(self._raw(key))
                row = doc if target == 'list' else doc['items'][0]
                row[field] = 'other'
                with self.subTest(target=target, field=field):
                    self._reject({key: canonical_json(doc)})
        for node in (0, 1):
            doc = analysis.decode(self._raw(key))
            doc['items'][node]['status']['capacity']['cpu'] = '4'
            with self.subTest(node=node):
                self._reject({key: canonical_json(doc)})
        doc = analysis.decode(self._raw(key))
        doc['items'][1]['metadata']['deletionTimestamp'] = '2026-12-18T07:51:14Z'
        self._reject({key: canonical_json(doc)})
        doc = analysis.decode(self._raw(key))
        doc['items'][1]['status']['conditions'].append({'type': 'Ready', 'status': 'False'})
        self._reject({key: canonical_json(doc)})

    def test_reported_versions_must_be_present_and_stable_across_both_jobs(self):
        roles = [r['receipt']+'.stdout' for r in self.rows if r['argv'][3:5] == ['get', 'nodes']]
        self.assertEqual(len(roles), 4)
        for replies, value in [(4, None), (4, 123), (4, '  '), (2, 'other'), (1, 'other')]:
            changes = {}
            for role in roles[-replies:]:
                doc = analysis.decode(self._raw(role))
                info = doc['items'][1]['status']['nodeInfo']
                if value is None:
                    del info['kernelVersion']
                else:
                    info['kernelVersion'] = value
                changes[role] = canonical_json(doc)
            with self.subTest(replies=replies, version=value):
                self._reject(changes)

    def test_kata_node_identity_and_software_owned_collector_must_agree(self):
        self._load('kata-qemu')
        nodes = [r['receipt']+'.stdout' for r in self.rows if r['argv'][3:5] == ['get', 'nodes']]
        for invalid in (None, '', '00000000-0000-0000-0000-000000000000', RUN_ID):
            doc = analysis.decode(self._raw(nodes[-1]))
            doc['items'][1]['status']['nodeInfo']['systemUUID'] = invalid
            with self.subTest(uuid=invalid):
                self._reject({nodes[-1]: canonical_json(doc)})
        changed = {}
        for role in nodes:
            doc = analysis.decode(self._raw(role))
            doc['items'][0]['status']['nodeInfo']['systemUUID'] = RUN_ID[:-1]+'2'
            changed[role] = canonical_json(doc)
        self._reject(changed)
        key = next(r['receipt']+'.stdout' for r in self.rows
                   if r['argv'][3:5] == ['get', 'runtimeclass'])
        for field in ('apiVersion', 'kind'):
            doc = analysis.decode(self._raw(key))
            doc[field] = 'other'
            with self.subTest(field=field):
                self._reject({key: canonical_json(doc)})
        key = next(r['receipt']+'.stdout' for r in self.rows
                   if r['argv'][2:4] == ['docker', 'inspect'])
        for field in ('io.continuum.owner', 'io.continuum.guest_uuid', 'Image', 'Id'):
            doc = analysis.decode(self._raw(key))
            config = doc[0]['Config']
            if field == 'Image':
                config[field] = '127.0.0.1:5000/jaeger@'+config[field].split('@')[1]
            elif field == 'Id':
                doc[0][field] = 'e'*64
            else:
                config['Labels'][field] = 'other'
            with self.subTest(field=field):
                self._reject({key: canonical_json(doc)})

    def _batch(self, item):
        for row in self.rows:
            name = row['receipt']
            if (name.startswith('command-') and row['vm_id'] == 2
                    and name+'.stdin' in self.result['artifacts']
                    and item in analysis.decode(self._raw(name+'.stdin'))):
                return name+'.stdout'
        raise AssertionError('missing '+item)

    def test_kata_grouped_reads_require_active_storage_in_the_right_pool(self):
        for arm in ('kata-qemu', 'kata-fc'):
            self._load(arm)
            key = self._batch('cids')
            doc = analysis.decode(self._raw(key))
            with self.subTest(runtime=arm, change='order'):
                self._reject({key: canonical_json({**doc, 'containers': doc['containers'][::-1]})})
            if arm == 'kata-fc':
                pool = deepcopy(doc)
                pool['pool'][0]['argv'][-1] = RUN_ID
                self._reject({key: canonical_json(pool)})
                device = deepcopy(doc)
                device['containers'][-1]['commands'][-1]['stdout'] = base64.b64encode(
                    b'block special file:fd:ffff\n').decode()
                self._reject({key: canonical_json(device)})
            command = doc['containers'][0]['commands'][3]
            snapshot = analysis.decode(base64.b64decode(command['stdout']))
            snapshot['Kind'] = 'Committed'
            command['stdout'] = base64.b64encode(canonical_json(snapshot)).decode()
            with self.subTest(runtime=arm, change='kind'):
                self._reject({key: canonical_json(doc)})

    def test_kata_hashes_and_kvm_are_checked_even_if_all_derived_records_match(self):
        for arm in ('kata-qemu', 'kata-fc'):
            self._load(arm)
            key = self._batch('pids')
            for role in ('shim', 'vmm', 'kvm_fds'):
                processes = analysis.decode(self._raw(key))
                first = processes[0]
                proof = analysis.decode(self._raw('runtime-proof.json'))
                uid, = (uid for uid, row in proof['processes'].items() if row == first)
                name = 'binding-'+uid+'.json'
                binding = analysis.decode(self._raw(name))
                if role == 'kvm_fds':
                    first[role] = ['unrelated']
                else:
                    first[role]['executable_sha256'] = 'e'*64
                proof['processes'][uid] = binding['process'] = first
                with self.subTest(runtime=arm, role=role):
                    self._reject({key: canonical_json(processes), name: canonical_json(binding),
                                  'runtime-proof.json': canonical_json(proof)})

    def test_only_exact_commands_and_streams_on_the_declared_worker_are_accepted(self):
        def encode(rows):
            return b''.join(canonical_json(row)+b'\n' for row in rows)

        for changed in ({'capture_failed': False}, {'vm_id': 3}, {'returncode': False},
                        {'returncode': 1}, {'argv': ['other']}, {'receipt': 'warmup-command-0001'}):
            with self.subTest(changed=changed):
                first = {**self.rows[0], **changed}
                self._reject({'commands.jsonl': encode([first, *self.rows[1:]])})
        for rows in (self.rows[:-1], [*self.rows, self.rows[-1]],
                     [*self.rows[2:4], *self.rows[:2], *self.rows[4:]]):
            self._reject({'commands.jsonl': encode(rows)})
        self._reject({'command-0001.stderr': b'unexpected\n'})
        self._reject({'command-0001.stdout': b'Image is up to date for other\n'})
        self._reject({}, run_id=RUN_ID.replace('12345678', '87654321'))

    def test_regenerate_counters_binding_logs_and_cpu_records(self):
        cpu = next(row for row in self.rows if row['argv'][-1] == runtime.WORKER_CPU)
        role = cpu['receipt']+'.stdout'
        report = analysis.decode(self._raw(role))
        report['boot_id'] = RUN_ID
        self._reject({role: canonical_json(report)})
        for prefix in ('binding-', 'warmup-application-', 'runtime-proof', 'warmup-cleanup'):
            role = next(key for key in self.result['artifacts'] if key.startswith(prefix))
            with self.subTest(role=role):
                self._reject({role: b'{}'})
        series = analysis.decode(self._raw('cpu-samples.json'))
        row = series['samples'][1]
        node = next(iter(row['worker_cpu']))
        row['records'][node]['raw']['usage']['cpu'] = '123n'
        self._reject({'cpu-samples.json': canonical_json(series),
                      'cpu-2.json': canonical_json(row)})

    def test_contradictory_later_pod_reads_cannot_override_a_successful_poll(self):
        role = next(r['receipt']+'.stdout' for r in reversed(self.rows)
                    if r['argv'][3:5] == ['get', 'pods']
                    and analysis.decode(self._raw(r['receipt']+'.stdout'))['items'])
        for status, exit_fields in (
            ({'image': 'other'}, {}), ({'imageID': 'other'}, {}),
            ({'restartCount': False}, {}), ({'lastState': {'terminated': {'exitCode': 1}}}, {}),
            ({}, {'reason': 'Error'}), ({}, {'signal': 9}), ({}, {'signal': False}),
        ):
            doc = analysis.decode(self._raw(role))
            entry = doc['items'][0]['status']['containerStatuses'][0]
            entry.update(status)
            entry['state']['terminated'].update(exit_fields)
            with self.subTest(status=status, exit_fields=exit_fields):
                self._reject({role: canonical_json(doc)})

    def test_intermediate_pod_resource_and_host_reports_are_bound(self):
        role = next(r['receipt']+'.stdout' for r in reversed(self.rows)
                    if r['argv'][3:5] == ['get', 'pods']
                    and analysis.decode(self._raw(r['receipt']+'.stdout'))['items'])
        for section, key, value in (('status', 'qosClass', 'Guaranteed'),
                                    ('status', 'hostIP', '192.0.2.100'),
                                    ('spec', 'ephemeralContainers', [{'name': 'extra'}])):
            doc = analysis.decode(self._raw(role))
            doc['items'][0][section][key] = value
            with self.subTest(field=key):
                self._reject({role: canonical_json(doc)})

    def test_final_inventory_needs_sandbox_ids_and_checks_all_ownership_signals(self):
        uid = next(iter(analysis.decode(self._raw('runtime-proof.json'))['pods']))
        token = RUN_ID.replace('-', '')
        for verb, key in (('pods', 'items'), ('ps', 'containers')):
            role = next(r['receipt']+'.stdout' for r in reversed(self.rows)
                        if r['argv'][2:4] == ['crictl', verb])
            entry = {'id': 'e'*64}
            if verb == 'ps':
                self._reject({role: canonical_json({key: [entry]})})
                entry['podSandboxId'] = 'f'*64
            for labels in ({'continuum.io/run': token}, {'io.kubernetes.pod.uid': uid},
                           {'io.kubernetes.pod.namespace': 'default',
                            'io.kubernetes.pod.name': 'stress-'+token+'-kk9dx'}):
                with self.subTest(verb=verb, labels=labels):
                    self._reject({role: canonical_json({key: [{**entry, 'labels': labels}]})})

    def test_final_inventory_cannot_hide_a_warmup_identity_or_invalid_id(self):
        warmup = analysis.decode(self._raw('warmup-runtime-proof.json'))
        uid = next(iter(warmup['pods']))
        identity = warmup['pods'][uid]
        for verb, key, entry in (
            ('pods', 'items', {'id': None}),
            ('pods', 'items', {'id': identity['sandbox_id']}),
            ('pods', 'items', {'id': 'a'*64, 'metadata': {'uid': uid}}),
            ('ps', 'containers', {'id': 'b'*64, 'podSandboxId': identity['sandbox_id']}),
            ('ps', 'containers', {'id': identity['container_id'], 'podSandboxId': 'c'*64}),
        ):
            role = next(r['receipt']+'.stdout' for r in reversed(self.rows)
                        if r['argv'][2:4] == ['crictl', verb])
            with self.subTest(entry=entry):
                self._reject({role: canonical_json({key: [entry]})})

    def test_follow_first_completion_and_every_cleanup_poll(self):
        jobs = [r['receipt']+'.stdout' for r in self.rows if r['argv'][3:5] == ['get', 'job']
                and r['receipt'].startswith('command-') and self._raw(r['receipt']+'.stdout')]
        first, final, cleanup, deleting = jobs
        job = analysis.decode(self._raw(first))
        job['status'] = {'active': 7, 'uncountedTerminatedPods': {'succeeded': [RUN_ID]}}
        self._reject({first: canonical_json(job)})
        for change in ({'backoffLimit': False}, {'completionMode': 'Indexed'}, {'suspend': True},
                       {'selector': {'matchLabels': {'other': 'job'}}}):
            job = analysis.decode(self._raw(cleanup))
            job['spec'].update(change)
            self._reject({cleanup: canonical_json(job)})
        job = analysis.decode(self._raw(deleting))
        job['metadata']['deletionTimestamp'] = True
        self._reject({deleting: canonical_json(job)})
        self._reject({first: self._raw(final)})
        self._reject({cleanup: self._raw(first)})
        self._reject({deleting: self._raw(cleanup)})
        for row in self.rows:
            if row['argv'][3] == 'delete':
                key = row['receipt']
                self._reject({key+'.stdin': b'{}'})
                self._reject({key+'.stdout': self._raw(first)})
        last = self.rows[-1]['receipt']+'.stdout'
        probe = analysis.decode(self._raw(last))
        probe.update(absent=False, alive=[500])
        self._reject({last: canonical_json(probe)})
