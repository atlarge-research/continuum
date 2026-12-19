"""Exercise Firecracker and devmapper CPU bindings with inert worker replies."""

# pylint: disable=missing-function-docstring,protected-access

import base64
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks.empty_kata import devmapper, runtime as kata
from tests.unit.kata_fixtures import devmapper_observation
from tests.unit.test_empty_runtime import CTR_WARNINGS
from tests.unit.test_stress_kata import batch, collector, encoded, replies, setup_run, wire
from tests.unit.test_stress_runtime import UID, pod_reply


CONFIG = (f'[hypervisor.firecracker]\npath="{kata.FIRECRACKER}"\n'
          '[runtime]\nenable_tracing=true\n').encode()
TARGET = '/run/continuum-empty-kata-mount'
PREFIX = ['ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io', 'snapshots',
          '--snapshotter', 'devmapper']
INFO = ['dmsetup', 'info', '-c', '--noheadings', '--separator', '|', '-o']
ENGINE = 'io.containerd.kata-fc.v2'


def read(argv, raw):
    return {'argv': argv, 'returncode': 0, 'stdout': encoded(raw),
            'stderr': encoded(CTR_WARNINGS) if argv[0] == 'ctr' else ''}


def device_reads(pool, cid, number):
    """The snapshot suffix, thin ID and block minor are three distinct quantities."""
    device = pool+'-snap-'+str(number+5)
    path = '/dev/mapper/'+device
    return [
        read(PREFIX+['mounts', TARGET, cid], f'mount -t ext4 {path} {TARGET} -o \n'.encode()),
        read(['dmsetup', 'table', device], f'0 20971520 thin 253:0 {2*number+2}\n'.encode()),
        read(INFO+['name,major,minor', device], f'{device}|253|{number+1}\n'.encode()),
        read(['/usr/bin/stat', '-L', '--format=%F:%t:%T', path],
             f'block special file:fd:{number+1:x}\n'.encode())]


def group(run, indices, *, start=0, worker=None):
    """Model the pool once per worker read and two mounted snapshot sources per Pod."""
    worker = worker or run.workers[0]
    pods = [pod_reply(run, i) for i in indices]
    run.assigned.update({pod['metadata']['uid']: worker.name for pod in pods})
    data = [replies(run, pod, 500+2*i) for i, pod in zip(indices, pods, strict=True)]
    return (pods, *firecracker_batch(run, worker, data, start=start))


def firecracker_batch(run, worker, data, *, start=0):
    """Add the worker pool and device reads to one group of CRI replies."""
    observed = devmapper_observation(worker.uuid, run.kata.owner)
    pool = observed['pool_name']
    for item in data:
        for snapshot in item[-2:]:
            snapshot['Labels'] = {'containerd.io/snapshot/devmapper/fstype': 'ext4'}
    doc, tasks, native = batch(worker, data)
    doc['configuration'] = encoded(CONFIG)
    doc['pool'] = [
        read(['/usr/bin/python3', devmapper.POOL_HELPER, 'inspect', '--owner', run.kata.owner,
              '--guest-uuid', worker.uuid], observed),
        read(INFO+['name,major,minor,uuid', pool],
             (pool+'|253|0|'+observed['pool_uuid']+'\n').encode()),
        read(['dmsetup', 'table', pool], (observed['table']+'\n').encode())]
    for index, row in enumerate(doc['containers'], start):
        commands = row['commands']
        commands[4:4] = device_reads(pool, row['sid'], 2*index)
        commands.extend(device_reads(pool, row['cid'], 2*index+1))
    return doc, tasks, native


def route():
    return {'defaultRuntimeName': 'runc', 'snapshotter': 'overlayfs', 'runtimes': {
        'kata-fc': {'runtimeType': ENGINE, 'snapshotter': 'devmapper'},
        'kata-qemu': {'runtimeType': 'io.containerd.kata-qemu.v2'},
        'runc': {'runtimeType': 'io.containerd.runc.v2'}}}


def observe(run, worker, phase, config):
    reply = wire({'config': {'containerd': config}})
    with patch.object(run, 'command', side_effect=[
            reply, CONFIG, wire([collector(run, worker)])]) as command:
        run._runtime_identity(worker.name, phase)
    assert command.call_args_list[1].args[1][-1] == kata.FC_CONFIG


def bind(run, pods, doc, tasks, native):
    worker = run.hosts[pods[0]['spec']['nodeName']]
    with patch.object(run, 'command', side_effect=[wire(doc), tasks, wire(native)]) as command:
        run._bind_kata(worker, pods)
    return command.call_args_list


def parsed(record):
    return json.loads(base64.b64decode(record['stdout']))


class FirecrackerBindingTests(unittest.TestCase):
    """Keep live devmapper identity separate from the archived sleep workload."""

    def test_both_phases_keep_per_pod_devices_and_verify_the_loaded_handler(self):
        for sizes in ((8,), (1, 7)):
            with self.subTest(sizes=sizes), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp), arm='kata-fc')
                run.kata.class_uid = UID
                worker, = run.workers
                for warming in (True, False):
                    run.warming = warming
                    start = 0
                    for size in ((1,) if warming else sizes):
                        data = group(run, range(start, start+size), start=start)
                        pods, doc, _, _ = data
                        pool = parsed(doc['pool'][0])
                        pool['physical']['filesystem_available_bytes'] -= start+int(warming)
                        doc['pool'][0]['stdout'] = encoded(pool)
                        calls = bind(run, *data)
                        self.assertEqual(len(calls), 3)
                        self.assertEqual(calls[0].args[1][-3:],
                                         (devmapper.BINDINGS, run.kata.owner, worker.uuid))
                        self.assertEqual(json.loads(calls[0].kwargs['payload']),
                                         {'cids': [r['cid'] for r in doc['containers']]})
                        first = pods[0]['metadata']['uid']
                        path = ('warmup-' if warming else '')+'binding-'+first+'.json'
                        result = json.loads((run.directory/'benchmark'/path).read_bytes())
                        devices = result['snapshots']
                        self.assertEqual(devices.keys(), result['containerd'].keys())
                        sid = run.cri[first]['sandbox_id']
                        self.assertEqual(devices[sid]['snapshot']['Name'], sid)
                        self.assertEqual(devices[sid]['devmapper']['thin_id'], str(4*start+2))
                        self.assertEqual(devices[sid]['devmapper']['pool_device'], '253:0')
                        start += size
                    observe(run, worker, 'before', route())
                    self.assertEqual(run.routes[worker.name]['pool']['guest_uuid'], worker.uuid)
                    run.completed = run.count
                    for key in ('extra', 'kata-fc', 'kata-qemu', 'runc'):
                        bad = route()
                        bad['runtimes'].setdefault(key, {'runtimeType': 'io.containerd.extra.v2'})
                        bad['runtimes'][key]['snapshotter'] = (
                            'overlayfs' if key == 'kata-fc' else 'devmapper')
                        with self.assertRaisesRegex(ValueError, 'snapshotter|route differs'):
                            observe(run, worker, 'after', bad)
                    observe(run, worker, 'after', route())
                    run.cri.clear()
                    run.processes.clear()
                    run.routes.clear()
                    run.assigned.clear()
                    run.completed = 0

    def test_workers_may_use_the_same_minor_and_thin_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), workers=2, arm='kata-fc')
            for index, worker in enumerate(run.workers):
                bind(run, *group(run, [index], worker=worker))
            self.assertEqual(len(run.processes), 2)

    def test_split_group_rejects_reuse_and_replaced_backing(self):
        for fault in ('name', 'minor', 'thin', 'receipt'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp), arm='kata-fc')
                bind(run, *group(run, [0]))
                data = group(run, range(1, 8), start=1)
                doc = data[1]
                commands = doc['containers'][0]['commands']
                if fault == 'receipt':
                    pool = parsed(doc['pool'][0])
                    pool['receipt']['files']['meta']['inode'] = pool['loops']['meta'][
                        'backing_inode'] = 9999
                    doc['pool'][0]['stdout'] = encoded(pool)
                elif fault == 'name':
                    for row in commands[4:8]:
                        row['argv'] = [arg.replace('-snap-7', '-snap-5') for arg in row['argv']]
                        raw = base64.b64decode(row['stdout'])
                        row['stdout'] = encoded(raw.replace(b'-snap-7', b'-snap-5'))
                elif fault == 'minor':
                    info = base64.b64decode(commands[6]['stdout'])
                    commands[6]['stdout'] = encoded(info.replace(b'|253|3', b'|253|1'))
                    commands[7]['stdout'] = encoded(b'block special file:fd:1\n')
                else:
                    commands[5]['stdout'] = encoded(b'0 20971520 thin 253:0 2\n')
                with self.assertRaisesRegex(ValueError, 'pool changed|reused'):
                    bind(run, *data)

    def test_duplicated_process_never_certifies_an_incomplete_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), arm='kata-fc')
            run.attempted, run.uid = True, UID
            worker, = run.workers
            pods, doc, tasks, native = group(run, [0, 1])
            native[1] = deepcopy(native[0])
            with self.assertRaises(ValueError):
                bind(run, pods, doc, tasks, native)
            gone = wire({'boot_id': worker.uuid, 'absent': True, 'alive': []})
            with (patch.object(run, 'get_job', return_value=None),
                  patch.object(run, 'pods', return_value=[]),
                  patch.object(run, 'command', side_effect=[
                      wire({'items': []}), wire({'containers': []}), gone]) as probe,
                  self.assertRaisesRegex(ValueError, 'generation differs')):
                run.cleanup()
            observed = json.loads(probe.call_args.kwargs['payload'])['processes']
            self.assertEqual({row['pid'] for row in observed}, {499, 500})
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_incomplete_second_read_preserves_cids_and_all_known_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), arm='kata-fc')
            worker, = run.workers
            bind(run, *group(run, [0]))
            data = group(run, [1, 2], start=1)
            data[1]['containers'][-1]['commands'][-1]['returncode'] = 1
            with self.assertRaisesRegex(ValueError, 'batch command'):
                bind(run, *data)
            self.assertEqual(run.pending_cids[worker.vm_id],
                             {row['cid'] for row in data[1]['containers']})
            gone = wire({'boot_id': worker.uuid, 'absent': True, 'alive': []})
            with patch.object(run, 'command', return_value=gone) as probe, \
                    self.assertRaisesRegex(ValueError, 'generation differs'):
                run._processes_absent(worker.name)
            checked = json.loads(probe.call_args.kwargs['payload'])['processes']
            self.assertEqual({row['pid'] for row in checked}, {499, 500})
            self.assertNotIn('cleanup.json', run.artifacts)

    def test_pool_snapshot_and_process_mutations_fail_closed(self):
        for fault in ('owner', 'source', 'holder', 'pool-id', 'nested', 'extra', 'rc', 'stderr',
                      'boot', 'kind', 'ext4', 'key', 'pool-alias', 'thin', 'size', 'stat', 'sid',
                      'hash', 'kvm', 'config', 'overlay', 'mount', 'foreign', 'handler'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                run = setup_run(Path(tmp), arm='kata-fc')
                data = group(run, [0])
                _, doc, _, native = data
                commands = doc['containers'][0]['commands']
                helper = doc['pool'][0]
                pool = parsed(helper)
                if fault == 'owner':
                    helper['argv'][4] = 'software.module:other'
                elif fault == 'source':
                    helper['stdout'] = encoded(dict(pool, source_sha256='0'*64))
                elif fault == 'holder':
                    pool['holders']['data']['holders'][0]['device'] = '253:9\n'
                    helper['stdout'] = encoded(pool)
                elif fault == 'pool-id':
                    doc['pool'][1]['stdout'] = encoded(b'foreign|253|0|unknown\n')
                elif fault == 'nested':
                    helper['stdout'] = encoded(b'{"owner":"bad",'+wire(pool)[1:])
                elif fault == 'extra':
                    commands.append(commands[-1])
                elif fault == 'rc':
                    commands[6]['returncode'] = False
                elif fault == 'stderr':
                    commands[4]['stderr'] = encoded(CTR_WARNINGS+b'error\n')
                elif fault == 'boot':
                    doc['boot_id'] = UID
                elif fault == 'kind':
                    commands[3]['stdout'] = encoded(dict(parsed(commands[3]), Kind='Committed'))
                elif fault == 'ext4':
                    commands[9]['stdout'] = encoded(dict(parsed(commands[9]), Labels={}))
                elif fault == 'key':
                    commands[2]['stdout'] = encoded(dict(parsed(commands[2]), SnapshotKey='other'))
                elif fault == 'pool-alias':
                    info = base64.b64decode(commands[6]['stdout'])
                    commands[6]['stdout'] = encoded(info.replace(b'|253|1', b'|253|0'))
                    commands[7]['stdout'] = encoded(b'block special file:fd:0\n')
                elif fault == 'thin':
                    commands[11]['stdout'] = encoded(b'0 20971520 thin 253:0 2\n')
                elif fault == 'size':
                    commands[11]['stdout'] = encoded(b'0 20971521 thin 253:0 4\n')
                elif fault == 'stat':
                    commands[7]['stdout'] = encoded(b'block special file:fd:3\n')
                elif fault == 'sid':
                    native[0]['vmm']['argv'][-1] = 'f'*32
                elif fault == 'hash':
                    native[0]['vmm']['executable_sha256'] = '7'*64
                elif fault == 'kvm':
                    native[0]['kvm_fds'] = ['unrelated-kvm-vm', 'anon_inode:kvm-vcpu:0']
                elif fault == 'config':
                    doc['configuration'] = encoded(CONFIG.replace(b'true', b'false'))
                elif fault == 'overlay':
                    commands[8]['stdout'] = encoded(
                        dict(parsed(commands[8]), Snapshotter='overlayfs'))
                elif fault == 'mount':
                    commands[4]['argv'][-2] = '/foreign'
                elif fault == 'foreign':
                    commands[4]['stdout'] = encoded(b'mount -t ext4 /dev/other /bad -o \n')
                else:
                    sandbox = parsed(commands[1])
                    sandbox['status']['runtimeHandler'] = 'kata-qemu'
                    commands[1]['stdout'] = encoded(sandbox)
                with self.assertRaises(ValueError):
                    bind(run, *data)
                self.assertFalse(any('binding-' in k for k in run.artifacts))


def guest(doc, owner, guest_uuid, *, runtime='kata-fc'):
    """Run the actual worker program with inert children supplying both streams."""
    commands = doc['pool']+[item for row in doc['containers'] for item in row['commands']]
    expected = iter(commands)
    spawn = subprocess.Popen

    def inert_child(args, **options):
        record = next(expected)
        assert args == record['argv']
        out, err = (base64.b64decode(record[key]) for key in ('stdout', 'stderr'))
        program = f'import os;os.write(1,{out!r});os.write(2,{err!r})'
        if len(out) > 1024**2:
            program = 'import os;os.write(1,b"x"*1500000)'
        return spawn([sys.executable, '-I', '-B', '-c', program], **options)

    payload = {'cids': [row['cid'] for row in doc['containers']]}
    output = io.StringIO()
    program = devmapper.QEMU_BINDINGS if runtime == 'kata-qemu' else devmapper.BINDINGS
    config = base64.b64decode(doc['configuration'])
    with (patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))),
          patch.object(sys, 'argv', ['-c', owner, guest_uuid]),
          patch.object(sys, 'stdout', output),
          patch('subprocess.Popen', side_effect=inert_child) as child,
          patch.object(Path, 'read_text', return_value=doc['boot_id']),
          patch.object(Path, 'open', autospec=True, return_value=io.BytesIO(config)) as opened):
        exec(compile(program, '<worker>', 'exec'), {})  # pylint: disable=exec-used
    path = kata.CONFIG if runtime == 'kata-qemu' else kata.FC_CONFIG
    opened.assert_called_once_with(Path(path), 'rb')
    return json.loads(output.getvalue()), child.call_count


class FirecrackerWorkerTests(unittest.TestCase):
    """The guest only inspects the pool and prints mounts, including on malformed input."""

    def test_inert_eight_pod_batch_replays_exact_commands_and_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), arm='kata-fc')
            pods, doc, tasks, native = group(run, range(8))
            reply, count = guest(doc, run.kata.owner, run.workers[0].uuid)
            self.assertEqual(count, 3+14*8)
            self.assertEqual(reply, doc)
            self.assertLess(len(wire(reply)), 2*1024**2)
            bind(run, pods, reply, tasks, native)

    def test_qemu_devmapper_reads_the_selected_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), arm='kata-fc')
            owner, guest_uuid = run.kata.owner, run.workers[0].uuid
            _, doc, _, _ = group(run, [0])
            doc['configuration'] = encoded(b'[runtime]\nsandbox_cgroup_only=true\n')
            reply, count = guest(doc, owner, guest_uuid, runtime='kata-qemu')
            self.assertEqual((reply, count), (doc, 17))
            self.assertEqual(devmapper.batch_program(owner, guest_uuid, runtime='kata-qemu'),
                             (devmapper.QEMU_BINDINGS, owner, guest_uuid))
            self.assertNotEqual(devmapper.QEMU_BINDINGS, devmapper.BINDINGS)

    def test_rejects_bad_batch_and_untrusted_arguments_before_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = setup_run(Path(tmp), arm='kata-fc')
            owner, guest_uuid = run.kata.owner, run.workers[0].uuid
            _, original, _, _ = group(run, [0])
            for fault, calls in (('sid', 4), ('key', 6), ('device', 8), ('cap', 1)):
                doc = deepcopy(original)
                commands = doc['containers'][0]['commands']
                if fault == 'sid':
                    commands[0]['stdout'] = encoded({'info': {'sandboxID': '--flag'}})
                elif fault == 'key':
                    commands[2]['stdout'] = encoded({'SnapshotKey': '--flag'})
                elif fault == 'device':
                    commands[4]['stdout'] = encoded(b'mount -t ext4 /dev/mapper/bad /bad -o \n')
                else:
                    doc['pool'][0]['stdout'] = encoded(b'x'*1500000)
                with self.subTest(fault=fault):
                    reply, count = guest(doc, owner, guest_uuid)
                    self.assertIn('error_type', reply)
                    self.assertEqual(count, calls)
                    self.assertLess(len(wire(reply)), 2*1024**2)
            for args in ((original, '--foreign', guest_uuid), (original, owner, 'foreign'),
                         (group(run, range(9))[1], owner, guest_uuid)):
                with self.assertRaises((AssertionError, ValueError)):
                    guest(*args)
