"""Produce a complete two-Job stress bundle with inert native command replies."""

# pylint: disable=protected-access
import base64
from types import SimpleNamespace
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis
from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.inputs import Inputs
from tests.unit.test_stress_inputs import moved_inputs
from tests.unit.test_stress_runtime import (
    UID, binding_records, inspected_image, metric, node_list, pod_reply, worker_cpu,
)
from tests.unit.test_stress_workload import transcript


def _runc(boot, sandboxes, ticks):
    return {'boot_id': boot,
            'runc': {'path': '/usr/bin/runc', 'sha256': 'a'*64, 'version': 'runc version 1.1.12\n'},
            'containerd': {'pid': 100, 'start_ticks': 10, 'executable': '/usr/bin/containerd',
                           'sha256': 'b'*64},
            'shims': {sid: {'pid': i+200, 'start_ticks': ticks(i+200),
                'sha256': 'c'*64,
                'executable': '/usr/bin/containerd-shim-runc-v2',
                'argv': ['containerd-shim-runc-v2', '-id', sid, '-namespace', 'k8s.io']}
                for i, sid in enumerate(sandboxes)}}


class Native:
    """Supply raw responses to the live producer, leaving its checks and writer in place."""

    def __init__(self, run, missing, deletion_polls):
        self.run = run
        self.guests = {g.vm_id: SimpleNamespace(vm_id=g.vm_id, ip=g.ip,
            name=runtime.shared._hostname(g)) for g in (run.controller, *run.workers)}
        self.boots = {i: UID[:-1]+str(i) for i in self.guests}
        self.missing = missing
        self.deletion_polls = deletion_polls
        self.polls = 0
        self.remaining = 0
        self.present = False

    def ticks(self, pid):
        """Use the same numeric PIDs with new process generations after the warmup."""
        return pid+(0 if self.run.warming else 1000)

    def pod(self, index):
        """Return the same named Pod from its first appearance through completion."""
        pod = pod_reply(self.run, index, 'Running' if self.polls < 2 else 'Succeeded')
        name = list(self.run.hosts)[index % len(self.run.workers)]
        pod['spec']['nodeName'] = name
        pod['metadata']['labels'] = self.run._job_labels(self.run.uid)
        status = pod['status']['containerStatuses'][0]
        if self.run.warming:
            status['containerID'] = 'containerd://'+f'{index+110:064x}'
        return pod

    def _job(self):
        record = self.run.request
        record['metadata']['uid'] = ('b'+UID[1:]) if self.run.warming else UID
        uid = record['metadata']['uid']
        selector = {'matchLabels': {'batch.kubernetes.io/controller-uid': uid}}
        record['spec'].update(selector=selector, completionMode='NonIndexed', suspend=False)
        record['spec']['template']['metadata']['labels'] = self.run._job_labels(uid)
        count = self.run.count
        record['status'] = ({'active': count} if self.polls < 2 else
            {'succeeded': count, 'conditions': [{'type': 'Complete', 'status': 'True'}]})
        if self.remaining:
            record['metadata']['deletionTimestamp'] = '2026-12-18T07:51:14Z'
        return record

    def _kube(self, args):  # pylint: disable=too-many-return-statements
        run = self.run
        if args[0] == 'create':
            self.present, self.remaining, self.polls = True, 0, 0
            return self._job()
        if args[0] == 'delete':
            self.remaining = self.deletion_polls
            return self._job()
        if args[1] == 'job':
            if not self.present:
                return b''
            self.polls += 1
            if self.remaining:
                record = self._job()
                self.remaining -= 1
                self.present = self.remaining > 0
                return record
            return self._job()
        if args[1] == 'pods':
            return {'items': [self.pod(i) for i in range(run.count)] if self.present else []}
        if args[1] == 'nodes':
            return node_list(self.guests, self.boots)
        if args[-1].endswith('/nodes'):
            if self.missing:
                self.missing -= 1
                return {'items': []}
            return {'items': [metric(node) for node in run.hosts]}
        if args[-1].endswith('/pods'):
            rows = []
            if self.present and self.polls == 1:
                for i in range(run.count):
                    row = metric('stress-pod-'+str(i), pod=True)
                    row['metadata']['labels'].update({**run.labels, 'job-name': run.name,
                                                      'batch.kubernetes.io/job-name': run.name})
                    rows.append(row)
            return {'items': rows}
        raise AssertionError(args)

    def _worker(self, guest, args, payload):  # pylint: disable=too-many-return-statements
        run = self.run
        boot = self.boots[guest.vm_id]
        if args[-1] == runtime.WORKER_CPU:
            return dict(worker_cpu(len(run.samples)+1), boot_id=boot, boot_id_after=boot)
        if args[3] == 'pull':
            return f'Image is up to date for {run.config_digest}\n'.encode()
        if args[3] == 'inspecti':
            return inspected_image(run.reference)
        if args[3] == 'pods':
            return {'items': []}
        if args[3] == 'ps':
            return {'containers': []}
        if args[3] == 'info':
            return {'config': {'containerd': {'defaultRuntimeName': 'runc',
                'snapshotter': 'overlayfs', 'runtimes': {'runc': {
                    'runtimeType': 'io.containerd.runc.v2'}}}}}
        if payload is None:
            index = int(args[-1][1:], 16)-(110 if run.warming else 10)
            record, sandbox = binding_records(run, self.pod(index))
            record['info']['pid'] += index
            if args[3] in ('inspect', 'inspectp'):
                return record if args[3] == 'inspect' else sandbox
            source = record if args[-1] == record['status']['id'] else sandbox
            return {'ID': args[-1], 'Image': run.reference if source is record else 'pause-image',
                    'Spec': source['info']['runtimeSpec'], 'Snapshotter': 'overlayfs',
                    'SnapshotKey': args[-1], 'Runtime': {'Name': 'io.containerd.runc.v2'}}
        request = analysis.decode(payload)
        if request['action'] == 'process':
            index = request['pid']-500
            cid = f'{index+(110 if run.warming else 10):064x}'
            duration = b'10' if run.warming else b'60s'
            command = b'\0'.join((b'stress-ng', b'--cpu', b'1', b'--timeout', duration, b''))
            return {'boot_id': boot, 'host_pid': request['pid'], 'namespace_pid': 1,
                    'start_ticks': self.ticks(request['pid']), 'executable': '/usr/bin/stress-ng',
                    'executable_sha256': runtime.STRESS_SHA256,
                    'cmdline_sha256': analysis.sha(command), 'cgroup': '0::/kubepods/'+cid}
        if request['action'] == 'log':
            raw = transcript(run.warming)
            return {'boot_id': boot, 'path': request['path'], 'inode': 2, 'device': 1,
                    'data': base64.b64encode(raw).decode(), 'bytes': len(raw),
                    'sha256': analysis.sha(raw)}
        if request['action'] in ('runtime', 'stress-runtime-terminal'):
            return _runc(boot, request['sandboxes'], self.ticks)
        if request['action'] == 'gone':
            return {'boot_id': boot, 'absent': True, 'alive': []}
        raise AssertionError(request)

    def capture(self, name, guest, arguments, *, payload, timeout):
        """Return the raw captured streams without a subprocess."""
        del name, timeout
        row = (self._kube(arguments[3:]) if guest == self.run.controller
               else self._worker(guest, arguments, payload))
        return 0, row if isinstance(row, bytes) else canonical_json(row), b''


def native_bundle(root, workers=2, *, missing=0, deletion_polls=1):
    """Run both Jobs with synthetic guests, publish their evidence and move the directory."""
    profile = Inputs(moved_inputs(root, workers))
    directory = root/profile.token
    directory.mkdir(mode=0o700)
    run = runtime._Run(directory, None, profile.controller, profile.workers, profile.reference,
                       profile.config_digest, 8)
    native = Native(run, missing, deletion_polls)
    guests = {g.vm_id: g for g in (run.controller, *run.workers)}
    image, = profile.plan.phases[-1].images
    staged = SimpleNamespace(immutable_ref=profile.reference, identity=SimpleNamespace(
        config_digest=profile.config_digest, manifest_digest=image.source_manifest_digest))
    with (patch.object(runtime, '_Run', return_value=run),
          patch.object(runtime.shared, '_bound_images',
                       return_value=(guests, {'worker': (image, staged)})),
          patch.object(runtime.execution, 'capture', side_effect=AssertionError),
          patch.object(run, '_capture', side_effect=native.capture),
          patch.object(run, '_pause')):
        evidence = runtime.run_benchmark(profile.experiment, profile.plan, None, None, (), None,
                                         directory)
    retained = []
    for role in ('experiment.lock', 'infrastructure.invocation',
                 'infrastructure.guest_known_hosts'):
        name = profile.result['artifacts'][role]['path']
        (directory/name).write_bytes(profile.read(role))
        if role != 'experiment.lock':
            retained.append((role, name))
    runtime.finalize_result(SimpleNamespace(primary_failure=None, benchmark=evidence,
        directory=directory, phase_completed='benchmark', cleanup='verified',
        teardown_failure=None, delete_requested=True, run_id=profile.result['run_id'],
        retained_artifacts=tuple(retained), lock_sha256=profile.result['lock_sha256']))
    return directory.rename(root/'offline')
