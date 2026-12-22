"""Portable startup bindings and rejection of independently re-pinned evidence."""

# pylint: disable=missing-function-docstring,missing-class-docstring,protected-access
from base64 import b64encode
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis, result_bundle
from modules.benchmarks.empty import clock
from modules.benchmarks.wasm_memory import dense_memory_replay, metrics_producer, replay, runtime
from modules.software.kube_kata import metrics
from tests.unit.empty_clock_fixtures import observation
from tests.unit.wasm_memory_fixtures import UID, job_reply, pod_reply, prepared


def _replay_root(test):
    """Keep both the original and the relocated bundle until test cleanup."""
    return Path(test.enterContext(tempfile.TemporaryDirectory()))


def _profile(root, arm='runc-python', count=10, *, shared=False, memory=False, producer=False):
    """Build just the authenticated profile. Native records are a separate replay gate."""
    root.mkdir(mode=0o700)
    prepared(root, arm=arm)
    for name in ('software', 'environment', 'experiment'):
        path = root/(name+'.yaml')
        document = yaml.safe_load(path.read_bytes())
        if name == 'experiment':
            document['benchmark']['config']['pods'] = count
            if memory:
                document['benchmark']['config'].update({'pass': 'memory', 'sleep_time': 6000})
        elif name == 'software':
            config = document['software']['modules'][0]['config']
            if count > 10:
                config['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}
            if producer:
                key = {10: 'r12_selection_capture', 100: 'r12_dense_selection_capture',
                       400: metrics.R12_DENSE_400_OPTION}[count]
                config['resource_metrics'][key] = True
                leaf, digest = metrics.image_identity(config['resource_metrics'])
                config['image_pins']['metrics-server'] = {
                    'source_ref': 'oci-archive:/tmp/metrics.oci.tar@'+leaf, 'config_digest': digest}
        elif name == 'environment' and producer:
            document['provider']['config']['registry_port'] = 5000
        elif name == 'environment' and shared:
            document['provider']['config']['registry_namespace'] = 'continuum/test'
        path.write_text(yaml.safe_dump(document))
    lock = prepare_lock(resolve_experiment(root/'experiment.yaml'))
    phase, = (entry for entry in lock.plan.phases if entry.phase == 'benchmark')
    image, = phase.images
    repository = ('continuum/test/workloads/' if shared else '')+image.local_name
    success = {'status': 'succeeded', 'detail': None}
    result = {
        'run_id': UID, 'procedure_id': 'wasm_memory',
        'lock_sha256': 'sha256:'+analysis.sha(lock.serialized),
        'resolved_inputs': {k: lock.experiment.benchmark.config[k] for k in runtime.OPTIONS},
        'observed_images': [{'role': 'worker', 'vm_id': 2, 'source_ref': image.source_ref,
            'staged_ref': '127.0.0.1:5000/'+repository+'@'+image.source_manifest_digest,
            'manifest_digest': image.source_manifest_digest,
            'config_digest': image.expected_config_digest,
            'observed_image_id': image.expected_config_digest}],
        'placements': [{'role': 'worker', 'vm_id': 2, 'guest_name': 'cloud2_operator',
                        'runtime_node': 'cloud2operator'}],
        'outcome': success, 'workload_cleanup': success,
        'deployment_teardown': {**success, 'requested': True},
        'counts': {'applications.requested': count, 'applications.completed': count,
                   'runtime.bound_sandboxes': count},
        'metrics': {'runtime.bound_sandboxes': float(count)}}
    ips = ['192.168.100.2', '192.168.100.3']
    invocation = {'kind': 'ContinuumInvocation', 'schema_version': 1,
                  'workspace': str(root/'runtime'), 'registry_port': 5000,
                  'bridge': 'virbr0', 'gateway': '192.168.100.1',
                  'owners': [{'owner_id': 'local', 'real_root': str(root/'runtime')}],
                  'reserved_ips': sorted([*ips, '192.168.90.2'])}
    if shared:
        invocation['registry_namespace'] = 'continuum/test'
    keys = [b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 '+bytes([n])*32).decode()
            for n in (1, 2)]
    trust = ''.join(f'{ip} ssh-ed25519 {key}\n' for ip, key in zip(ips, keys, strict=True))
    (root/'guest_known_hosts').write_text(trust)
    (root/'experiment_lock.json').write_bytes(lock.serialized)
    (root/'invocation.json').write_bytes(canonical_json(invocation))
    files = {'experiment.lock': 'experiment_lock.json',
             'infrastructure.invocation': 'invocation.json',
             'infrastructure.guest_known_hosts': 'guest_known_hosts'}
    roles = {10: runtime.STARTUP_ROLES, 100: runtime.DENSE_ROLES,
             400: runtime.DENSE_400_STARTUP_ROLES}[count]
    if memory:
        roles = runtime.MEMORY_ROLES_BY_COUNT[count]
        if producer:
            roles += metrics_producer.ROLES if count == 10 else (metrics_producer.DENSE_ROLE,)
        result['counts'].update({'applications.started': count, 'applications.completed': 0})
    (root/'benchmark').mkdir()
    for role in roles:
        files[role] = 'benchmark/'+role
        (root/files[role]).write_bytes(b'{}')
    expected = (*roles, 'experiment.lock', 'infrastructure.invocation',
                'infrastructure.guest_known_hosts')
    result_bundle.write_result_bundle(root, result=result, artifact_paths=files,
                                      expected_artifact_roles=expected)
    return dense_memory_replay.Inputs(root, allow_private_400=producer and count == 400)


def _log(pod, *, done=False, memory=False):
    meta = pod['metadata']
    raw = (b'1970-01-01T00:00:03.000000000Z stdout F Hello, World!\n'
           b'1970-01-01T00:00:03.000000001Z stdout F Sleeping for 60 seconds\n')
    if memory:
        raw = raw.replace(b'for 60 seconds', b'for 6000 seconds')
    if done:
        raw += b'1970-01-01T00:01:03.000000001Z stdout F Goodbye, World!\n'
    path = f"/var/log/pods/default_{meta['name']}_{meta['uid']}/empty/0.log"
    return {'boot_id': UID, 'device': 10, 'inode': int(meta['uid'][-2:]),
            'path': path, 'bytes': len(raw), 'sha256': analysis.sha(raw),
            'data': b64encode(raw).decode()}


def _bindings(run, pods):
    runc = 'io.containerd.runc.v2'
    yield {'config': {'sandboxImage': 'pause',
                      'containerd': {'defaultRuntimeName': 'runc', 'snapshotter': 'overlayfs',
                                      'runtimes': {'runc': {
                                          'runtimeType': runc, 'runtimeEngine': '',
                                          'runtimePath': '', 'runtimeRoot': '',
                                          'baseRuntimeSpec': '', 'options': {
                                              'SystemdCgroup': True, 'BinaryName': ''}}}}}}
    tasks, shims = ['TASK PID STATUS'], {}
    for index, pod in enumerate(pods):
        meta = pod['metadata']
        cid, sid, pid = f'{10+index:064x}', f'{100+index:064x}', 1000+index
        yield {'status': {'id': cid, 'metadata': {'name': 'empty', 'attempt': 0},
                          'state': 'CONTAINER_RUNNING', 'imageRef': run.config_digest,
                          'createdAt': '1970-01-01T00:00:02Z', 'exitCode': 0,
                          'startedAt': '1970-01-01T00:00:02.1Z',
                          'finishedAt': '0001-01-01T00:00:00Z',
                          'labels': {'io.kubernetes.pod.uid': meta['uid'],
                                     'io.kubernetes.pod.name': meta['name'],
                                     'io.kubernetes.pod.namespace': 'default',
                                     'io.kubernetes.container.name': 'empty'},
                          'logPath': _log(pod)['path']},
               'info': {'sandboxID': sid, 'pid': pid}}
        yield {'info': {'pid': pid+200, 'runtimeHandler': ''},
               'status': {'id': sid, 'runtimeHandler': '', 'createdAt': '1970-01-01T00:00:01Z',
                          'state': 'SANDBOX_READY', 'metadata': {
            'uid': meta['uid'], 'name': meta['name'], 'namespace': 'default', 'attempt': 0}}}
        for identifier in (sid, cid):
            pause = identifier == sid
            ctype = 'sandbox' if pause else 'container'
            yield {'ID': identifier, 'Runtime': {'Name': runc, 'Options': {
                       'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='}},
                   'Image': 'pause' if pause else run.reference,
                   'Snapshotter': 'overlayfs', 'SnapshotKey': identifier,
                   'Spec': {'annotations': {'io.kubernetes.cri.container-type': ctype},
                            'process': {'args': ['/pause'] if pause else ['python3', 'app.py'],
                                        'cwd': '/' if pause else '/app',
                                        'env': ['SLEEP_TIME='+('6000' if run.memory else '60')]}}}
        yield {'boot_id': UID, 'host_pid': pid, 'namespace_pid': 1, 'start_ticks': pid,
               'executable': '/usr/local/bin/python3.9', 'executable_sha256': 'a'*64,
               'cmdline_sha256': 'b'*64, 'cgroup': '0::/kubepods/'+cid}
        yield {'boot_id': UID, 'host_pid': pid+200, 'namespace_pid': 1, 'start_ticks': pid,
               'executable': '/pause', 'executable_sha256': 'c'*64,
               'cmdline_sha256': 'd'*64, 'cgroup': '0::/kubepods/'+sid}
        tasks.append(f'{sid} {pid+200} RUNNING')
        yield _log(pod, memory=run.memory)
        tasks.append(f'{cid} {pid} RUNNING')
        shims[sid] = {'pid': pid+100, 'start_ticks': pid+1, 'sha256': 'c'*64,
                      'executable': '/usr/bin/containerd-shim-runc-v2', 'host_pid_namespace': True,
                      'argv': ['containerd-shim-runc-v2', '-id', sid, '-namespace', 'k8s.io']}
    yield '\n'.join(tasks).encode()
    yield {'boot_id': UID, 'shims': shims,
           'containerd': {'pid': 100, 'start_ticks': 10, 'executable': '/usr/bin/containerd',
                          'sha256': 'b'*64},
           'runc': {'path': '/usr/bin/runc', 'sha256': 'a'*64, 'configured_binary': '',
                    'version': 'runc version 1.1.12'}}


def _nodes(run):
    return {'items': [{'metadata': {'name': runtime.shared._hostname(guest),
                                     'uid': UID[:-1]+str(guest.vm_id)},
                        'status': {'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
                                   'daemonEndpoints': {'kubeletEndpoint': {'Port': 10250}},
                                   'conditions': [{'type': 'Ready', 'status': 'True'}],
                                   'nodeInfo': {'bootID': UID}, 'allocatable': {'pods': '110'}}}
                       for guest in (run.controller, run.worker)]}


def _responses(run):
    worker = runtime.shared._hostname(run.worker)
    nodes = _nodes(run)
    empty = {'items': []}
    active = [pod_reply(run, i) for i in range(10)]
    done = [pod_reply(run, i, phase='Succeeded') for i in range(10)]
    for row in active+done:
        row['spec']['nodeName'] = worker
    job = job_reply(run)
    completed = {**job, 'status': {'succeeded': 10}}
    metric = {'timestamp': '1970-01-01T00:00:10Z', 'window': '15s'}
    usage = {'memory': '200Ki', 'cpu': '1m'}

    def snapshot(rows):
        yield nodes
        yield {'items': [{**metric, 'metadata': {'name': worker}, 'usage': usage}]}
        yield {'items': [{**metric, 'metadata': {'name': row['metadata']['name'],
                                                 'namespace': 'default'},
                          'containers': [{'name': 'empty', 'usage': usage}]} for row in rows]}
        yield b'Mem: 1000 200 500 0 300 700\n'
        yield b''
        yield nodes

    yield nodes
    yield b'Pulled'
    yield {'status': {'id': run.config_digest, 'repoDigests': [run.reference]}}
    yield from snapshot([])
    yield from (b'', empty, job, job, {'items': active})
    yield from _bindings(run, active)
    yield {'items': active}
    yield from snapshot(active)
    yield from ({'items': active}, completed, {'items': done})
    for pod in done:
        yield _log(pod, done=True)
    yield from ({'items': done}, nodes, completed, job, b'', empty, empty, {'containers': []},
                {'boot_id': UID, 'absent': True, 'alive': []})


def _native_bundle(root):
    """Emit real owner command receipts against a finite ten-Pod response sequence."""
    source = _profile(root/'profile')
    run = runtime._Run(**replay._workload(source))
    run.directory = root/run.directory
    run.directory.mkdir(mode=0o700)
    (run.directory/'benchmark').mkdir(mode=0o700)
    replies = ((0, row if isinstance(row, bytes) else canonical_json(row), b'')
               for row in _responses(run))
    with (patch.object(run, '_capture', side_effect=replies),
          patch.object(run, '_pause', side_effect=AssertionError),
          patch.object(run, '_submission_clock',
                       side_effect=(('owner-boot', 500000000), ('owner-boot', 600000000)))):
        run.record_protocol(source.result['resolved_inputs'])
        nodes = run.node_identities()
        run.pre_pull()
        run.snapshot('baseline')
        run.execute()
        run.node_identities()
        run.cleanup(require_delete=True)
    worker, = (node for node in nodes if node['metadata']['name'] == 'cloud2operator')
    with patch.object(clock, '_Observer') as make:
        clock.Window(run.deployment, [(run.worker, worker)], run.directory.name,
                     Mock(), resource=True)
    data = observation('node-2', worker['metadata']['uid'], UID)
    data.update(run_id=run.directory.name, argv=make.call_args.args[0],
                observer_source_sha256=analysis.R04_RESOURCE_OBSERVER_SHA256,
                protocol=clock.R04_RESOURCE_PROTOCOL, stderr_encoding='base64')
    for row in data['samples'][-2:]:
        row['before_ns'] += 60*10**9
        row['after_ns'] += 60*10**9
        reply = json.loads(row['response'])
        reply['wall_ns'] += 60*10**9
        row['response'] = json.dumps(reply)+'\n'
    data['final']['wall_ns'] += 60*10**9
    data['final_raw'] = json.dumps(data['final'])+'\n'
    run.save('startup-clock.json', canonical_json({'errors': [], 'observer': data,
                                                  'observation_end_ns': 68000000000}))
    return _seal(run, source)


def _seal(run, source):
    fields = {'kind', 'schema_version', 'artifacts', 'acceptance', 'expected_artifact_roles'}
    result = {k: v for k, v in source.result.items() if k not in fields}
    for role in ('experiment.lock', 'infrastructure.invocation',
                 'infrastructure.guest_known_hosts'):
        path = source.result['artifacts'][role]['path']
        (run.directory/path).write_bytes(source.read(role))
        run.artifacts[role] = path
    result_bundle.write_result_bundle(run.directory, result=result,
        artifact_paths=run.artifacts,
        expected_artifact_roles=source.result['expected_artifact_roles'])
    return run.directory


@contextmanager
def _repin(path, changes, *, private_400=False):
    """Rehash each substituted operand, then restore the original complete fixture."""
    receipt = path/'result.json'
    original = receipt.read_bytes()
    record = analysis.decode(original)
    undo = {}
    try:
        for role, changed in changes.items():
            pin = record['artifacts'][role]
            file = path/pin['path']
            undo[file] = file.read_bytes()
            if undo[file] == changed:
                raise AssertionError('No mutation for '+role)
            file.write_bytes(changed)
            pin.update(size=len(changed), sha256='sha256:'+analysis.sha(changed))
        receipt.write_bytes(canonical_json(record)+b'\n')
        yield dense_memory_replay.Inputs(path, allow_private_400=private_400).result
    finally:
        for file, raw in undo.items():
            file.write_bytes(raw)
        receipt.write_bytes(original)


class StartupProfileTests(unittest.TestCase):
    def setUp(self):
        self.root = _replay_root(self)

    def test_exact_moved_worker_identity_and_both_registry_modes(self):
        for arm, count, shared in (('crun-wamr', 10, True), ('runc-python', 100, False),
                                   ('shim-wasmedge', 400, True), ('crun-python', 400, False)):
            with self.subTest(arm=arm):
                source = _profile(self.root/arm, arm, count, shared=shared)
                moved = source.directory.rename(self.root/(arm+'-moved'))
                profile = replay._workload(dense_memory_replay.Inputs(moved))
                self.assertEqual(profile['directory'].name, UUID(UID).hex)
                self.assertEqual((profile['arm'], profile['count']), (arm, count))
                self.assertEqual(profile['controller'].name, 'cloud_controller_operator')
                self.assertEqual(profile['worker'].ip, '192.168.100.3')
                self.assertEqual(profile['reference'],
                                 source.result['observed_images'][0]['staged_ref'])

    def test_bound_recomposition_before_untrusted_expansion_or_path_resolution(self):
        source = _profile(self.root/'case')
        original = source.document('experiment.lock')
        for change in ('tilde', 'trace', 'benchmark', 'foreign', 'huge', 'cancel', 'bool'):
            with self.subTest(change=change):
                document = deepcopy(original)
                settings = document['payload']['settings']
                infra = settings['infrastructure']
                if change == 'tilde':
                    settings['provider']['config']['base_path'] = '~someone/runtime'
                elif change == 'trace':
                    infra['network']['trace_pair'] = '~someone/trace'
                elif change == 'benchmark':
                    settings['benchmark']['type'] = 'empty'
                elif change == 'foreign':
                    settings['software']['modules'][0]['type'] = 'kubernetes'
                else:
                    clusters = infra['clusters']
                    vms = clusters[0]['resources']['vms']
                    vms['count'] = True if change == 'bool' else 10**12
                    if change == 'cancel':
                        clusters.append(deepcopy(clusters[0]))
                        clusters[1]['resources']['vms']['count'] = 2-10**12
                document['payload_sha256'] = analysis.sha(canonical_json(document['payload']))
                raw = canonical_json(document)+b'\n'
                source.result['lock_sha256'] = 'sha256:'+analysis.sha(raw)
                with patch.object(source, 'read', return_value=raw), \
                        patch.object(replay, 'replay_lock',
                                     side_effect=AssertionError('unsafe expansion')), \
                        self.assertRaises(ValueError):
                    replay._resolve(source)

    def test_generic_success_is_insufficient_for_an_exact_startup(self):
        source = _profile(self.root/'case')
        result = source.result
        for change in ('lock', 'arm', 'float', 'counts', 'roles', 'cleanup', 'unknown',
                       'staged', 'observed', 'run', 'placement', 'image id', 'worker id'):
            with self.subTest(change=change):
                source.result = changed = deepcopy(result)
                image = changed['observed_images'][0]
                if change == 'lock':
                    changed['lock_sha256'] = 'sha256:'+'1'*64
                elif change == 'arm':
                    changed['resolved_inputs']['arm'] = 'crun-python'
                elif change == 'float':
                    changed['resolved_inputs']['sleep_time'] = 60.0
                elif change == 'counts':
                    changed['counts']['applications.completed'] -= 1
                elif change == 'roles':
                    changed['expected_artifact_roles'].remove('startup-clock.json')
                elif change == 'cleanup':
                    changed['deployment_teardown'].update(requested=False, status='not_requested')
                elif change == 'unknown':
                    changed['workload_cleanup']['detail'] = 'unverified'
                elif change == 'staged':
                    image['staged_ref'] = image['staged_ref'].replace(':5000/', ':5001/')
                elif change == 'observed':
                    image['observed_image_id'] = image['manifest_digest']
                elif change == 'run':
                    changed['run_id'] = UUID(UID).hex
                elif change == 'image id':
                    image['vm_id'] = 2.0
                elif change == 'worker id':
                    changed['placements'][0]['vm_id'] = 2.0
                else:
                    changed['placements'][0]['guest_name'] = 'cloud2_other'
                with self.assertRaises(ValueError):
                    replay._workload(source)

    def test_replay_moves_the_full_ten_pod_bundle_without_live_access(self):
        path = _native_bundle(self.root).rename(self.root/'relocated')
        with (patch.object(runtime.execution, 'capture', side_effect=AssertionError),
              patch.object(runtime.time, 'sleep', side_effect=AssertionError),
              patch.object(runtime, 'owner_boot', side_effect=AssertionError),
              patch.object(runtime._Run, '_write', side_effect=AssertionError),
              patch.object(runtime._Run, '_read', side_effect=AssertionError)):
            result = replay.startup(path)
        self.assertEqual(result['holds'], [])
        self.assertEqual(result['status'], 'startup_verified')
        self.assertEqual(result['completed'], 10)
        self.assertEqual(result['peak_pod_phase_running'], 10)
        self.assertEqual(result['peak_running_containers'], 10)
        self.assertEqual(result['startup_interval_ns'], {'lower_ns': 2400000100,
                                                         'upper_ns': 2700000100})
        self.assertFalse(result['scientific_qualified'])
        self.assertFalse(result['continuous_coverage'])

    def test_returned_inputs_and_final_nodes_belong_to_the_same_replay(self):
        path = _native_bundle(self.root)
        records = (path/'benchmark'/'commands.jsonl').read_bytes().splitlines()
        last = next(r for r in map(analysis.decode, reversed(records))
                    if r['argv'][-4:] == ['get', 'nodes', '-o', 'json'])
        key = last['receipt']+'.stdout'
        final = analysis.decode((path/'benchmark'/key).read_bytes())
        final['items'][0]['status']['nodeInfo']['containerRuntimeVersion'] = 'containerd://1.7.27'
        with _repin(path, {key: canonical_json(final)}):
            inputs, nodes, report = replay.startup_inputs(path)
            self.assertEqual(inputs.result['run_id'], report['run_id'])
            self.assertEqual(report, replay.startup(path))
            self.assertEqual(nodes, final['items'])

    def test_repinned_invocation_must_match_local_owner_and_network(self):
        path = _native_bundle(self.root)
        original = analysis.decode((path/'invocation.json').read_bytes())
        local, = original['owners']
        for field, value in (
                ('bridge', 'br0'), ('gateway', '192.168.100.9'),
                ('owners', []), ('owners', [local, local]),
                ('owners', [{**local, 'owner_id': 'other'}]),
                ('owners', [{**local, 'real_root': local['real_root']+'/other'}])):
            with self.subTest(field=field, value=value):
                changed = canonical_json({**original, field: value})
                with _repin(path, {'infrastructure.invocation': changed}) as accepted:
                    self.assertTrue(accepted['acceptance']['passed'])
                    result = replay.startup(path)
                    self.assertEqual(result['status'], 'held')
                    self.assertIsNone(result['startup_interval_ns'])

    def test_repinned_runtime_must_echo_the_configured_runc_binary(self):
        path = _native_bundle(self.root)
        root = path/'benchmark'
        rows = (analysis.decode(line) for line in (root/'commands.jsonl').read_bytes().splitlines())
        native = (row['receipt'] for row in rows if row['argv'][-1] == runtime.NATIVE)
        reply, = (key+'.stdout' for key in native
                  if analysis.decode((root/(key+'.stdin')).read_bytes())['action'] == 'runtime')
        proof = analysis.decode((root/'runtime-proof.json').read_bytes())
        observed = proof['runtime']
        self.assertEqual(observed, analysis.decode((root/reply).read_bytes()))
        for value in (None, 'runc'):
            with self.subTest(value=value):
                if value is None:
                    del observed['runc']['configured_binary']
                else:
                    observed['runc']['configured_binary'] = value
                with _repin(path, {reply: canonical_json(observed),
                                   'runtime-proof.json': canonical_json(proof)}):
                    result = replay.startup(path)
                    self.assertEqual(result['status'], 'held')
                    self.assertIn('configured runc binary', result['holds'][0])

    def test_repinned_commands_receipts_and_cleanup_cannot_substitute_for_owner_replay(self):
        path = _native_bundle(self.root)
        ledger = (path/'benchmark'/'commands.jsonl').read_bytes()
        commands = [analysis.decode(line) for line in ledger.splitlines()]
        create, = (c['receipt'] for c in commands if 'create' in c['argv'])
        delete, = (c['receipt'] for c in commands if 'delete' in c['argv'])
        first = commands[0]['receipt']
        nodes = (path/'benchmark'/(first+'.stdout')).read_bytes()
        last = commands[-1]['receipt']+'.stdin'
        gone = analysis.decode((path/'benchmark'/last).read_bytes())
        self.assertEqual(len(gone['processes']), 30)
        gone['processes'].pop()
        self.assertEqual(commands[-2]['argv'][2:4], ['crictl', 'ps'])
        late = {'id': 'e'*64, 'labels': {'io.kubernetes.pod.namespace': 'default',
                'io.kubernetes.pod.name': 'r12-'+path.name+'-other'}}
        capture = analysis.decode((path/'benchmark'/'startup-clock.json').read_bytes())
        samples = capture['observer']['samples']
        samples[2]['response'] = samples[1]['response']
        for role, changed in (
                ('commands.jsonl', ledger.replace(b'"returncode":0', b'"returncode":false', 1)),
                ('commands.jsonl', ledger.replace(b'kubectl', b'other', 1)),
                ('commands.jsonl', ledger+ledger.splitlines(keepends=True)[-1]),
                ('commands.jsonl', ledger[:-1]),
                (first+'.stdout', b'{"items":[]}'),
                (first+'.stdout', b'{"items":[],'+nodes[1:]),
                (first+'.stderr', b'occurrence of unrecognized warning'),
                (create+'.stdin', b'{}'), (delete+'.stdin', b'{}'),
                (delete+'.stdout', b'{"kind":"Status","status":"Failure"}'),
                ('runtime-proof.json', b'{}'), ('completed.json', b'{}'),
                (last, canonical_json(gone)),
                (commands[-2]['receipt']+'.stdout', canonical_json({'containers': [late]})),
                ('submission.json', b'{}'), ('cleanup.json', b'{"absent":true}'),
                ('startup-clock.json', canonical_json(capture))):
            with self.subTest(role=role, change=analysis.sha(changed)):
                with _repin(path, {role: changed}) as accepted:
                    self.assertTrue(accepted['acceptance']['passed'])
                    inputs, nodes, result = replay.startup_inputs(path)
                    self.assertIsNone(inputs)
                    self.assertIsNone(nodes)
                    self.assertTrue(result['holds'])
                    self.assertIsNone(result['startup_interval_ns'])
                    self.assertEqual(result['status'], 'startup_verified'
                                     if role == 'startup-clock.json' else 'held')

    def test_owner_clock_at_100_requires_boot_and_positive_ordered_ticks(self):
        source = _profile(self.root/'sample', 'runc-python', 100)
        with patch.object(replay, '_owner_stamps', return_value=[]):
            run = replay._StoredRun(source)
        before = {'owner_before_ns': 1, 'owner_after_ns': 2, 'owner_boot_id': UID}
        run.submission = before
        self.assertEqual(run._submission_clock(closing=True), (UID, 2))
        for wrong in ({'owner_before_ns': 0}, {'owner_before_ns': 2}, {'owner_after_ns': 0},
                      {'owner_boot_id': ''}, {'owner_boot_id': None}, {'owner_before_ns': True}):
            run.submission = {**before, **wrong}
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                run._submission_clock(closing=True)

    def test_passive_verification_cannot_start_clocks_or_processes(self):
        source = _profile(self.root/'guard', 'shim-wasmer', 400)
        with patch.object(replay, '_owner_stamps', return_value=[]):
            run = replay._StoredRun(source)
        with (patch.object(runtime.execution.subprocess, 'Popen', side_effect=AssertionError),
              patch.object(clock, 'Window', side_effect=AssertionError),
              patch.object(run, 'record_protocol'), patch.object(run, 'node_identities'),
              patch.object(run, 'pre_pull'), patch.object(run, 'snapshot'),
              patch.object(run, 'execute', side_effect=ValueError('passive')) as passive,
              self.assertRaisesRegex(ValueError, 'passive')):
            run.verify()
        passive.assert_called_once()

    def test_owner_and_worker_diagnostic_timestamps_must_cover_the_exact_waves(self):
        inputs = Mock(count=400, dense_400=True)
        snapshots = {'snapshots': [{'owner_monotonic_ns': 1}, {'owner_monotonic_ns': 7}]}
        attempts = [{'receipt': 'command-0004', 'pods': 5, 'bind_begin_ns': 2,
                     'capture_begin_ns': 3, 'capture_end_ns': 4,
                     'post_capture_receipts_end_ns': 5, 'bind_end_ns': 6}]
        inputs.document.side_effect = [snapshots, {'attempts': attempts}]
        self.assertEqual(replay._owner_stamps(inputs, 'runc-python'),
                         list(range(7, 0, -1)))
        attempts[0]['capture_end_ns'] = 3
        inputs.document.side_effect = [snapshots, {'attempts': attempts}]
        with self.assertRaises(ValueError):
            replay._owner_stamps(inputs, 'runc-python')
        keys = ['entry', 'cri-info', 'native-0', 'inline-0', 'native-1', 'inline-1',
                'tasks', 'runtime', 'pre-serialize']
        stamps = [[key, index] for index, key in enumerate(keys, 1)]
        inputs.document.side_effect = None
        inputs.document.return_value = {'worker_monotonic_ns': stamps}
        replay._worker_stamps(inputs, attempts)
        for invalid in (['entry', 3], ['native-0', True], ['native-0', 2]):
            stamps[2] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replay._worker_stamps(inputs, attempts)

    def test_running_container_peak_uses_each_snapshot_even_if_phase_peaks_later(self):
        run = replay._StoredRun(_profile(self.root/'case'))
        run.uid = UID
        pods = [pod_reply(run, i) for i in range(3)]
        late = [pod_reply(run, i, phase='Succeeded') for i in range(2)]
        for row in pods+late:
            row['spec']['nodeName'] = 'cloud2operator'
            row['status']['phase'] = 'Running'
        lists = [pods[:2], late+pods[2:]]
        with patch.object(run, 'kube', side_effect=[
                canonical_json({'items': rows}) for rows in lists]):
            self.assertEqual(len(run.pods()), 2)
            run.cri = {pod['metadata']['uid']: {'container_id': f'{i+10:064x}'}
                       for i, pod in enumerate(pods[:2])}
            self.assertEqual(len(run.pods()), 3)
        self.assertEqual(run.running_peak, 2)
