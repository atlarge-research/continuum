"""Moved stress input summaries without any claim about native workload success."""

# pylint: disable=missing-function-docstring
from base64 import b64encode
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis, kube_kata_inputs, result_bundle
from modules.benchmarks.stress import inputs, runtime
from modules.benchmarks.stress.cpu import completion_timing
from tests.unit.test_stress_runtime import prepared


RUN_ID = '12345678-1234-4abc-8123-123456789abc'


def _summary(nodes):
    """Provide one controller poll and disjoint owner intervals per worker."""
    rows = []
    for phase, api, start in (('baseline', 0, 1), ('running', 20, 21), ('terminal', 60, 50)):
        readings = {node: {'owner_before_ns': start+i, 'owner_after_ns': start+i+1}
                    for i, node in enumerate(nodes)}
        rows.append({'phase': phase, 'owner_before_ns': api, 'owner_after_ns': api+1,
                     'worker_cpu': readings})
    timing = completion_timing(rows, nodes, submission_before_ns=10, last_incomplete_before_ns=15,
                               terminal_before_ns=40, terminal_after_ns=50)
    return {'cpu-samples.json': runtime.cpu_series(rows), 'completed.json': {'timing': timing},
            **{f'cpu-{i}.json': row for i, row in enumerate(rows, 1)}}


def write_guest_inputs(directory, locked, workers, *, shared=False):
    """Provide one local QEMU owner, the reserved VM and base addresses and guest keys."""
    ips = [f'192.168.100.{i}' for i in range(2, 3+workers)]
    base = locked.experiment.provider.config['base_path']
    invocation = {'kind': 'ContinuumInvocation', 'schema_version': 1, 'workspace': base,
                  'owners': [{'owner_id': 'local', 'real_root': base}],
                  'reserved_ips': sorted([*ips, '192.168.90.2']), 'registry_port': 5000,
                  'bridge': 'virbr0', 'gateway': '192.168.100.1'}
    if shared:
        invocation['registry_namespace'] = 'continuum/test'
    keys = [b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 '+bytes([i])*32).decode()
            for i in range(1, len(ips)+1)]
    trust = ''.join(f'{ip} ssh-ed25519 {key}\n' for ip, key in zip(ips, keys, strict=True))
    (directory/'guest_known_hosts').write_text(trust)
    (directory/'experiment_lock.json').write_bytes(locked.serialized)
    (directory/'invocation.json').write_bytes(canonical_json(invocation)+b'\n')
    return {'experiment.lock': 'experiment_lock.json',
             'infrastructure.invocation': 'invocation.json',
             'infrastructure.guest_known_hosts': 'guest_known_hosts'}


def moved_inputs(root, workers=2, *, arm='runc', shared=False):
    """Publish a minimal input fixture with a real lock, then retire its source tree."""
    with TemporaryDirectory() as source:
        profile = Path(source)
        locked = prepared(profile, workers, 8, runtime=arm)
        if shared:
            path = profile/'environment.yaml'
            env = yaml.safe_load(path.read_bytes())
            env['provider']['config']['registry_namespace'] = 'continuum/test'
            path.write_text(yaml.safe_dump(env))
            locked = prepare_lock(resolve_experiment(profile/'experiment.yaml'))
    directory = root/'result'
    directory.mkdir(mode=0o700)
    (directory/'benchmark').mkdir()
    image, = locked.plan.phases[-1].images
    repository = ('continuum/test/workloads/' if shared else '')+image.local_name
    reference = '127.0.0.1:5000/'+repository+'@'+image.source_manifest_digest
    ids = range(2, 2+workers)
    nodes = tuple(f'cloud{i}operator' for i in ids)
    options = {'runtime': arm, 'pods': 8, 'stress_app_timeout': 60}
    success = {'status': 'succeeded', 'detail': None}
    result = {
        'run_id': RUN_ID, 'procedure_id': 'stress', 'resolved_inputs': options,
        'lock_sha256': 'sha256:'+analysis.sha(locked.serialized),
        'placements': [{'role': 'worker', 'vm_id': i, 'guest_name': f'cloud{i}_operator',
                        'runtime_node': node} for i, node in zip(ids, nodes, strict=True)],
        'observed_images': [{'role': 'worker', 'vm_id': i, 'source_ref': image.source_ref,
            'staged_ref': reference, 'manifest_digest': image.source_manifest_digest,
            'config_digest': image.expected_config_digest,
            'observed_image_id': image.expected_config_digest} for i in ids],
        'outcome': success, 'workload_cleanup': success,
        'deployment_teardown': {**success, 'requested': True},
        'counts': {'applications.requested': 8, 'applications.completed': 8},
        'metrics': {'stress.submission_to_observed_completion_seconds': 40/1e9}}
    files = write_guest_inputs(directory, locked, workers, shared=shared)
    expected = (*runtime.ROLES, *files)
    documents = {'protocol.json': runtime.protocol(options, workers), **_summary(nodes)}
    for role in sorted(set(runtime.ROLES) | documents.keys()):
        files[role] = 'benchmark/'+role
        (directory/files[role]).write_bytes(canonical_json(documents.get(role, {})))
    result_bundle.write_result_bundle(directory, result=result, artifact_paths=files,
                                      expected_artifact_roles=expected)
    return directory.rename(root/'moved')


def replace_artifact(root, result, role, raw):
    """Rehash an explicit substitution to exercise checks beyond the generic reader."""
    path = result['artifacts'].get(role, {}).get('path', 'benchmark/'+role)
    (root/path).write_bytes(raw)
    pin = {'path': path, 'size': len(raw), 'sha256': 'sha256:'+analysis.sha(raw)}
    result['artifacts'][role] = pin


class StressInputTests(unittest.TestCase):
    """Check declared timing, placement and settings after the source has disappeared."""

    def setUp(self):
        # TestCase closes the directory even if fixture setup fails.
        tmp = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.root = moved_inputs(Path(tmp))
        self.result = result_bundle.load_result_bundle(self.root)

    def test_moved_profiles_bind_both_registries_and_all_workers_without_native_access(self):
        for arm, workers in (('runc', 2), ('kata-qemu', 1), ('kata-fc', 4)):
            with self.subTest(arm=arm), TemporaryDirectory() as tmp:
                root = (self.root if arm == 'runc' else
                        moved_inputs(Path(tmp), workers, arm=arm, shared=True))
                with patch.object(runtime.execution, 'capture', side_effect=AssertionError):
                    profile = inputs.Inputs(root)
                self.assertEqual(profile.token, RUN_ID.replace('-', ''))
                self.assertEqual(profile.controller.ip, '192.168.100.2')
                self.assertEqual(profile.workers[-1].ip, f'192.168.100.{workers+2}')
                self.assertEqual(profile.workers[-1].name, f'cloud{workers+1}_operator')
                self.assertEqual(profile.timing['observed_elapsed_ns'], 40)
                self.assertEqual('continuum/test/workloads/' in profile.reference, arm != 'runc')

    def _reject(self, record):
        (self.root/'result.json').write_bytes(canonical_json(record)+b'\n')
        self.assertTrue(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        with self.assertRaises(ValueError):
            inputs.Inputs(self.root)

    def test_complete_but_held_result_cannot_supply_stress_inputs(self):
        self.result['outcome'] = {'status': 'missing_required_data', 'detail': 'held'}
        self.result['acceptance']['passed'] = False
        (self.root/'result.json').write_bytes(canonical_json(self.result)+b'\n')
        self.assertFalse(result_bundle.load_result_bundle(self.root)['acceptance']['passed'])
        with self.assertRaises(ValueError):
            inputs.Inputs(self.root)

    def test_generic_success_cannot_replace_the_protocol_or_observed_worker(self):
        for i, change in enumerate((
            lambda r: r.update(run_id=RUN_ID.replace('4abc', '3abc')),
            lambda r: r.update(procedure_id='other'),
            lambda r: r.update(lock_sha256='sha256:'+'1'*64),
            lambda r: r['resolved_inputs'].update(pods=8.0),
            lambda r: r['counts'].update({'applications.completed': 7}),
            lambda r: r.update(metrics={'stress.submission_to_observed_completion_seconds': 1.0}),
            lambda r: r['placements'].reverse(),
            lambda r: r['placements'][1].update(runtime_node='other'),
            lambda r: r['observed_images'][1].update(
                observed_image_id=r['observed_images'][1]['manifest_digest']),
            lambda r: r['observed_images'][0].update(
                staged_ref=r['observed_images'][0]['staged_ref'].replace(':5000', ':5001')),
            lambda r: r['expected_artifact_roles'].remove('warmup-cleanup.json'),
            lambda r: r['deployment_teardown'].update(status='not_requested', requested=False),
            lambda r: r['artifacts'].pop('cpu-2.json'),
        )):
            record = deepcopy(self.result)
            change(record)
            with self.subTest(case=i):
                self._reject(record)

    def test_rehashed_artifacts_cannot_move_a_poll_or_change_the_report(self):
        for role, change in (
            ('completed.json', lambda d: d['timing'].update(cpu_clock_equivalence=0)),
            ('completed.json', lambda d: d['timing'].update(last_incomplete_before_ns=30)),
            ('protocol.json', lambda d: d.update(pods_per_worker=8)),
            ('cpu-1.json', lambda d: d.update(owner_before_ns=1)),
            ('cpu-samples.json', lambda d: d.update(scope='continuous')),
            ('infrastructure.invocation', lambda d: d.update(registry_port=5001)),
        ):
            path = self.root/self.result['artifacts'][role]['path']
            original = path.read_bytes()
            document = analysis.decode(original)
            change(document)
            record = deepcopy(self.result)
            replace_artifact(self.root, record, role, canonical_json(document))
            with self.subTest(role=role):
                self._reject(record)
            path.write_bytes(original)
        replace_artifact(self.root, self.result, 'cpu-4.json', b'{}')
        self._reject(self.result)

    def test_guest_keys_require_separate_lines_and_distinct_identities(self):
        path = self.root/'guest_known_hosts'
        original = path.read_bytes()
        record = deepcopy(self.result)
        replace_artifact(self.root, record, 'infrastructure.guest_known_hosts',
                         original.replace(b'\n', b'\x0b'))
        self._reject(record)
        rows = original.decode('ascii').splitlines()
        rows[1] = rows[1].split()[0]+' '+rows[0].partition(' ')[2]
        replace_artifact(self.root, self.result, 'infrastructure.guest_known_hosts',
                         ('\n'.join(rows)+'\n').encode())
        self._reject(self.result)

    def test_gateway_cannot_use_an_allocated_address_or_leave_the_guest_network(self):
        invocation = analysis.decode((self.root/'invocation.json').read_bytes())
        provider = {'base_path': invocation['workspace'],
                    'ip': {'prefix': '192.168', 'middle': 100, 'middle_base': 90}}
        pins = (self.root/'guest_known_hosts').read_bytes()

        def verify(gateway):
            provider['gateway'] = invocation['gateway'] = gateway
            return analysis.local_cloud_ips(provider, invocation, pins, 3)

        self.assertEqual(verify('192.168.1.99'),
                         ('192.168.100.2', '192.168.100.3', '192.168.100.4'))
        for gateway in [*invocation['reserved_ips'], '192.169.1.99']:
            with self.subTest(gateway=gateway), self.assertRaisesRegex(ValueError, 'invocation'):
                verify(gateway)
        provider['ip']['middle_base'] = 100
        invocation['reserved_ips'].remove('192.168.90.2')
        invocation['reserved_ips'] = sorted([*invocation['reserved_ips'], '192.168.100.2'])
        with self.assertRaisesRegex(ValueError, 'invocation'):
            verify('192.168.1.99')

    def test_bound_expansion_before_replaying_an_untrusted_lock(self):
        lock = analysis.decode((self.root/'experiment_lock.json').read_bytes())
        infra = lock['payload']['settings']['infrastructure']
        infra['clusters'][0]['resources']['vms']['count'] = 10**12
        lock['payload_sha256'] = analysis.sha(canonical_json(lock['payload']))
        raw = canonical_json(lock)+b'\n'
        replace_artifact(self.root, self.result, 'experiment.lock', raw)
        self.result['lock_sha256'] = 'sha256:'+analysis.sha(raw)
        with patch.object(kube_kata_inputs, 'replay_lock', side_effect=AssertionError):
            self._reject(self.result)

    def test_bound_artifacts_before_hashing_and_recheck_after_open(self):
        profile = inputs.Inputs(self.root)
        (self.root/'benchmark/request.json').write_bytes(b'[]')
        with self.assertRaisesRegex(ValueError, 'SHA'):
            profile.read('request.json')
        for role, size in (('commands.jsonl', 49*1024**2), ('request.json', 3*1024**2)):
            record = deepcopy(self.result)
            record['artifacts'][role]['size'] = size
            (self.root/'result.json').write_bytes(canonical_json(record))
            with self.subTest(role=role), patch.object(result_bundle, '_validate_receipt',
                    side_effect=AssertionError), self.assertRaisesRegex(ValueError, 'byte limit'):
                inputs.Inputs(self.root)
