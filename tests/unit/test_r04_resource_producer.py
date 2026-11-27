"""Native-shaped checks for the optional R04 producer acquisition."""

import hashlib
import json
import sys
from types import SimpleNamespace
import unittest

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.empty_kata import resource_producer, timing_inputs
from modules.benchmarks.wasm_memory import metrics_producer
from modules.software.kube_kata import metrics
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
        return command(self.controller, ('kubectl', *argv))

    def nodes(self, *, query):
        """The ordinary path rechecks both enrolled Node identities."""
        query('get', 'nodes')
        query('get', 'runtimeclass')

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
                 'raw_ns': [100, 101], 'realtime_ns': [200, 201]}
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
