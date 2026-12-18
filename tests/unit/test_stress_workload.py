"""Offline checks for the pinned stress-ng image, effective command and exit evidence."""

# pylint: disable=missing-function-docstring,protected-access
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks.stress.workload import check_binding, check_image, check_log
from tests.unit.test_stress_runtime import (
    PIN, UID, inspected_image, pod_reply, resource_status, run_fixture, sandbox_info, stress_info,
)


def transcript(warming=False):
    """Use complete CRI frames for the image's initial three stderr messages."""
    seconds = '10' if warming else '60'
    elapsed = '10.01s' if warming else '60.03s (1 min, 0.03 secs)'
    prefix = '2026-12-18T07:51:14.103775523+01:00 stderr F stress-ng: info:  [1] '
    return (prefix+'setting to a '+seconds+' second run per stressor\n'
            +prefix+'dispatching hogs: 1 cpu\n'
            +prefix+'successful run completed in '+elapsed+'\n').encode()


class StressWorkloadTests(unittest.TestCase):
    """Successful Job status and a matching digest alone cannot verify the workload."""

    def test_collection_keeps_bad_logs_without_accepting_them(self):
        valid = transcript()
        for body in (valid, transcript(True), b'', valid[:-1], valid+valid,
                     valid.replace(b'successful', b'failed'),
                     valid.replace(b'0.03 secs', b'8.03 secs'),
                     valid.replace(b'60.03s (1 min, 0.03 secs)', b'59.99s'),
                     valid.replace(b'60.03s (1 min, 0.03 secs)', b'600.00s (10 mins, 0.00 secs)'),
                     valid.replace(b'60.03s', b'10.00s'), valid.replace(b'1 cpu', b'2 cpu'),
                     valid.replace(b'stderr', b'stdout'), valid.replace(b' F ', b' P '),
                     valid.replace(b'[1]', b'[2]'), valid.replace(b'07:51', b'27:51')):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                run = run_fixture(Path(tmp))
                run.nodes[2] = {'boot_id': UID}
                pod = pod_reply(run, 0, 'Succeeded')
                name, uid = pod['metadata']['name'], pod['metadata']['uid']
                run.assigned[uid] = 'worker'
                log = {'boot_id': UID, 'inode': 42, 'device': 10, 'bytes': len(body),
                       'path': f'/var/log/pods/default_{name}_{uid}/empty/0.log',
                       'data': base64.b64encode(body).decode(),
                       'sha256': hashlib.sha256(body).hexdigest()}
                with patch.object(run, 'command', return_value=json.dumps(log).encode()):
                    if body == valid:
                        run._collect_log(pod)
                    else:
                        with self.assertRaises(ValueError):
                            run._collect_log(pod)
                saved = run.directory/run.artifacts['application-'+uid+'.cri']
                self.assertEqual(saved.read_bytes(), body)

    def test_warmup_and_image_defaults_are_distinct(self):
        check_log(transcript(True), '10')
        with self.assertRaises(ValueError):
            check_log(transcript(True).replace(b'10.01s', b'9.99s'), '10')
        with self.assertRaises(ValueError):
            check_log(transcript(), '10')
        check_image(inspected_image('pinned'))
        for invalid in ({'Entrypoint': ['/bin/false']}, {'Cmd': ['sleep', '60']},
                        {'Env': ['TIMEOUT=10']}, {'Env': ['TIMEOUT=30s']*2}):
            image = inspected_image('pinned')
            image['info']['imageSpec']['config'].update(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                check_image(image)

    def test_effective_command_and_limits_must_match_across_views(self):
        info = stress_info('app', '60s', 'pause', 'pinned', UID)
        status = resource_status()
        record = {'info': info, 'status': {'id': 'app', 'resources': {'linux': status},
                  'metadata': {'name': 'empty', 'attempt': 0},
                  'image': {'image': PIN['config_digest']}}}
        metadata = {'uid': UID, 'name': 'stress-pod-0', 'namespace': 'default', 'attempt': 0}
        sandbox = {'info': sandbox_info('pause', metadata),
                   'status': {'id': 'pause', 'metadata': metadata, 'runtimeHandler': ''}}
        resources = info['runtimeSpec']['linux']['resources']
        process = info['runtimeSpec']['process']
        containers = {row['status']['id']: {'Runtime': {'Name': 'io.containerd.runc.v2'},
                      'Snapshotter': 'overlayfs', 'SnapshotKey': row['status']['id'],
                      'Image': 'pinned' if row is record else 'pause-image',
                      'Spec': deepcopy(row['info']['runtimeSpec'])} for row in (record, sandbox)}
        check_binding(record, sandbox, containers, '60s', PIN['config_digest'])
        # Matching CRI and ctr claims must also agree with the selected handler.
        for key in ('app', 'pause'):
            selected = record if key == 'app' else sandbox
            with patch.dict(selected['info'], runtimeType='io.containerd.kata-qemu.v2'), \
                    patch.dict(containers[key]['Runtime'], Name='io.containerd.kata-qemu.v2'), \
                    self.assertRaises(ValueError):
                check_binding(record, sandbox, containers, '60s', PIN['config_digest'])
            with patch.dict(selected['info'], snapshotter='devmapper'), \
                    patch.dict(containers[key], Snapshotter='devmapper'), \
                    self.assertRaises(ValueError):
                check_binding(record, sandbox, containers, '60s', PIN['config_digest'])
        for view, change in (
                (info['config'], {'envs': [{'key': 'TIMEOUT', 'value': '10'}]}),
                (info['config'], {'args': ['sleep']}),
                (info['config'], {'metadata': {'name': 'foreign'}}),
                (sandbox['info'], {'image': 'foreign'}),
                (info['config'], {'image': {'image': 'foreign'}}),
                (record['status']['image'], {'image': 'foreign'}),
                (sandbox['info']['config']['linux']['resources'], {'cpu_quota': 1000}),
                (info['config']['linux']['resources'], {'cpu_quota': 1000}),
                (status, {'memoryLimitInBytes': '1024'}),
                (status, {'cpusetCpus': '0'}),
                (status, {'oomScoreAdj': '-998'}),
                (status, {'cpuShares': '1024'}),
                (info['config']['linux']['resources'], {'cpu_shares': 1024}),
                (sandbox['info'], {'runtimeHandler': 'kata-qemu'}),
                (containers['pause'], {'SnapshotKey': 'foreign'}),
                (containers['app'], {'Spec': {}})):
            with self.subTest(change=change), patch.dict(view, change), \
                    self.assertRaises(ValueError):
                check_binding(record, sandbox, containers, '60s', PIN['config_digest'])

        # Matching CRI and ctr readbacks can still describe a different effective payload.
        for view, change in (
                (info['runtimeSpec']['annotations'], {'io.kubernetes.cri.sandbox-id': 'other'}),
                (info['runtimeSpec']['annotations'], {'io.kubernetes.cri.sandbox-uid': 'other'}),
                (info['runtimeSpec']['linux'], {'cgroupsPath': 'foreign'}),
                (info['runtimeSpec']['annotations'], {'io.kubernetes.cri.image-name': 'other'}),
                (process, {'env': list(reversed(process['env']))}),
                (process, {'args': ['sleep', '60']}),
                (process, {'oomScoreAdj': -998}),
                (resources, {'unified': {'cpu.max': '1000 100000'}}),
                (resources['cpu'], {'quota': 1000}),
                (resources['cpu'], {'shares': 1024}),
                (resources['memory'], {'limit': 1024})):
            with self.subTest(change=change), patch.dict(view, change), \
                    patch.dict(containers['app'], Spec=info['runtimeSpec']), \
                    self.assertRaises(ValueError):
                check_binding(record, sandbox, containers, '60s', PIN['config_digest'])

        pause = sandbox['info']['runtimeSpec']
        limits = pause['linux']['resources']
        for view, change in (
                (limits['cpu'], {'quota': 1000}),
                (limits, {'memory': {'limit': 1024}}),
                (limits, {'unified': {'cpu.max': '1000 100000'}}),
                (pause['linux'], {'cgroupsPath': 'foreign'}),
                (pause['annotations'], {'io.kubernetes.cri.sandbox-cpu-quota': '1000'})):
            with self.subTest(change=change), patch.dict(view, change), \
                    patch.dict(containers['pause'], Spec=pause), self.assertRaises(ValueError):
                check_binding(record, sandbox, containers, '60s', PIN['config_digest'])

        for row, other in ((record, 'pause'), (sandbox, 'app')):
            with self.subTest(other=other), patch.dict(row['info'], snapshotKey=other), \
                    patch.dict(containers[row['status']['id']], SnapshotKey=other), \
                    self.assertRaises(ValueError):
                check_binding(record, sandbox, containers, '60s', PIN['config_digest'])
