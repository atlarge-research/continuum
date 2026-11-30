"""Native-shaped checks for the optional R04 producer acquisition."""

# Direct replay enters subordinate checks with native-shaped evidence.
# pylint: disable=protected-access
from copy import deepcopy
import hashlib
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.empty_kata import descriptor, resource_producer, timing_inputs
from modules.benchmarks.empty_kata import resource_producer_replay as replay
from modules.benchmarks.image_classification.runtime import _delete_options
from modules.benchmarks.wasm_memory import metrics_producer
from modules.software.kube_kata import artifact, metrics
from tests.unit import test_kata_metrics


class NativeRun:
    """Provide the same command receipts and use the actual producer inspection."""

    def __init__(self, fault=None):
        self.controller = SimpleNamespace(name='controller', vm_id=1)
        self.worker = SimpleNamespace(name='worker', vm_id=2)
        self.reference = '127.0.0.1:15300/metrics-server@'+metrics.R04_CAPTURE_LEAF
        self.option = {'kubelet_insecure_tls': True, 'r04_selection_capture': True}
        self.native = test_kata_metrics.KataMetricsTests().native(
            reference=self.reference, option=self.option,
            capture_node='controller', capture_second_node='worker')
        self.native['deployment']['metadata']['uid'] = '10f01be1-4830-4bca-b6af-4b467477b689'
        metadata = self.native['pod']['metadata']
        metadata['uid'] = '739e594d-0396-486a-a040-ef2cb272ab5e'
        metadata['ownerReferences'][0]['uid'] = '0e2a7e14-2a3c-4c42-b36e-f65ffe6dbe60'
        self.native['replica']['metadata'].update(
            uid=metadata['ownerReferences'][0]['uid'])
        self.native['replica']['metadata']['ownerReferences'][0]['uid'] = (
            self.native['deployment']['metadata']['uid'])
        self.native['pod']['status']['containerStatuses'][0]['state'] = {'running': {}}
        self.mount = ('/var/lib/kubelet/pods/'+metadata['uid']
                      +'/volumes/kubernetes.io~empty-dir/tmp-dir')
        self.native['inspect']['status'].update(
            labels={'io.kubernetes.pod.uid': metadata['uid']},
            mounts=[{'containerPath': '/tmp', 'hostPath': self.mount, 'readonly': False}])
        self.native['inspect']['info'] = {'pid': 1620}
        self.node_identities = {2: {'boot_id': '7b7f8e0d-f702-49f1-a0dc-17051d9c2d01',
                                    'node_uid': '31d18aa4-70ad-4ca0-a0c2-842c507445c1'}}
        self.node_artifact = SimpleNamespace(source={'patch_sha256': timing_inputs.R04_PATCH_SHA256,
                                                      'commit': timing_inputs.R04_SOURCE_COMMIT})
        self.serial = 0
        self.reads = 0
        self.artifacts = {}
        self.saved = {}
        self.fault = fault
        self.limits = []

    def kube(self, *argv, command):
        """Use the controller principal for this fixture's activity check."""
        return command(self.controller, (*replay.KUBE, *argv))

    def nodes(self, *, query):
        """The ordinary path rechecks both enrolled Node identities."""
        query('get', 'nodes', '-o', 'json')
        query('get', 'runtimeclass', 'kata-qemu', '-o', 'json')

    def save(self, role, raw):
        """Keep an authenticated-output-shaped role and byte payload."""
        self.artifacts[role] = 'benchmark/'+role
        self.saved[role] = raw

    def command(self, guest, argv, *, payload, timeout, stream_limit):
        """Serve the same typed command responses and retain partial failures."""
        assert 0 < timeout <= 7
        self.serial += 1
        name = f'command-{self.serial:04d}'
        self.limits.append(stream_limit)
        self.save(name+'.stderr', b'')
        if payload is not None:
            self.save(name+'.stdin', payload)
            assert guest == self.worker and argv[-1] == metrics_producer.READ_PREFIX
            request = json.loads(payload)
            assert request == {'mount': self.mount, 'filename': 'continuum-r04-selection.jsonl',
                               'pid': 1620, 'limit': metrics_producer.PREFIX_LIMIT,
                               'boot_id': self.node_identities[2]['boot_id']}
            self.reads += 1
            raw = self.prefix(request)
        elif 'deployment' in argv:
            raw = canonical_json(self.native['deployment'])
        elif 'replicasets' in argv:
            raw = canonical_json({'items': [self.native['replica']]})
        elif 'pods' in argv:
            raw = canonical_json({'items': [self.native['pod']]})
        elif 'inspect' in argv or 'inspecti' in argv:
            assert guest == self.worker
            raw = canonical_json(self.native['inspect' if 'inspect' in argv else 'image'])
        elif 'nodes' in argv:
            raw = canonical_json({'items': self.native.get('nodes', [])})
        elif 'runtimeclass' in argv:
            raw = b'{"handler":"kata-qemu"}'
        else:
            assert guest == self.controller
            raw = b'{}'
        self.save(name+'.stdout', raw)
        if self.fault == 'before_timeout' and argv[-1] == metrics_producer.READ_PREFIX \
                and self.reads == 1:
            raise TimeoutError('producer read expired')
        return raw

    def prefix(self, request):
        """Frame the exact deterministic growing prefix."""
        body = b'{"ordinal":1}\n'
        if self.reads == 2:
            body = b'{"ordinal":2}\n' if self.fault == 'rewrite' else body+b'{"ordinal":2}\n'
        frame = {'boot_id': request['boot_id'], 'pid': request['pid'], 'prefix_bytes': len(body),
                 'size_after': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                 'start_ticks': 622 if self.fault == 'restart' and self.reads == 2 else 621,
                 'writer_fd': 5, 'inode': 27, 'device': 11,
                 'raw_ns': [100*self.reads, 100*self.reads+1],
                 'realtime_ns': [200*self.reads, 200*self.reads+1]}
        return canonical_json(frame)+b'\n'+body


class R04ResourceProducerTests(unittest.TestCase):
    """Bind the same live producer or preserve the exact reason for a hold."""

    def test_capture_retains_full_route_attempts_and_holds_changed_inputs(self):
        """Keep native attempts and withhold a pair on identity or custody failure."""
        for fault in (None, 'rewrite', 'restart', 'wrong_config', 'before_timeout', 'reserve'):
            with self.subTest(fault=fault):
                run = NativeRun(fault)
                if fault == 'wrong_config':
                    run.native['image']['status']['id'] = metrics.CAPTURE_CONFIG
                if fault == 'reserve':
                    run.serial = resource_producer.ADMISSION_LIMIT
                image = run.reference, run.option
                capture = resource_producer.Capture(run, lambda image=image: image)
                capture.observe('before')
                capture.observe('after')
                capture.finish()
                receipt = json.loads(run.saved[resource_producer.ROLE])
                self.assertEqual(receipt['capture_status'], 'captured' if fault is None else 'held')
                self.assertTrue(receipt['successor_source_observed'])
                self.assertFalse(receipt['http_attribution_qualified'])
                self.assertFalse(receipt['scientific_qualified'])
                if fault == 'reserve':
                    self.assertEqual(receipt['attempts'], {'before': [], 'after': []})
                    continue
                if fault != 'wrong_config':
                    self.assertEqual(run.limits, ([resource_producer.AUX_STREAM_LIMIT]*7 +
                                                  [resource_producer.PREFIX_STREAM_LIMIT])*2)
                if fault is None:
                    self.assertEqual(receipt['snapshots']['after']['producer']['node'], 'worker')
                    after = receipt['attempts']['after'][-1]
                    self.assertEqual(receipt['snapshots']['after']['command'], after['command'])
                    self.assertEqual(set(after['streams']), {'stdin', 'stdout', 'stderr'})
                if fault == 'before_timeout':
                    attempt = receipt['attempts']['before'][-1]
                    self.assertFalse(attempt['command_succeeded'])
                    self.assertEqual(attempt['vm_id'], run.worker.vm_id)
                    self.assertEqual(attempt['argv'][-1], metrics_producer.READ_PREFIX)
                    self.assertEqual(set(attempt['streams']), {'stdin', 'stdout', 'stderr'})
                    self.assertEqual(set(receipt['snapshots']), {'after'})

    def test_scoped_transport_retains_only_the_configured_output_bound(self):
        """Retain exact available bytes up to the caller's smaller transport limit."""
        with self.assertRaises(execution.CaptureFailure) as raised:
            execution.capture((sys.executable, '-I', '-c', 'print("x"*65536)'), None, 5,
                              stream_limit=4096)
        self.assertEqual(raised.exception.stdout, b'x'*4096)
        self.assertEqual(raised.exception.stderr, b'')

    def test_portable_replay_consumes_original_eight_commands_per_snapshot(self):
        """Reconstruct both exact routes and reject resealed identity/request substitutions."""
        run = NativeRun()
        run.node_identities[1] = {'boot_id': '1c63ba69-6cb3-4cbe-b6e4-bca037786f44',
                                  'node_uid': '0eb69fa8-3a8a-45cc-9679-78e8695368b1'}
        roles = {'controller': 1, 'worker': 2}
        ips = {'192.0.2.2', '192.0.2.3'}
        run.native['nodes'] = [{
            'metadata': {'name': name, 'uid': run.node_identities[vm]['node_uid']},
            'status': {'nodeInfo': {'bootID': run.node_identities[vm]['boot_id']},
                       'addresses': [{'type': 'InternalIP', 'address': f'192.0.2.{vm+1}'}],
                       'conditions': [{'type': 'Ready', 'status': 'True'}],
                       'daemonEndpoints': {'kubeletEndpoint': {'Port': 10250}}}}
            for name, vm in roles.items()]
        image = run.reference, run.option
        capture = resource_producer.Capture(run, lambda: image)
        capture.observe('before')
        capture.observe('after')
        capture.finish()
        summary = json.loads(run.saved[resource_producer.ROLE])
        ledger = {item['command']: {'receipt': item['command'], 'vm_id': item['vm_id'],
            'argv': item['argv'].copy(), 'returncode': 0}
            for phase in summary['attempts'].values() for item in phase}
        bound = SimpleNamespace(artifacts={role: {'path': path} for role, path
                                          in run.artifacts.items()},
                                read=lambda role, _cap: run.saved[role])
        identities = {str(vm): identity for vm, identity in run.node_identities.items()}
        with patch.object(replay, '_scope', return_value=(
                roles, identities, 'worker', ips, *image)):
            snapshots, routes, ranges = replay._prefixes(bound, ledger, summary)
            self.assertEqual(routes['controller']['endpoint'],
                             'https://192.0.2.2:10250/metrics/resource')
            self.assertEqual(routes['worker']['endpoint'],
                             'https://192.0.2.3:10250/metrics/resource')
            self.assertEqual(ranges, {'before': ('command-0001', 'command-0008'),
                                      'after': ('command-0009', 'command-0016')})
            self.assertTrue(snapshots['after'].body.startswith(snapshots['before'].body))
            for change in ('vm', 'port', 'process', 'request', 'exit_type', 'success_type'):
                with self.subTest(change=change):
                    trial = deepcopy(summary)
                    commands = deepcopy(ledger)
                    streams = run.saved.copy()
                    trial_bound = SimpleNamespace(artifacts=bound.artifacts,
                        read=lambda role, _cap, streams=streams: streams[role])
                    if change == 'vm':
                        commands['command-0016']['vm_id'] = 1
                        trial['attempts']['after'][-1]['vm_id'] = 1
                    elif change == 'port':
                        nodes = json.loads(streams['command-0009.stdout'])
                        kubelet = nodes['items'][1]['status']['daemonEndpoints']['kubeletEndpoint']
                        kubelet['Port'] = 9
                        streams['command-0009.stdout'] = canonical_json(nodes)
                    elif change == 'process':
                        trial['snapshots']['after']['producer']['inode'] += 1
                    elif change == 'request':
                        request = json.loads(streams['command-0016.stdin'])
                        request['filename'] = 'foreign.jsonl'
                        streams['command-0016.stdin'] = canonical_json(request)
                    elif change == 'exit_type':
                        commands['command-0016']['returncode'] = False
                    else:
                        trial['attempts']['after'][-1]['command_succeeded'] = 1
                    with self.assertRaises(ValueError):
                        replay._prefixes(trial_bound, commands, trial)

    def test_cleanup_replay_requires_exact_precondition_and_job_identity(self):
        """Use the original measured DELETE receipt, rather than cleanup status alone."""
        job = {'metadata': {'name': 'kata-measured',
                            'uid': '739e594d-0396-486a-a040-ef2cb272ab5e'}}
        uid = job['metadata']['uid']
        label = 'command-0017'
        streams = {label+'.stdin': canonical_json(_delete_options(uid)),
                   label+'.stderr': b'', label+'.stdout': canonical_json({'kind': 'Job', **job})}
        inputs = SimpleNamespace(receipt={'workload_cleanup': {'status': 'succeeded'}},
            read=lambda role, _cap: streams[role], document=lambda _role: {'job_uid': uid})
        uri = '/apis/batch/v1/namespaces/default/jobs/kata-measured'
        argv = [*replay.KUBE, 'delete', '--raw', uri, '-f', '-']
        ledger = {label: {'receipt': label, 'vm_id': 1, 'returncode': 0, 'argv': argv}}
        self.assertEqual(replay._cleanup(inputs, ledger, job, 1), label)
        streams[label+'.stdin'] = canonical_json(_delete_options('foreign'))
        with self.assertRaisesRegex(ValueError, 'deletion identity'):
            replay._cleanup(inputs, ledger, job, 1)

    def test_phase_requires_owner_fences_and_cleanup_after_the_acquisition(self):
        """A valid path is rejected when resource clocks or command ordering drift."""
        run = NativeRun()
        owner = run.node_identities[2]['boot_id']

        def command(number):
            return f'command-{number:04d}'

        samples = [{'commands': [{'receipt': command(10)}], 'owner_before_ns': 150,
                    'owner_after_ns': 160}]
        coverage = {'submission': {'command': {'line': 3}}, 'resource_replay': {
            'owner_boot_id': owner, 'samples': samples, 'clock_window': {
                'historical_cutoff': {'status': 'right_edge_observed'},
                'measured_completion': {'owner_enclosed': True, 'command': command(12)},
                'samples': [{'owner_enclosed': True}]}}}
        docs = {'timing-inputs.json': {'source': run.node_artifact.source},
                'measured.completed.json': {'job': {}}}
        clock_role = timing_inputs.RESOURCE_CLOCK_ROLE
        clock_doc = {'cutoff': {'job_recheck': {'command': command(13)}}}
        artifacts = {role: {'path': 'benchmark/'+role}
                     for role in (clock_role, 'resource-inputs.json')}
        inputs = SimpleNamespace(
            document=docs.__getitem__, read=lambda _role, _cap: canonical_json(clock_doc),
            receipt={'deployment_teardown': {'status': 'succeeded'}}, artifacts=artifacts)
        report = {'resource_clock': 'benchmark/'+clock_role,
                  'resource_inputs': 'benchmark/resource-inputs.json'}
        ranges = {'before': (command(2), command(3)), 'after': (command(14), command(15))}
        ledger = dict.fromkeys(map(command, (2, 3, 5, 10, 12, 13, 14, 15, 16, 20)))
        snapshots = {stage: SimpleNamespace(evidence={
            'owner_boot_id': owner, 'owner_raw_ns': bracket})
            for stage, bracket in {'before': [90, 100], 'after': [210, 220]}.items()}
        options = {'snapshots': snapshots, 'routes': {'controller': {'vm_id': 1,
                   'role': 'controller'}}, 'ranges': ranges, 'coverage': coverage}
        with (patch.object(replay, '_outer_clock_fences', return_value=(120, 200)),
              patch.object(replay, '_cleanup', return_value=command(20)) as cleanup):
            phase = replay._phase(inputs, ledger, report, **options)
            self.assertEqual(phase['status'], 'resource_bracketed')
            snapshots['after'].evidence['owner_raw_ns'] = [190, 220]
            with self.assertRaisesRegex(ValueError, 'enclose the resource observers'):
                replay._phase(inputs, ledger, report, **options)
            snapshots['after'].evidence['owner_raw_ns'] = [210, 220]
            cleanup.return_value = command(14)
            with self.assertRaisesRegex(ValueError, 'surround the measured Job'):
                replay._phase(inputs, ledger, report, **options)

    def test_portable_scope_rejects_resealed_wrong_benchmark_plan(self):
        """The result and raw prefix cannot substitute a different locked workload."""
        roles = {'controller': 1, 'worker': 2}
        expected = {**descriptor.OPTIONS, 'applications_per_worker': 100}
        selection = {'id': 'kata', 'type': 'empty_kata', 'resolved_vm_ids': [1, 2],
                     'config': {**expected, 'image_pins': {'worker': descriptor.IMAGE_PIN}}}
        phase = {'phase': 'benchmark', 'actions': [{
                 'kind': 'module_invocation', 'owner_kind': 'benchmark',
                 'owner_type': 'empty_kata', 'owner_id': 'kata',
                 'participant_capability': None, 'vm_ids': [1, 2]}],
                 'images': [{'owner': 'benchmark.stage:kata', 'role': 'worker',
                             'source_ref': descriptor.IMAGE_PIN['source_ref'],
                             'local_name': 'kata-empty-one', 'target_vm_ids': [2],
                             'platform': 'linux/amd64',
                             'expected_config_digest': descriptor.IMAGE_PIN['config_digest']}]}
        receipt = {'resolved_inputs': expected}
        replay._benchmark_scope(receipt, selection, [phase], roles)
        witness_sha = artifact.WITNESS_SHA256
        instrumented = {'resolved_inputs': {**expected, 'clock_witness_sha256': witness_sha}}
        replay._benchmark_scope(instrumented, selection, [phase], roles,
                                witness_sha256=witness_sha)
        wrong = {'resolved_inputs': {**expected, 'clock_witness_sha256': '0'*64}}
        for result, options in ((receipt, {'witness_sha256': witness_sha}),
                                (wrong, {'witness_sha256': witness_sha}), (instrumented, {})):
            with self.assertRaisesRegex(ValueError, 'R04 locked benchmark inputs differ'):
                replay._benchmark_scope(result, selection, [phase], roles, **options)
        tampered = {**selection, 'config': {**selection['config'], 'clock_witness_sha256': witness_sha}}
        with self.assertRaisesRegex(ValueError, 'R04 locked benchmark inputs differ'):
            replay._benchmark_scope(instrumented, tampered, [phase], roles,
                                    witness_sha256=witness_sha)
        for fault in ('type', 'count', 'assignment', 'action', 'image'):
            with self.subTest(fault=fault):
                scope, plan = deepcopy((selection, phase))
                if fault == 'type':
                    scope['type'] = 'empty'
                elif fault == 'count':
                    scope['config']['applications_per_worker'] = 1
                elif fault == 'assignment':
                    scope['resolved_vm_ids'] = [1]
                elif fault == 'action':
                    plan['actions'][0]['vm_ids'] = [1]
                else:
                    plan['images'][0]['target_vm_ids'] = [1]
                with self.assertRaisesRegex(ValueError, 'R04 locked benchmark'):
                    replay._benchmark_scope(receipt, scope, [plan], roles)
