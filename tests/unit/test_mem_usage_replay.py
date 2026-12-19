"""Replay complete memory evidence and reject substitutions with updated file hashes."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import execution, kube_sleep, result_bundle
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.mem_usage import measurement, workload
from modules.benchmarks.mem_usage.replay import replay
from tests.unit.test_empty_runtime import CTR_WARNINGS
from tests.unit.test_mem_usage_runtime import Wire
from tests.unit.test_stress_inputs import RUN_ID, replace_artifact


class DelayedWire(Wire):
    """Keep the deleting measured Job, its first two Pods and both CRI pairs for one poll."""

    deleting = None

    def _api(self, args, data):
        if self.deleting:
            if args[:2] == ('get', 'job'):
                return self.deleting
            if args[:2] == ('get', '--raw'):
                return {'kind': 'PodList', 'apiVersion': 'v1',
                        'metadata': {'resourceVersion': '805'}, 'items': self.group.pods[:2]}
        reply = super()._api(args, data)
        if args[:2] == ('delete', '--raw') and len(self.deleted) == 2:
            self.deleting = reply
        return reply

    def _cri(self, operation):
        if self.deleting:
            if operation == 'pods':
                return {'items': self.group.sandboxes[:2]}
            if operation == 'ps':
                self.deleting = None
                return {'containers': [{**app, 'state': 'CONTAINER_EXITED'}
                                       for app in self.group.apps[:2]]}
        return super()._cri(operation)

    def capture(self, argv, payload, timeout, **kwargs):
        status, out, error = super().capture(argv, payload, timeout, **kwargs)
        return status, out, CTR_WARNINGS if argv[-1].endswith(' tasks list') else error


class MovedResult(unittest.TestCase):
    """Keep the original native files intact between independent rehashed substitutions."""

    reader = staticmethod(replay)
    wire: Wire
    result: dict
    root: Path
    commands: list

    def publish(self, arm='runc', *, shared=True):
        tmp = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.move(DelayedWire(Path(tmp), shared=shared, arm=arm))

    def move(self, wire):
        self.wire = wire
        self.result = wire.publish()
        self.root = wire.root.rename(wire.root.parent/'moved')
        self.commands = [decode_json(row) for row in self.raw('commands.jsonl').splitlines()]

    def raw(self, role):
        return (self.root/self.result['artifacts'][role]['path']).read_bytes()

    def stream(self, *prefix, index=0, suffix='stdout'):
        rows = [r for r in self.commands if r['argv'][3:3+len(prefix)] == list(prefix)]
        return rows[index]['receipt']+'.'+suffix

    def reject(self, role, raw):
        original = self.raw(role)
        manifest = self.root/'result.json'
        try:
            changed = deepcopy(self.result)
            replace_artifact(self.root, changed, role, raw)
            manifest.write_bytes(canonical_json(changed)+b'\n')
            self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
            report = self.reader(self.root)
            self.assertEqual(report['status'], 'held', role)
            self.assertFalse(report['scientific_qualified'])
            self.assertNotIn('measurement', report)
        finally:
            (self.root/self.result['artifacts'][role]['path']).write_bytes(original)
            manifest.write_bytes(canonical_json(self.result)+b'\n')


class LiveMemoryCleanupTests(unittest.TestCase):
    """Apply the same custody checks to the delayed live replies as to moved evidence."""

    def test_later_absence_cannot_hide_a_changed_owner_handler_or_attempt(self):
        class Changed(DelayedWire):
            """Alter only a terminating sandbox while retaining its original ID."""

            def _cri(self, operation):
                if self.deleting and operation == 'pods':
                    value = deepcopy(super()._cri(operation))
                    row = value['items'][0]
                    if fault == 'owner':
                        row['labels']['batch.kubernetes.io/controller-uid'] = self.deleted[0]
                    elif fault == 'handler':
                        row['runtimeHandler'] = 'kata-qemu'
                    else:
                        row['metadata']['attempt'] = 1
                    return value
                return super()._cri(operation)

        for fault in ('owner', 'handler', 'attempt'):
            with self.subTest(fault=fault), TemporaryDirectory() as tmp:
                wire = Changed(Path(tmp))
                result = wire.publish(failure=True)
                self.assertEqual(result['outcome']['status'], 'succeeded')
                self.assertEqual(result['workload_cleanup']['status'], 'failed')
                self.assertFalse(result['acceptance']['passed'])
                self.assertEqual(len(wire.native.absences), 300)
                self.assertEqual(len(wire.deleted), 2)


class MemoryReplayTests(MovedResult):
    """Exercise the reader against a moved directory after its source profiles are gone."""

    def setUp(self):
        self.publish()

    def test_no_transport_waits_or_writes_in_either_registry_mode(self):
        with TemporaryDirectory() as tmp:
            wire = Wire(Path(tmp))
            wire.publish()
            other = wire.root.rename(Path(tmp)/'renamed')
            with (patch.object(execution, 'capture', side_effect=AssertionError),
                  patch.object(kube_sleep.time, 'sleep', side_effect=AssertionError),
                  patch.object(workload.MemoryRun, 'save', side_effect=AssertionError)):
                for root in (self.root, other):
                    report = replay(root)
                    self.assertEqual(report['status'], 'worker_memory_verified', report)
                    self.assertEqual(report['run_id'], RUN_ID)
                    self.assertFalse(report['scientific_qualified'])
                    self.assertEqual(report['measurement']['mib_per_pod'], -1)
                    self.assertEqual(canonical_json(report['measurement']),
                                     (root/'benchmark/memory.json').read_bytes())
                    if root == self.root:
                        self.assertEqual(report['native_commands'], len(self.commands))
                        self.assertEqual(report['lock_sha256'], self.result['lock_sha256'])

    def test_missing_warmup_image_is_not_an_observation(self):
        role = self.stream('inspectp')
        row = decode_json(self.raw(role))
        del row['info']['image']
        self.reject(role, canonical_json(row))

    def test_exact_ledger_stdin_status_and_command_scoped_stderr(self):
        for key, value in (('returncode', False), ('vm_id', 1), ('argv', ['true'])):
            rows = deepcopy(self.commands)
            rows[-1][key] = value
            with self.subTest(field=key):
                self.reject('commands.jsonl', b''.join(canonical_json(r)+b'\n' for r in rows))
        ledger = self.raw('commands.jsonl')
        self.reject('commands.jsonl', ledger[:-1])
        self.reject('commands.jsonl', ledger+canonical_json(self.commands[0])+b'\n')
        self.reject(self.stream('delete', '--raw', suffix='stdin'), b'{}')
        self.reject(self.commands[-1]['receipt']+'.stdin', b'{}')
        self.reject(self.stream('pull', suffix='stderr'), CTR_WARNINGS)
        self.reject(self.stream('get', 'nodes', suffix='stderr'), b'warning')
        task = self.stream('--address', suffix='stderr')
        self.assertEqual(self.raw(task), CTR_WARNINGS)
        self.reject(task, CTR_WARNINGS+b'failure\n')

    def test_report_and_derived_documents_are_recomputed(self):
        for role in ('protocol.json', 'initial-capacity.json', 'warmup.json',
                     'warmup-cleanup.json', 'worker-capacity.json', 'memory.json',
                     'cleanup.json', 'process-cleanup.json'):
            with self.subTest(role=role):
                self.reject(role, self.raw(role)+b'\n')
        for field, key, value in (('metrics', 'worker.mib_per_pod', 1),
                                  ('counts', 'pods.ready', 99),
                                  ('resolved_inputs', 'pods', 100.0)):
            changed = deepcopy(self.result)
            changed[field][key] = value
            (self.root/'result.json').write_bytes(canonical_json(changed)+b'\n')
            with self.subTest(field=field):
                self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
                self.assertEqual(replay(self.root)['status'], 'held')

    def test_probes_placement_and_runtime_must_support_recorded_result(self):
        rows = [r for r in self.commands if r['argv'] == list(measurement.COMMAND)]
        self.assertEqual(len(rows), 2)
        for row in rows:
            role = row['receipt']+'.stdout'
            sample = decode_json(self.raw(role))
            sample['samples'][-1]['after_ns'] += 10**9
            self.reject(role, canonical_json(sample))
        role = self.stream('get', 'nodes', index=-1)
        node_list = decode_json(self.raw(role))
        node_list['items'][-1]['status']['nodeInfo']['systemUUID'] = RUN_ID
        self.reject(role, canonical_json(node_list))
        role = self.stream('info', index=-1)
        config = decode_json(self.raw(role))
        config['config']['sandboxImage'] += '-other'
        self.reject(role, canonical_json(config))
        role = self.stream('ps', index=-3)
        rows = decode_json(self.raw(role))
        rows['containers'][0]['state'] = 'CONTAINER_EXITED'
        self.reject(role, canonical_json(rows))
        role = self.commands[-1]['receipt']+'.stdout'
        result = decode_json(self.raw(role))
        result['alive'] = [900]
        self.reject(role, canonical_json(result))

    def test_cleanup_retries_preserve_admission_and_ownership(self):
        for phase in ('warmup', 'measured'):
            request = workload.request(self.wire.run, warmup=phase == 'warmup')
            name = request['metadata']['name']
            before = next(self.commands[i-1] for i, row in enumerate(self.commands)
                          if row['argv'][3:6] == ['delete', '--raw', kube_sleep.JOB_API+name])
            self.assertEqual(before['argv'][3:6], ['get', 'job', name])
            role = before['receipt']+'.stdout'
            for path, value in ((('spec', 'parallelism'), 99), (('status', 'failed'), 1)):
                with self.subTest(phase=phase, path=path):
                    job = decode_json(self.raw(role))
                    job[path[0]][path[1]] = value
                    self.reject(role, canonical_json(job))
        role = self.stream('get', 'job', name, index=-2)
        job = decode_json(self.raw(role))
        job['metadata']['deletionTimestamp'] = '2026-01-01T10:01:00Z'
        self.reject(role, canonical_json(job))
        for operation, field, key in (('pods', 'items', 'id'), ('ps', 'containers', 'id'),
                                      ('ps', 'containers', 'podSandboxId')):
            role = self.stream(operation, index=-2)
            doc = decode_json(self.raw(role))
            first, second = doc[field]
            first[key], second[key] = second[key], first[key]
            with self.subTest(operation=operation, key=key):
                self.reject(role, canonical_json(doc))
        role = self.stream('get', '--raw', index=-2)
        pods = decode_json(self.raw(role))
        app, = pods['items'][0]['status']['containerStatuses']
        app['containerID'] = 'containerd://'+self.wire.group.apps[1]['id']
        self.reject(role, canonical_json(pods))

    def test_baseline_cannot_include_future_pods_or_native_ids(self):
        group = self.wire.group
        role = self.stream('--address')
        self.reject(role, self.raw(role)+group.apps[0]['id'].encode()+b' 700 RUNNING\n')
        role = self.stream('--address', index=-2)
        retired = self.wire.cache.application['status']['id']
        self.reject(role, self.raw(role)+retired.encode()+b' 777 RUNNING\n')
        other = deepcopy(group.apps[0])
        other['labels'].update({'io.kubernetes.pod.uid': RUN_ID, 'io.kubernetes.pod.name': 'other'})
        self.reject(self.stream('ps'), canonical_json({'containers': [other]}))
        role = self.stream('get', '--raw', index=1)
        doc = decode_json(self.raw(role))
        statuses = group.pods[0]['status']['containerStatuses']
        doc['items'][0]['status']['containerStatuses'] = statuses
        self.reject(role, canonical_json(doc))
        for change in ({'uid': group.pods[0]['metadata']['uid']},
                       {'labels': {**self.wire.run.labels, 'app': 'flannel'}}):
            doc = decode_json(self.raw(role))
            doc['items'][0]['metadata'].update(change)
            self.reject(role, canonical_json(doc))

    def test_exited_application_can_outlast_its_sandbox(self):
        role = self.stream('pods', index=-2)
        replace_artifact(self.root, self.result, role, canonical_json({'items': []}))
        (self.root/'result.json').write_bytes(canonical_json(self.result))
        report = replay(self.root)
        self.assertEqual(report['status'], 'worker_memory_verified', report)

    def test_terminating_records_cannot_switch_owner_runtime_or_image(self):
        for op, key, field, value in (('pods', 'items', 'runtimeHandler', 'kata-qemu'),
                                      ('pods', 'items', 'labels', self.wire.deleted[0]),
                                      ('ps', 'containers', 'imageRef', 'sha256:'+'f'*64)):
            role = self.stream(op, index=-2)
            doc = decode_json(self.raw(role))
            row = doc[key][0]
            if field == 'labels':
                row[field]['batch.kubernetes.io/controller-uid'] = value
            else:
                row[field] = value
            with self.subTest(field=field):
                self.reject(role, canonical_json(doc))

    def test_background_pod_cannot_claim_current_or_retired_task_in_final_list(self):
        matches = [r for r in self.commands if r['argv'][-1].startswith('/api/v1/pods?')]
        role = matches[-1]['receipt']+'.stdout'
        for key, cid in (('containerStatuses', self.wire.group.apps[0]['id']),
                         ('initContainerStatuses', self.wire.cache.application['status']['id']),
                         ('ephemeralContainerStatuses', self.wire.group.sandboxes[0]['id'])):
            doc = decode_json(self.raw(role))
            background = doc['items'][0]
            self.assertEqual(background['metadata']['name'], 'flannel')
            background['status'][key] = [{'name': 'flannel', 'restartCount': 0,
                                          'containerID': 'containerd://'+cid}]
            with self.subTest(field=key):
                self.reject(role, canonical_json(doc))

    def test_bad_cri_attempt_and_unrepresentable_quantity_hold(self):
        for operation in ('inspect', 'inspectp'):
            role = self.stream(operation)
            doc = decode_json(self.raw(role))
            doc['status']['metadata']['attempt'] = False
            self.reject(role, canonical_json(doc))
        role = self.stream('inspectp')
        doc = decode_json(self.raw(role))
        doc['info']['image'] = 'another-pause'
        self.reject(role, canonical_json(doc))
        role = self.stream('get', 'nodes')
        doc = decode_json(self.raw(role))
        doc['items'][0]['status']['capacity']['memory'] = '9'*1000001
        self.reject(role, canonical_json(doc))

    def test_failed_outcome_stays_held_with_intact_native_evidence(self):
        changed = deepcopy(self.result)
        changed['outcome'] = {'status': 'execution_failed', 'detail': 'failed'}
        changed['acceptance']['passed'] = False
        (self.root/'result.json').write_bytes(canonical_json(changed))
        self.assertFalse(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        with patch.object(workload.MemoryRun, 'create', side_effect=AssertionError):
            self.assertEqual(replay(self.root)['status'], 'held')

    def test_unconsumed_stream_or_oversized_manifest_holds(self):
        changed = deepcopy(self.result)
        replace_artifact(self.root, changed, 'command-0001.stdin', b'extra')
        (self.root/'result.json').write_bytes(canonical_json(changed))
        self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        self.assertIn('Unconsumed', replay(self.root)['reason'])
        changed['artifacts']['commands.jsonl']['size'] = 512*1024**2
        (self.root/'result.json').write_bytes(canonical_json(changed))
        with patch.object(result_bundle, '_validate_receipt', side_effect=AssertionError):
            self.assertEqual(replay(self.root)['status'], 'held')


class KataMemoryReplayTests(MovedResult):
    """Exercise unmodified, relocated evidence and failures specific to Kata."""

    def test_both_kata_arms_with_owned_and_shared_registry(self):
        for arm in ('kata-qemu', 'kata-fc'):
            for shared in (False, True):
                with self.subTest(runtime=arm, shared=shared):
                    self.publish(arm, shared=shared)
                    self.assertTrue(self.result['acceptance']['passed'])
                    self.assertEqual(self.result['resolved_inputs'],
                                     {'runtime': arm, 'pods': 100, 'sleep_time': 6000})
                    self.assertEqual(self.wire.created, ['warmup', 'measured'])
                    self.assertEqual(len(self.wire.deleted), 2)
                    self.assertEqual(len(self.wire.native.absences), 200)
                    self.assertEqual(len(self.wire.native.batches), 13)
                    self.assertEqual(sum(r['argv'][-2:] == ['tasks', 'list']
                                         for r in self.commands), 4)
                    with (patch.object(execution, 'capture', side_effect=AssertionError),
                          patch.object(kata, 'verify_archive', side_effect=AssertionError),
                          patch.object(kube_sleep.time, 'sleep', side_effect=AssertionError)):
                        report = replay(self.root)
                    self.assertEqual(report['status'], 'worker_memory_verified', report)
                    self.assertEqual(report['native_commands'], len(self.commands))
                    self.assertFalse(report['scientific_qualified'])
                    self.assertEqual(report['measurement']['mib_per_pod'], -1)

    def test_kata_identity_and_cleanup_changes_withhold_the_estimate(self):
        for arm in ('kata-qemu', 'kata-fc'):
            with self.subTest(runtime=arm):
                self.publish(arm)
                self.assertEqual(replay(self.root)['status'], 'worker_memory_verified')
                role = self.stream('inspectp')
                sandbox = decode_json(self.raw(role))
                sandbox['info']['runtimeOptions'] = {'path': '/tmp/replacement'}
                self.reject(role, canonical_json(sandbox))
                role = self.stream('get', 'runtimeclass', index=-1)
                row = decode_json(self.raw(role))
                row['metadata']['uid'] = RUN_ID
                self.reject(role, canonical_json(row))
                role = self.stream('inspect', 'continuum-kata-'+self.wire.run.worker.uuid, index=-1)
                collector, = decode_json(self.raw(role))
                collector['Config']['Labels']['io.continuum.owner'] = 'another'
                self.reject(role, canonical_json([collector]))
                role = self.stream('pods', index=-2)
                rows = decode_json(self.raw(role))
                rows['items'][0]['runtimeHandler'] = ''
                self.reject(role, canonical_json(rows))
                native = [r for r in self.commands if r['argv'][-1] == kata.trace.NATIVE]
                role = native[-1]['receipt']+'.stdout'
                rows = decode_json(self.raw(role))
                rows[-1]['vmm']['executable_sha256'] = 'e'*64
                self.reject(role, canonical_json(rows))
                changed = deepcopy(self.result)
                changed['resolved_inputs']['runtime'] = 'runc'
                (self.root/'result.json').write_bytes(canonical_json(changed)+b'\n')
                self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
                self.assertEqual(replay(self.root)['status'], 'held')
