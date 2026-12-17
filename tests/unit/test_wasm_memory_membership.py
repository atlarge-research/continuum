"""R12 list-and-watch membership evidence regressions."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from modules.benchmarks import result_bundle
from modules.benchmarks.wasm_memory import memory_clock
from modules.benchmarks.wasm_memory import memory_membership as membership

RUN = 'a'*32
JOB = 'r12-'+RUN


def native_job(version, *, deleted=False):
    """Minimal authenticated Job shape for watch state transitions."""
    metadata = {'name': 'owned', 'uid': 'job-uid', 'namespace': 'default',
                'resourceVersion': version}
    if deleted:
        metadata['deletionTimestamp'] = 'now'
    return {'kind': 'Job', 'apiVersion': 'batch/v1', 'metadata': metadata, 'status': {}}


def frames(*events):
    """Use the JSON-lines watch response format."""
    return b''.join(json.dumps({'type': event, 'object': obj}).encode()+b'\n'
                    for event, obj in events)


def portable_membership(root, fault=None, *, early=False):  # pylint: disable=too-many-locals
    """Seal actual-shaped routed command receipts for both phase fences."""
    (root/'benchmark').mkdir(mode=0o700)
    paths, log = {}, []

    def save(role, obj):
        path = 'benchmark/'+role
        (root/path).write_bytes(obj if isinstance(obj, bytes) else json.dumps(obj).encode())
        paths[role] = path

    def command(args, wire, when):
        label = f'command-{when:04d}'
        log.append({'receipt': label, 'vm_id': 1, 'returncode': 0,
                    'argv': memory_clock.KUBE+args})
        save(label+'.stdout', wire)
        save(label+'.stderr', b'')
        return {'receipt': label, 'before_ns': when*10, 'after_ns': when*10+1}

    def job_at(version):
        obj = native_job(version)
        obj['metadata']['name'] = JOB
        return obj

    def pod_at(index, version):
        return {'kind': 'Pod', 'apiVersion': 'v1', 'spec': {'nodeName': 'worker'},
            'metadata': {'name': f'pod-{index}', 'uid': f'uid-{index}', 'namespace': 'default',
                'resourceVersion': version, 'ownerReferences': [
                    {'controller': True, 'kind': 'Job', 'name': JOB, 'uid': 'job-uid'}]},
            'status': {'phase': 'Running', 'containerStatuses': [{'name': 'empty',
                'restartCount': 0, 'state': {'running': {}},
                'containerID': f'containerd://c{index}'}]}}

    pods = {f'pod-{i}': f'uid-{i}' for i in range(10)}
    proof = {'job_uid': 'job-uid', 'nodes': {'1': {}, '2': {}},
             'pods': {uid: {'container_id': f'c{i}'} for i, uid in enumerate(pods.values())}}
    save('runtime-proof.json', proof)
    save('after.runtime-proof.json', proof)
    save('memory-window.json', {'job_uid': 'job-uid', 'pod_uids': pods})
    save('cleanup.json', {'job_uid': 'job-uid', 'pod_uids': pods, 'absent': True})
    create = command(['create', '-f', '-', '-o', 'json'], job_at('created'), 25)
    delete = command(['delete', '--raw', membership.RESOURCES['jobs'][0]+'/'+JOB, '-f', '-'],
                     {}, 55)
    save(delete['receipt']+'.stdin', {'kind': 'DeleteOptions', 'apiVersion': 'v1',
        'propagationPolicy': 'Foreground', 'preconditions': {
            'uid': 'foreign' if fault == 'delete' else 'job-uid'}})
    lists, watches = {p: {} for p in ('baseline', 'loaded', 'final')}, {
        p: {} for p in ('baseline', 'loaded')}
    for offset, (resource, (_path, api, kind)) in enumerate(membership.RESOURCES.items()):
        first = [job_at('initial')] if resource == 'jobs' else [
            pod_at(i, 'init-'+str(i)) for i in range(10)]
        final = [job_at('final')] if resource == 'jobs' else [
            pod_at(i, 'final-'+str(i)) for i in range(10)]
        if resource == 'pods' and fault == 'mixed':
            final[0]['status']['containerStatuses'][0]['state']['terminated'] = {}
        if resource == 'pods' and fault == 'restart':
            first[0]['status']['containerStatuses'][0]['restartCount'] = False
        for phase, items, when in (('baseline', [], 1), ('loaded', first, 33),
                                   ('final', final, 52)):
            version = phase+'-list'
            lists[phase][resource] = {**command(['get', '--raw', membership.route(RUN, resource)],
                {'kind': kind+'List', 'apiVersion': api, 'metadata': {'resourceVersion': version},
                 'items': items}, when+2*offset), 'version': version}
        added = job_at('created') if resource == 'jobs' else pod_at(0, 'added')
        when = (27 if early else 60)+offset
        if fault == 'idle_before_create':
            when = 23+offset
        if fault == 'idle_after_loaded' and resource == 'pods':
            when = 34
        raw_idle = frames(('ADDED', added))
        if fault == 'expired' and resource == 'pods':
            raw_idle = frames(('ERROR', {'kind': 'Status', 'apiVersion': 'v1',
                                          'code': 410, 'reason': 'Expired'}))
        watches['baseline'][resource] = command(['get', '--raw',
            membership.route(RUN, resource, 'baseline-list')], raw_idle, when)
        tail = final[:-1] if resource == 'pods' and fault == 'tail' else final
        version = 'foreign' if resource == 'pods' and fault == 'version' else 'loaded-list'
        raw = frames(*[('MODIFIED', obj) for obj in final], *[('DELETED', obj) for obj in tail])
        watches['loaded'][resource] = command(['get', '--raw',
            membership.route(RUN, resource, version)], raw, 62+offset)
    save(membership.ROLE, {'kind': 'R12MemoryMembershipV2' if early else 'R12MemoryMembershipV1',
        'owner_boot': 'boot',
        'commands': {'create': create, 'delete': delete}, 'lists': lists, 'watches': watches,
        'errors': []})
    for phase, begin, end, population in (('baseline', 100, 200, {}), ('loaded', 400, 500, pods)):
        save(phase+'.json', {'phase': phase, 'pod_uids': population,
            'capture_bounds': {'owner_boot_id': 'boot'}, 'clock_capture': {
                'before_ns': begin, 'after_ns': end, 'reference': memory_clock.RAW_CLOCK}})
    save('commands.jsonl', b''.join(json.dumps(row).encode()+b'\n' for row in sorted(
        log, key=lambda row: row['receipt'])))
    result_bundle.write_result_bundle(root, result={
        'run_id': RUN, 'procedure_id': 'wasm_memory', 'lock_sha256': 'sha256:'+'b'*64,
        'resolved_inputs': {'arm': 'runc-python', 'pods': 10, 'pass': 'memory', 'sleep_time': 6000},
        'observed_images': [], 'placements': [{'role': 'worker', 'vm_id': 2,
            'runtime_node': 'worker', 'guest_name': 'worker'}], 'counts': {}, 'metrics': {},
        'outcome': {'status': 'succeeded', 'detail': None},
        'workload_cleanup': {'status': 'succeeded', 'detail': None},
        'deployment_teardown': {'status': 'succeeded', 'requested': True, 'detail': None}},
        expected_artifact_roles=(membership.ROLE,), artifact_paths=paths)


class WasmMemoryMembershipTests(unittest.TestCase):
    """Prove start-to-final state continuity and the post-window deletion fence."""

    def test_exact_final_version_precedes_deletion_in_contiguous_stream(self):
        """Accept a complete stream that visits the final live version."""
        initial, final, terminating = (native_job('start'), native_job('final'),
                                       native_job('terminating', deleted=True))
        raw = frames(('MODIFIED', final), ('MODIFIED', terminating), ('DELETED', terminating))
        membership.verify_watch(raw, 'jobs', [initial], [final], 'owned', 'job-uid', {}, 'worker')

    def test_optional_lists_leave_time_for_the_required_phase(self):
        """A tight deadline holds observation without consuming phase time."""
        run = SimpleNamespace(deadline=100, kube=Mock())
        capture = membership.Capture(run)
        with patch.object(membership.time, 'monotonic', return_value=0):
            capture.snapshot('baseline', reserve=95)
        run.kube.assert_not_called()
        self.assertIn('insufficient deadline', capture.errors[0])

    def test_loaded_rejects_gap_terminal_drift_and_deletion_before_final(self):
        """Require complete native history through cleanup."""
        initial, final, terminating = (native_job('start'), native_job('final'),
                                       native_job('terminating', deleted=True))
        drift = deepcopy(final)
        drift['metadata']['resourceVersion'] = 'drift'
        drift['status']['failed'] = 1
        for events in ((('MODIFIED', final),),
                       (('MODIFIED', terminating), ('DELETED', terminating)),
                       (('MODIFIED', drift), ('MODIFIED', final), ('DELETED', terminating)),
                       (('ERROR', {'code': 410}), ('MODIFIED', final), ('DELETED', terminating))):
            with self.subTest(events=events), self.assertRaises(ValueError):
                membership.verify_watch(frames(*events), 'jobs', [initial], [final],
                                        'owned', 'job-uid', {}, 'worker')

    def test_idle_requires_owned_added_event_and_no_prior_change(self):
        """Bind idle absence through the first owned creation event."""
        expected = native_job('create')
        membership.verify_watch(frames(('ADDED', expected)), 'jobs', [], None,
                                'owned', 'job-uid', {}, 'worker')
        foreign = {**expected, 'metadata': {**expected['metadata'], 'uid': 'other'}}
        for raw in (b'', frames(('MODIFIED', expected)),
                    frames(('ADDED', foreign), ('ADDED', expected))):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                membership.verify_watch(raw, 'jobs', [], None, 'owned', 'job-uid', {}, 'worker')

    def test_portable_replay_requires_scoped_get_and_exact_cleanup(self):
        """The moved portable result verifies only with matching routes and all deletion tails."""
        for fault in (None, 'delete', 'version', 'tail', 'mixed', 'restart'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)/'original'
                root.mkdir(mode=0o700)
                portable_membership(root, fault)
                report = membership.replay(root.rename(root.with_name('moved')))
                self.assertEqual(report['status'], 'held' if fault else 'api_membership_verified',
                                 report)
                self.assertEqual(report['loaded_running'], None if fault else 10)
                self.assertEqual(report['idle_absence'], fault is None)

    def test_early_idle_watches_are_between_create_and_both_loaded_lists(self):
        """Read early watches and retain explicit native expiration or out-of-order holds."""
        for fault in (None, 'idle_before_create', 'idle_after_loaded', 'expired'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                portable_membership(root, fault, early=True)
                report = membership.replay(root)
                if fault is None:
                    self.assertEqual(report['status'], 'api_membership_verified', report)
                else:
                    self.assertEqual(report['status'], 'held', report)
                    self.assertIn('410 Expired' if fault == 'expired' else 'order or time',
                                  report['holds'][0])

    def test_watch_preserves_deadline_and_attempts_other_scope_after_failure(self):
        """Skip unsafe optional calls and isolate a failed Job watch from the Pod watch."""
        run = SimpleNamespace(deadline=115, directory=Path(RUN))
        capture = membership.Capture(run)
        capture.lists['baseline'] = {key: {'version': key+'-rv'} for key in membership.RESOURCES}
        with (patch.object(membership.time, 'monotonic', return_value=0),
              patch.object(capture, 'command') as observe):
            capture.watch('baseline', reserve=100)
            observe.assert_not_called()
            run.deadline = 200
            observe.side_effect = (OSError('transport'), b'pod bytes')
            capture.watch('baseline', reserve=100)
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(observe.call_args.args[1], 'pods')
        self.assertIn('baseline jobs', capture.errors[-1])
