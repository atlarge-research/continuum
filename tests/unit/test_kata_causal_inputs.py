"""Bounded live native Start observations retain independent raw causal holds."""

# pylint: disable=protected-access,missing-function-docstring,cell-var-from-loop
import base64
from copy import deepcopy
import contextlib
import csv
import io
import json
import math
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from modules.benchmarks import result_bundle
from modules.benchmarks.execution import CaptureFailure
from modules.benchmarks.empty_kata import resource_replay, timing_inputs, trace
from modules.benchmarks import analysis
from tests.unit.empty_clock_fixtures import observation
from tests.unit import test_kata_timing_inputs as fixtures


class KataResourceInputTests(fixtures.KataTimingCase):  # pylint: disable=too-many-public-methods
    """Boundary resource reads never delay binding with a catch-up sampler."""

    def setUp(self):
        super().setUp()
        self.run.controller.name, self.run.worker.name = 'controller', 'worker'
        self.resources = timing_inputs.Resources(self.run, clocked=False)
        self.now, self.calls, self.guests, self.fault = [0], [], [], None
        self.run.node_identities = {1: {'node_uid': 'controller-uid', 'boot_id': 'controller-boot'},
                                    2: {'node_uid': 'worker-uid', 'boot_id': 'worker-boot'}}
        self.nodes = {'items': [{'metadata': {'name': name, 'uid': name+'-uid'},
            'status': {'nodeInfo': {'bootID': name+'-boot'},
                       'conditions': [{'type': 'Ready', 'status': 'True'}]}}
            for name in ('controller', 'worker')]}
        self.pods = {'items': [{'metadata': {'name': role+'-controller', 'uid': role+'-uid',
            'namespace': 'kube-system', 'labels': {'component': role}},
            'spec': {'nodeName': 'controller', 'containers': [{'name': role, 'image': role}]},
            'status': {'phase': 'Running', 'containerStatuses': [{'name': role, 'ready': True,
                'restartCount': 0, 'state': {'running': {}},
                'containerID': 'containerd://'+f'{index+1:064x}'}]}}
            for index, role in enumerate(timing_inputs.RESOURCE_COMPONENTS)]}
        self.enterContext(patch.object(
            timing_inputs.time, 'monotonic', side_effect=lambda: self.now[0]))
        self.enterContext(patch.object(self.run, 'command', side_effect=self.command))

    def command(self, guest, arguments, *, timeout):
        if guest == self.run.worker:
            self.assertEqual(arguments[-1], timing_inputs.RESOURCE_OS_CLOCKED)
        self.assertLessEqual(timeout, 3)
        self.assertLessEqual(self.run.phase_deadline, self.now[0]+5)
        self.calls.append(arguments)
        self.guests.append(guest.vm_id)
        self.run.serial += 1
        prefix = f'command-{self.run.serial:04d}'
        worker_timeout = self.fault == 'transport-timeout' and guest == self.run.worker
        first_timeout = self.fault == 'timeout-before-submit' and arguments[-3:] == (
            'nodes', '-o', 'json')
        if worker_timeout or first_timeout:
            self.run.save(prefix+'.stdout', b'partial')
            self.run.save(prefix+'.stderr', b'')
            error = TimeoutError('scoped worker transport timeout')
            raise CaptureFailure(error, b'partial', b'') from error
        if self.fault == 'timeout':
            self.run.save(prefix+'.stdout', b'partial')
            raise TimeoutError('finite resource command deadline')
        if arguments[-1] in (timing_inputs.RESOURCE_OS, timing_inputs.RESOURCE_OS_CLOCKED):
            boot = guest.name+'-boot'
            document = {'boot_id': boot, 'stat': 'cpu 1 2 3 4 5 6 7 8 9 10\n',
                'boot_id_after': boot,
                'clock_ticks_per_second': 100,
                'free_returncode': 0, 'free_stderr': '',
                'free': 'Mem: 1000 200 500 0 300 700\n',
                'meminfo': 'MemTotal: 1000 kB\nMemFree: 500 kB\nMemAvailable: 700 kB\n'}
            if self.fault == 'os-boot':
                document['boot_id'] = 'foreign'
            if arguments[-1] == timing_inputs.RESOURCE_OS_CLOCKED:
                base = 1000+100*int(self.now[0])
                document['read_brackets'] = {key: list(range(base+4*i, base+4*i+4))
                                             for i, key in enumerate(timing_inputs.OS_READS)}
        elif '--raw' not in arguments:
            document = deepcopy(self.pods if 'pods' in arguments else self.nodes)
            if (self.fault == 'changed' or self.fault == 'after-change'
                    and len(self.calls) == self.after_change_at) and 'pods' in arguments:
                document['items'][0]['metadata']['uid'] = 'foreign'
            if self.fault == 'duplicate-pod' and 'pods' in arguments:
                document['items'].append(deepcopy(document['items'][0]))
        else:
            node = arguments[-1].endswith('/nodes')
            names = ['controller', 'worker'] if node else [
                row['metadata']['name'] for row in self.pods['items']]
            rows = []
            for name in names:
                usage = {'cpu': '1m', 'memory': '20Mi'}
                second = 0 if self.fault in ('metadata-only', 'conflict') else int(self.now[0])
                minute, second = divmod(second, 60)
                row = {'metadata': {'name': name, 'creationTimestamp': str(self.now[0]),
                    'namespace': 'kube-system'},
                    'timestamp': f'2026-11-25T00:{minute:02d}:{second:02d}Z',
                    'window': '15s'}
                if node:
                    row['usage'] = usage
                else:
                    role = next(p['spec']['containers'][0]['name'] for p in self.pods['items']
                                if p['metadata']['name'] == name)
                    row['containers'] = [{'name': role, 'usage': usage}]
                if self.fault == 'conflict':
                    usage['memory'] = str(20+self.now[0])+'Mi'
                rows.append(row)
            if self.fault == 'missing':
                rows.pop()
            if self.fault == 'duplicate-metric':
                rows.append(deepcopy(rows[0]))
            document = {'items': rows}
        raw = json.dumps(document).encode()
        self.run.save(prefix+'.stdout', raw)
        self.run.save(prefix+'.stderr', b'')
        return raw

    def test_due_spacing_never_catches_up_and_preserves_advancing_raw_sources(self):
        self.resources.begin()
        self.assertEqual(len(self.calls), 7)
        self.now[0] = 4
        self.resources.due(deadline=150)
        self.assertEqual(len(self.calls), 7)
        self.now[0] = 35
        self.resources.due(deadline=150)
        self.resources.due(deadline=150)
        self.assertEqual(len(self.calls), 14)
        self.assertEqual(self.resources.next_due, 40)
        self.resources.complete({'metadata': {'uid': 'fixture-job'}}, self.run.serial)
        self.assertEqual(len(self.calls), 14)  # No final read inside the minimum spacing.
        self.resources.finish()
        saved = json.loads((self.run.directory/'benchmark/resource-inputs.json').read_bytes())
        self.assertTrue(saved['complete'])
        self.assertEqual(set(saved['advancing_scrapes'].values()), {2})
        self.assertFalse(saved['cpu_delta_derived'])
        self.assertIsNone(self.run.phase_deadline)

    def test_resource_observers_lead_baseline_and_close_at_separate_deadline(self):
        resources = self.capture.resources
        with patch.object(timing_inputs.clock, 'Window') as create:
            window = create.return_value
            window.closed = False
            window.files = {}
            self.assertEqual(resources.start_clock_window(), 45)
            window.start.assert_called_once_with()
            resources.begin()
            self.now[0] = 900
            resources.due()
            window.finish.assert_called_once_with()
        receipt = json.loads((self.run.directory/'benchmark/resource-clock-window.json')
                             .read_bytes())
        self.assertEqual(receipt['errors'], ['R04 resource clock deadline reached'])
        self.assertEqual(len(resources.samples), 1)

    def test_resource_clock_precision_fits_the_full_observer_budget(self):
        """Check the longest armed lifetime, including startup and shutdown samples."""
        resources = self.capture.resources
        with (patch.object(timing_inputs.clock, 'Window') as create,
              patch.object(timing_inputs.threading, 'Timer')):
            resources.start_clock_window()
            options = create.call_args.kwargs
            self.assertEqual(options['sample_interval'], .1)
            self.assertEqual(options.get('initial_sampling'), (.020, 90))
            self.assertTrue(options['resource'])
        self.assertEqual(timing_inputs.RESOURCE_SETTLE_SECONDS, 45)
        self.assertEqual(timing_inputs.RESOURCE_SAMPLE_SECONDS, 45)
        self.assertEqual(timing_inputs.RESOURCE_CLOCK_SECONDS, 900)
        clock = timing_inputs.clock
        self.assertEqual(clock.R04_RESOURCE_OBSERVER_SECONDS, 960)
        fast, duration = options['initial_sampling']
        interval = options['sample_interval']
        observer = clock._Observer([], {}, {}, **options)
        self.assertEqual(observer._wait_interval(duration - .001), fast)
        self.assertEqual(observer._wait_interval(duration), interval)
        count = (math.ceil(duration / fast)
                 + math.ceil((clock.R04_RESOURCE_OBSERVER_SECONDS - duration) / interval) + 2)
        self.assertLess(count, 20_000)
        # Upper-width IDs, canonical guest boot UUID and 19-digit clock operands.
        stamp = 2**63-1
        frame = timing_inputs.canonical_json
        request = frame({'action': 'sample', 'id': count}).decode()+'\n'
        response = json.dumps({'type': 'sample', 'id': count, 'wall_ns': stamp,
                               'boot_id': 'a'*36}, sort_keys=True)+'\n'
        row = frame({'request': request, 'response': response,
                     'before_ns': stamp, 'after_ns': stamp})
        self.assertLess(count*(len(row)+1)+2048+262144, clock.CAP)

    def test_resource_clock_timer_signals_both_observers_before_owner_poll(self):
        resources = self.capture.resources
        with (patch.object(timing_inputs.clock, 'Window') as create,
              patch.object(timing_inputs.threading, 'Timer') as timer):
            window = create.return_value
            window.files = {}
            self.assertEqual(resources.start_clock_window(), 45)
            delay, callback = timer.call_args.args
            self.assertEqual(delay, 900)
            callback(*timer.call_args.kwargs['args'])
            window.request_stop.assert_called_once_with()
            window.finish.assert_not_called()
            self.assertNotIn(timing_inputs.RESOURCE_CLOCK_ROLE, self.run.artifacts)
            resources.finish()
            timer.return_value.cancel.assert_called_once_with()
            timer.return_value.join.assert_called_once_with(timeout=1)
            window.finish.assert_called_once_with()
            self.assertEqual(resources.clock_errors, ['R04 resource clock deadline reached'])

    def test_resource_clock_join_interruption_still_finalizes_observers(self):
        resources = self.capture.resources
        with (patch.object(timing_inputs.clock, 'Window') as create,
              patch.object(timing_inputs.threading, 'Timer') as timer):
            window = create.return_value
            window.files = {}
            timer.return_value.join.side_effect = KeyboardInterrupt
            resources.start_clock_window()
            with self.assertRaises(KeyboardInterrupt):
                resources.finish_clock_window()
            resources.finish_clock_window()
        window.finish.assert_called_once_with()
        self.assertIn(timing_inputs.RESOURCE_CLOCK_ROLE, self.run.artifacts)

    def test_resource_clock_partial_start_and_prebaseline_stop_are_finalized(self):
        for failed in (True, False):
            with self.subTest(failed=failed), patch.object(timing_inputs.clock, 'Window') as create:
                resources = timing_inputs.Resources(self.run)
                self.run.artifacts.pop(timing_inputs.RESOURCE_CLOCK_ROLE, None)
                window = create.return_value
                window.files = {}
                if failed:
                    window.start.side_effect = OSError('worker observer not ready')
                self.assertEqual(resources.start_clock_window(), 10 if failed else 45)
                resources.finish()  # Also used when settling is interrupted before baseline.
                window.finish.assert_called_once_with()
                self.assertEqual(bool(resources.clock_errors), failed)
                self.assertFalse(resources.samples)

    def test_clocked_capture_resumes_at_next_boundary_after_native_timeout(self):
        resources = self.capture.resources
        resources.begin()
        self.run.current = {'uid': 'fixture-job'}
        self.fault = 'transport-timeout'
        self.now[0] = 45
        resources.due(deadline=150)
        self.assertFalse(resources.stopped)
        self.assertEqual({item['distinct'] for item in resources.sources.values()}, {1})
        self.fault = None
        self.now[0] = 46
        resources.due(deadline=150)
        self.assertEqual(len(resources.samples), 2)
        self.now[0] = 90
        resources.due(deadline=150)
        self.assertEqual(len(resources.samples), 3)
        self.assertEqual({item['distinct'] for item in resources.sources.values()}, {2})
        self.assertIsNone(self.run.phase_deadline)

    def test_current_capture_brackets_both_guest_os_reads_on_raw_owner_clock(self):
        resources = self.capture.resources
        resources.begin()
        self.assertEqual(len(resources.samples[0]['commands']), 8)
        self.assertIn('owner_raw_before_ns', resources.samples[0]['commands'][5])
        self.assertEqual(resources.samples[0]['owner_clock'], 'CLOCK_MONOTONIC_RAW')
        self.assertEqual(self.guests, [1, 1, 1, 1, 1, 2, 1, 1])

    def test_unavailable_owner_clock_holds_optional_baseline(self):
        resources = self.capture.resources
        with patch.object(resources, 'owner_now', side_effect=OSError('raw clock unavailable')):
            resources.begin()
        self.assertTrue(resources.stopped)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.run.phase_deadline)
        self.assertNotIn('owner_before_ns', resources.samples[0])
        self.assertNotIn('owner_after_ns', resources.samples[0])
        self.assertIn('raw clock unavailable', resources.samples[0]['error']['detail'])

    def test_unavailable_owner_clock_keeps_collected_command_streams(self):
        resources = self.capture.resources
        with patch.object(resources, 'owner_now', side_effect=[1, 2, OSError('read failed'), 4]):
            resources.begin()
        sample, = resources.samples
        command, = sample['commands']
        self.assertEqual(set(command['streams']), {'stdout', 'stderr'})
        self.assertEqual(command['owner_raw_before_ns'], 2)
        self.assertNotIn('owner_raw_after_ns', command)
        self.assertEqual(sample['error']['detail'], 'read failed')
        self.assertIsNone(self.run.phase_deadline)

    def resource_bundle(self, root, fault, *, clocked=False, with_window=False):
        result, paths = fixtures.KataOfflineCoverageTests().bundle_fixture(root)
        result['placements'] = [{'vm_id': 2, 'runtime_node': 'worker',
                                 'guest_name': 'worker', 'role': 'worker'}]
        for node in self.nodes['items']:
            name = node['metadata']['name']
            node['metadata']['uid'] = name+'-node'
        for identity in self.run.node_identities.values():
            identity['node_uid'] = identity['node_uid'].replace('-uid', '-node')
        commands = root/paths['commands.jsonl']
        original = commands.read_bytes().splitlines(keepends=True)
        submit = json.loads(original[-1])['receipt']
        (root/paths[submit+'.stderr']).write_bytes(
            b'I1124 11:43:43.277588   22601 kubectl.go:32] '
            b'%!s(int64=1795517023277576043) [CONTINUUM] 0400\n')
        self.run.serial = len(original)
        if fault == 'timeout-before-submit':
            late = 'command-3999'
            for suffix in ('stdin', 'stdout', 'stderr'):
                paths[late+'.'+suffix] = paths.pop(submit+'.'+suffix)
            original[-1] = json.dumps({**json.loads(original[-1]), 'receipt': late}).encode()+b'\n'
        self.resources = timing_inputs.Resources(self.run, clocked=clocked)
        self.run.artifacts.clear()
        self.calls.clear()
        self.guests.clear()
        self.now[0] = 0
        self.run.current = None
        self.fault = None
        self.resources.begin()
        self.now[0] = 10
        self.run.current = {'uid': 'fixture-job'}
        recovering = fault in {'transport-timeout', 'timeout-binding', 'timeout-before-submit'}
        self.fault = 'transport-timeout' if recovering and fault != 'timeout-before-submit' else (
            fault if fault in {'missing', 'timeout', 'timeout-before-submit'} else None)
        if fault in ('missing-once', 'false-complete'):
            self.fault = 'missing'
        clock_ticks = iter(range(1, 19))

        def owner_now():
            if next(clock_ticks) == 18:
                raise OSError('raw clock unavailable after native reads')
            return self.resources.samples[0]['owner_after_ns']+100

        with contextlib.ExitStack() as guards:
            if fault == 'owner-end':
                guards.enter_context(patch.object(self.resources, 'owner_now', owner_now))
            self.resources.acquire('measured_boundary')
        if recovering or fault in ('missing-once', 'false-complete'):
            self.fault = None
            self.now[0] = 15
            self.resources.acquire('measured_boundary')
        completion_serial = self.run.serial+1
        completion_owner = self.resources.samples[-1].get('owner_after_ns', 0)+1
        final_poll = fault in ('clock-completion-final', 'clock-completion-wrong-order')
        if final_poll:
            self.run.serial = completion_serial
            self.now[0] = 14
            self.resources.acquire('measured_boundary')
        self.resources.stopped = True
        self.resources.stop_reason = self.resources.stop_reason or 'all_starts'
        self.resources.finish()
        for index, row in enumerate(self.resources.commands):
            if 'timeout' in row:
                name = row['timeout']
                paths[row['receipt']+'.timeout.json'] = name
                raw = (self.run.directory/name).read_bytes()
                if fault == 'timeout-binding':
                    raw = json.dumps({**json.loads(raw), 'vm_id': 1}).encode()
                (root/name).write_bytes(raw)
            for suffix, name in row['streams'].items():
                paths[row['receipt']+'.'+suffix] = name
                raw = (self.run.directory/name).read_bytes()
                if fault == 'free-failure' and index == 11 and suffix == 'stdout':
                    raw = json.dumps({**json.loads(raw), 'free_returncode': 1}).encode()
                if index == 13 and suffix == 'stdout' and fault in {'worker-boot', 'worker-read'}:
                    record = json.loads(raw)
                    if fault == 'worker-boot':
                        record['boot_id'] = 'foreign'
                    else:
                        record['read_brackets']['free'].reverse()
                    raw = json.dumps(record).encode()
                (root/name).write_bytes(raw)
        paths['resource-inputs.json'] = 'benchmark/resource-inputs.json'
        receipt = (self.run.directory/paths['resource-inputs.json']).read_bytes()
        if fault == 'false-complete':
            receipt = json.dumps({**json.loads(receipt), 'complete': True}).encode()
        if fault == 'owner-bracket':
            record = json.loads(receipt)
            record['samples'][1]['commands'][5]['owner_raw_after_ns'] = 2**63-1
            receipt = json.dumps(record).encode()
        (root/paths['resource-inputs.json']).write_bytes(receipt)
        completion = None
        completion_command = None
        if (fault or '').startswith('clock-completion'):
            label = f'command-{completion_serial:04d}'
            path = root/paths['measured.completed.json']
            completed = json.loads(path.read_bytes())
            job = completed['job']
            job['status'] = {'succeeded': 100}
            path.write_text(json.dumps(completed))
            completion = {'command': label, 'job_uid': job['metadata']['uid'],
                          'owner_ns': completion_owner}
            completion_command = {'receipt': label, 'returncode': 0,
                'vm_id': 2 if fault == 'clock-completion-foreign' else 1,
                'argv': ['/usr/bin/kubectl', '--namespace=default', '--request-timeout=10s',
                         'get', 'job', job['metadata']['name'], '--ignore-not-found', '-o', 'json']}
            for suffix, raw in (('stdout', json.dumps(job).encode()), ('stderr', b'')):
                role = label+'.'+suffix
                paths[role] = 'benchmark/'+role
                (root/paths[role]).write_bytes(raw)
        if with_window:
            self.add_resource_clock_receipts(root, paths, result, json.loads(receipt),
                                             fault=fault, completion=completion)
        with commands.open('wb') as stream:
            stream.writelines(original[:-1])
            for index, (row, argv) in enumerate(zip(self.resources.commands, self.calls)):
                if index == self.resources.command_count and fault != 'late-submission':
                    stream.write(original[-1])
                if index == 8 and fault == 'split-sample':
                    stream.write(b'{"receipt":"command-4000"}\n')
                if fault == 'timeout' and index == 7:
                    break  # Native capture failure saves partial bytes without a log row.
                if 'timeout' in row:
                    continue
                if fault == 'clock-completion-final' and index == 2*self.resources.command_count:
                    stream.write(json.dumps(completion_command).encode()+b'\n')
                stream.write(json.dumps({'receipt': row['receipt'],
                    'vm_id': 3-self.guests[index] if (fault == 'foreign-command' and index == 0
                                  or fault == 'wrong-worker-vm' and index == 13)
                             else self.guests[index],
                    'returncode': 0, 'argv': argv}).encode()+b'\n')
            if fault == 'late-submission':
                stream.write(original[-1])
            if completion_command and fault != 'clock-completion-final':
                stream.write(json.dumps(completion_command).encode()+b'\n')
        (root/'result.json').unlink()
        result_bundle.write_result_bundle(root, result=result, expected_artifact_roles=tuple(paths),
                                         artifact_paths=paths)

    def add_resource_clock_receipts(self, root, paths, result, resource, *, fault, completion):
        base = analysis.timestamp('2026-11-25T00:00:00Z')
        left = resource['samples'][0]['owner_before_ns']-10**9
        right = resource['samples'][-1]['owner_after_ns']+10**9
        if fault == 'clock-fence':
            left += 10**9
        files = {}
        for vm_id, identity in self.run.node_identities.items():
            name = 'node-'+str(vm_id)
            body = observation(name, identity['node_uid'], identity['boot_id'])
            if completion and fault != 'clock-completion-legacy-source':
                body.update(protocol=timing_inputs.clock.R04_RESOURCE_PROTOCOL,
                            observer_source_sha256=analysis.R04_RESOURCE_OBSERVER_SHA256)
            boot = resource['owner_boot_id']
            body['run_id'] = result['run_id'].replace('-', '')
            body['reference']['boot_id'] = body['owner_boot_id_after'] = boot
            for index, row in enumerate(body['samples']):
                raw = left+(right-left)*index//9
                step = 3 if fault == 'clock-precision' else 4
                wall = base+(-20+step*index)*10**9
                if index == 9 and fault == 'clock-precision':
                    wall = base+10_500_000_000
                row.update(before_ns=raw, after_ns=raw+5)
                row['response'] = json.dumps({**json.loads(row['response']), 'wall_ns': wall})+'\n'
            body['final']['wall_ns'] = base+17*10**9
            body['final_raw'] = json.dumps(body['final'])+'\n'
            role = 'resource-clock-'+name+'.json'
            paths[role] = 'benchmark/'+role
            raw = json.dumps(body).encode()
            (root/paths[role]).write_bytes(raw)
            files[name] = {'path': paths[role], 'bytes': len(raw), 'sha256': analysis.sha(raw)}
        if fault in ('clock-pin', 'clock-deadline-pin'):
            files['node-1'] = files['node-2']
        errors = []
        if fault in ('clock-deadline', 'clock-deadline-pin', 'clock-deadline-finish'):
            errors.append('R04 resource clock deadline reached')
        if fault == 'clock-deadline-finish':
            errors.append('clock.finish: fixture failure')
        role = timing_inputs.RESOURCE_CLOCK_ROLE
        paths[role] = 'benchmark/'+role
        receipt = {'kind': timing_inputs.RESOURCE_CLOCK_KIND, 'errors': errors,
                   'clock_files': files}
        if completion:
            receipt.update(kind=timing_inputs.RESOURCE_CLOCK_EXTENDED_KIND, completion=completion)
        if fault == 'clock-completion-v3':
            receipt.update(kind=timing_inputs.RESOURCE_CLOCK_CUTOFF_KIND,
                           cutoff={'population': None, 'job_recheck': None, 'holds': []})
        (root/paths[role]).write_text(json.dumps(receipt))

    def test_resource_clock_replay_reports_precision_fences_and_custody(self):
        for fault, text in ((None, ''), ('clock-pin', 'pin differs'),
                            ('clock-fence', 'outside owner clock fences'),
                            ('clock-precision', 'outside provisional wall ranges')):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.resource_bundle(root, fault, clocked=True, with_window=True)
                report = trace.r04_coverage(root)['resource_replay']
                self.assertEqual(report['status'], 'observations_verified')
                result = report['clock_window']
                self.assertFalse(result['producer_clock_qualified'])
                if fault:
                    self.assertEqual(result['status'], 'held')
                    self.assertIn(text, result['holds'][0])
                else:
                    self.assertEqual(result['status'], 'enclosures_observed')
                    self.assertEqual(result['samples'][1]['sample'], 2)
                if fault == 'clock-precision':
                    self.assertEqual(len(result['samples'][1]
                                         ['metrics_outside_provisional_wall_range']), 6)

    def test_resource_clock_deadline_retains_only_authenticated_clock_rows(self):
        deadline = 'R04 resource clock deadline reached'
        for fault, hold in (('clock-deadline', deadline),
                            ('clock-deadline-pin', 'R04 resource clock pin differs'),
                            ('clock-deadline-finish', 'R04 resource clock window incomplete')):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.resource_bundle(root, fault, clocked=True, with_window=True)
                report = trace.r04_coverage(root)['resource_replay']
                window = report['clock_window']
                self.assertEqual(window['status'], 'held')
                self.assertEqual(window['holds'], [hold])
                self.assertFalse(window['producer_clock_qualified'])
                self.assertFalse(report['clock_qualified'])
                self.assertFalse(report['continuous_coverage'])
                self.assertFalse(report['csv_families_qualified'])
                expected = [{'sample': index, 'owner_enclosed': True,
                             'metrics_outside_provisional_wall_range': []}
                            for index in (1, 2)] if fault == 'clock-deadline' else []
                self.assertEqual(window['samples'], expected)

    def test_extended_clock_validates_completed_job_without_inventing_a_final_sample(self):
        for fault, hold in (('clock-completion', None),
                            ('clock-completion-final', None),
                            ('clock-completion-v3', None),
                            ('clock-completion-wrong-order', 'R04 completion sample order differs'),
                            ('clock-completion-foreign', 'R04 measured completion command differs'),
                            ('clock-completion-legacy-source', 'causal clock protocol/run differs')):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.resource_bundle(root, fault, clocked=True, with_window=True)
                report = trace.r04_coverage(root)['resource_replay']
                window = report['clock_window']
                self.assertEqual(window['holds'], [hold] if hold else [])
                self.assertFalse(window['producer_clock_qualified'])
                self.assertFalse(report['csv_families_qualified'])
                if hold:
                    self.assertEqual(window['status'], 'held')
                    self.assertNotIn('measured_completion', window)
                else:
                    self.assertEqual(window['status'], 'enclosures_observed')
                    completion = window['measured_completion']
                    self.assertTrue(completion['owner_enclosed'])
                    expected = 3 if fault == 'clock-completion-final' else None
                    self.assertEqual(completion['sample_after'], expected)
                    if fault == 'clock-completion-v3':
                        self.assertEqual(window['historical_cutoff']['status'], 'held')
                        self.assertEqual(window['historical_cutoff']['holds'],
                                         ['R04 first full population unavailable'])

    def test_resource_timeout_replay_preserves_ordinals_and_later_observations(self):
        for fault, error in (('transport-timeout', None),
                             ('timeout-binding', 'R04 resource timeout command differs'),
                             ('timeout-before-submit',
                              'R04 resource timeout precedes measured submission')):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.resource_bundle(root, fault, clocked=True, with_window=True)
                report = trace.r04_coverage(root)['resource_replay']
                self.assertEqual(report['status'], 'held')
                self.assertFalse(report['continuous_coverage'])
                if error:
                    self.assertEqual(len(report['samples']), 1)
                    self.assertIn(error, report['holds'])
                    continue
                self.assertEqual(report['timeout_gaps'], [2])
                self.assertEqual(report['sample_attempts'], [1, 3])
                self.assertEqual(set(report['advancing_scrapes'].values()), {2})
                self.assertEqual([row['sample'] for row in report['clock_window']['samples']],
                                 [1, 3])

    def test_clock_loss_during_scoped_timeout_ends_capture(self):
        resources = self.capture.resources
        resources.begin()
        self.run.current = {'uid': 'fixture-job'}
        self.fault = 'transport-timeout'
        self.now[0] = 10
        anchor = resources.samples[0]['owner_after_ns']
        stamps = [anchor+index for index in range(1, 14)]+[OSError('owner clock lost')]
        with patch.object(resources, 'owner_now', side_effect=stamps):
            resources.acquire('measured_boundary')
        self.assertTrue(resources.stopped)
        self.assertEqual(resources.recovered_timeouts, 0)
        self.assertNotIn('owner_after_ns', resources.samples[-1])
        self.assertEqual([error['type'] for error in resources.errors],
                         ['CaptureFailure', 'OSError'])

    def test_third_scoped_timeout_ends_resource_capture(self):
        resources = self.capture.resources
        resources.begin()
        self.run.current = {'uid': 'fixture-job'}
        self.fault = 'transport-timeout'
        for index, tick in enumerate((10, 15, 20)):
            self.now[0] = tick
            resources.acquire('measured_boundary')
            self.assertEqual(resources.stopped, index == 2)
        self.assertEqual(resources.recovered_timeouts, 2)
        self.assertEqual(len(resources.errors), 3)
        self.assertFalse(resources.samples[-1].get('resume_after_timeout'))

    def test_resource_replay_authenticates_raw_rows_after_move(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)/'original'
            root.mkdir(mode=0o700)
            self.resource_bundle(root, None)
            moved = root.rename(root.with_name('moved'))
            report = trace.r04_coverage(moved)['resource_replay']
            self.assertEqual(report['status'], 'observations_verified')
            self.assertEqual(len(report['samples']), 2)
            self.assertEqual(set(report['advancing_scrapes'].values()), {2})
            self.assertFalse(report['csv_families_qualified'])
            self.assertEqual(report['samples'][0]['controller_os'], {
                'cpu_ticks': list(range(1, 11)),
                'free_mem_row_bytes': [1000, 200, 500, 0, 300, 700]})

    def test_resource_export_keeps_authenticated_gaps_blank(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.resource_bundle(root, 'missing-once', clocked=True)
            coverage = trace.r04_coverage(root)
            report = coverage['resource_replay']
            self.assertEqual(report['status'], 'observations_with_gaps')
            self.assertIn('nodes/worker', report['samples'][1]['missing'])
            anchors = ('',)*len(resource_replay._EXPORT_ANCHOR_FIELDS)
            samples = list(enumerate(report['samples'], 1))
            artifacts = trace._R04Inputs(root).artifacts
            with patch.object(resource_replay, '_resource_export', return_value=(anchors, samples)):
                table = resource_replay.metrics_resource_csv(coverage, artifacts)
                samples[:] = samples[1:2]
                with self.assertRaisesRegex(ValueError, 'missing throughout'):
                    resource_replay.metrics_resource_csv(coverage, artifacts)
            rows = list(csv.DictReader(table.splitlines()))
            self.assertEqual(len(rows), 18)
            gaps = [row for row in rows if not row['metrics_timestamp']]
            self.assertEqual(len(gaps), 2)
            for row in gaps:
                self.assertEqual(row['attempt'], '2')
                self.assertTrue(row['bracket_node_uid'] and row['metrics_stdout_sha256'])
                for field in ('cpu_quantity', 'memory_quantity', 'advancing'):
                    self.assertEqual(row[field], '')

    def test_resource_replay_retains_verified_prefix_and_holds_invalid_samples(self):
        for fault, accepted in (('missing', 2), ('false-complete', 3), ('timeout', 1),
                                ('foreign-command', 0),
                                ('late-submission', 1), ('split-sample', 1), ('free-failure', 1)):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                self.resource_bundle(Path(temporary), fault)
                result = trace.r04_coverage(Path(temporary))
                self.assertEqual(result['applications'], 100)
                report = result['resource_replay']
                self.assertEqual(report['status'], 'held')
                self.assertEqual(len(report['samples']), accepted)
                self.assertTrue(report['holds'])
                if fault == 'missing':
                    self.assertEqual(len(report['samples'][1]['missing']), 2)
                if fault == 'timeout':
                    self.assertEqual(report['partial_sample'], 2)
                if fault == 'split-sample':
                    self.assertIn('not contiguous', report['holds'][0])
                if fault == 'free-failure':
                    self.assertIn('free read failed', report['holds'][0])

    def test_clocked_resource_replay_binds_both_guests_and_native_brackets(self):
        for fault, detail in ((None, ''), ('wrong-worker-vm', 'command differs'),
                              ('worker-boot', 'OS boot changed'),
                              ('worker-read', 'OS read bracket differs'),
                              ('owner-bracket', 'owner command bracket differs'),
                              ('owner-end', 'Native resource sample ended with an error')):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                self.resource_bundle(Path(temporary), fault, clocked=True)
                result = trace.r04_coverage(Path(temporary))
                self.assertEqual(result['applications'], 100)
                report = result['resource_replay']
                self.assertEqual(report['owner_clock'], 'CLOCK_MONOTONIC_RAW')
                self.assertFalse(report['clock_qualified'])
                self.assertFalse(report['csv_families_qualified'])
                self.assertEqual(len(report['samples']), 1 if fault else 2)
                baseline = report['samples'][0]
                self.assertEqual(baseline['controller_os']['boot_id'], 'controller-boot')
                self.assertEqual(baseline['worker_os']['boot_id'], 'worker-boot')
                self.assertEqual(baseline['worker_os']['read_brackets']['free'],
                                 [1008, 1009, 1010, 1011])
                if fault:
                    self.assertEqual(report['status'], 'held')
                    self.assertIn(detail, report['holds'][0])
                else:
                    self.assertEqual(report['status'], 'observations_verified')

    def test_malformed_metrics_items_are_not_missing_measurements(self):
        self.resources.identities = {'nodes': {'worker': {}}}
        with self.assertRaisesRegex(ValueError, 'Metrics items'):
            self.resources.metrics({'items': {}}, 'nodes', {'missing': []})

    def test_missing_equal_metadata_and_conflicting_duplicate_samples_remain_explicit(self):
        self.fault = 'metadata-only'
        self.resources.begin()
        self.now[0] = 5
        self.resources.acquire('measured_boundary')
        self.assertFalse(self.resources.errors)
        self.assertEqual({row['distinct'] for row in self.resources.sources.values()}, {1})
        self.fault = 'missing'
        self.now[0] = 10
        self.resources.acquire('measured_boundary')
        self.assertEqual(len(self.resources.samples[-1]['missing']), 2)
        self.assertFalse(self.resources.errors)

    def test_identity_duplicate_timeout_and_scrape_conflict_hold_only_resource_capture(self):
        for fault in ('changed', 'after-change', 'duplicate-pod', 'duplicate-metric', 'timeout',
                      'os-boot',
                      'conflict'):
            with self.subTest(fault=fault):
                self.resources = timing_inputs.Resources(self.run, clocked=False)
                self.fault = 'metadata-only'
                self.now[0] = 0
                self.resources.begin()
                self.fault = fault
                self.after_change_at = len(self.calls)+7
                self.now[0] = 5
                self.resources.acquire('measured_boundary')
                self.assertTrue(self.resources.stopped)
                self.assertTrue(self.resources.errors)
                self.assertFalse(self.capture.errors)
                self.assertFalse(self.capture.causal_errors)
                self.assertIsNone(self.run.phase_deadline)
                if fault == 'timeout':
                    partial = self.resources.samples[-1]['commands'][0]['streams']['stdout']
                    self.assertEqual((self.run.directory/partial).read_bytes(), b'partial')

    def test_completion_records_serial_and_closes_the_resource_window(self):
        self.resources.begin()
        self.now[0] = 5
        self.resources.due(deadline=5)
        self.assertEqual(len(self.calls), 7)
        with patch.object(self.resources, 'finish_clock_window') as close:
            self.resources.complete({'metadata': {'uid': 'fixture-job'}}, 11)
        close.assert_called_once()
        self.assertEqual(len(self.calls), 14)
        self.assertEqual(self.resources.samples[-1]['relation'], 'measured_boundary')
        self.assertEqual(self.resources.final_relation, 'measured_completion_sample')
        self.assertEqual(close.call_args.kwargs['completion']['command'], 'command-0011')
        self.resources.due()
        self.assertEqual(len(self.calls), 14)

    def test_historical_population_pins_first_exact_full_poll(self):
        resources = self.capture.resources
        self.run.current = {'uid': 'fixture-job'}
        pods = [{'status': {'phase': 'Running'}} for _ in range(99)]
        full = pods + [{'status': {'phase': 'Succeeded'}}]
        with (patch.object(self.run, 'pods', side_effect=[pods, full, full]),
              patch.object(resources, 'owner_now', side_effect=[10, 20, 21])):
            self.assertEqual(resources.read_population(), pods)
            self.assertIsNone(resources.cutoff['population'])
            self.run.serial = 9
            self.assertEqual(resources.read_population(), full)
            self.run.serial = 10
            self.assertEqual(resources.read_population(), full)
        self.assertEqual(resources.cutoff['population'], {
            'command': 'command-0009', 'job_uid': 'fixture-job',
            'owner_before_ns': 20, 'owner_after_ns': 21})

    def test_historical_cutoff_wait_is_bounded_and_rechecks_owned_job_once(self):
        for admitted in (True, False):
            with self.subTest(admitted=admitted):
                resources = timing_inputs.Resources(self.run)
                resources.started = True
                resources.clock_deadline = 300
                resources.cutoff['population'] = {'owner_after_ns': 5_000_000_000}
                self.now[0] = 195
                self.run.phase_deadline = 250 if admitted else 210
                job = {'metadata': {'uid': 'fixture-job'}, 'status': {'succeeded': 100}}
                self.run.serial = 40

                def job_read():
                    self.run.serial += 1
                    return job

                def sleep(seconds):
                    self.now[0] += seconds

                def sample(relation):
                    resources.samples.append({'relation': relation})
                    self.assertEqual(self.now[0], 205)

                with (patch.object(resources, 'owner_now',
                                   side_effect=lambda: int(self.now[0]*10**9)),
                      patch.object(timing_inputs.time, 'sleep', side_effect=sleep),
                      patch.object(self.run, 'get_job', side_effect=job_read) as query,
                      patch.object(resources, 'acquire', side_effect=sample) as acquire):
                    resources.complete(job, self.run.serial)
                if admitted:
                    query.assert_called_once_with()
                    acquire.assert_called_once_with('measured_boundary')
                    self.assertEqual(resources.cutoff['job_recheck'], {
                        'command': 'command-0041', 'owner_ns': 205_000_000_000,
                    })
                    self.assertEqual(resources.final_relation, 'historical_cutoff_sample')
                else:
                    query.assert_not_called()
                    acquire.assert_not_called()
                    self.assertIsNone(resources.cutoff['job_recheck'])
                    self.assertEqual(self.now[0], 195)

    def test_historical_cutoff_replay_verifies_first_list_and_post_completion_job(self):
        labels = {'continuum.io/phase': 'measured', 'continuum.io/run': 'r04-fixture'}
        job_meta = {'namespace': 'default', 'name': 'fixture-job', 'uid': 'fixture-uid',
                    'labels': labels}
        job = {'metadata': job_meta, 'spec': {'completions': 100}, 'status': {'succeeded': 100}}
        pods = [{'metadata': {'namespace': 'default', 'name': f'pod-{index}',
                              'uid': f'uid-{index}', 'labels': labels,
                              'ownerReferences': [{'kind': 'Job', 'controller': True,
                                  'name': job_meta['name'], 'uid': job_meta['uid']}]},
                 'status': {'phase': 'Succeeded' if index == 0 else 'Running'}}
                for index in range(100)]
        argv = resource_replay.KUBE_GET
        pod_read = argv+['pods', '-l', 'continuum.io/phase=measured,continuum.io/run=r04-fixture',
                         '-o', 'json']
        job_read = argv+['job', job_meta['name'], '--ignore-not-found', '-o', 'json']
        index = {f'command-{serial:04d}': (serial, {'vm_id': 1, 'returncode': 0,
                     'argv': args}) for serial, args in enumerate(
                        ([], pod_read, pod_read, job_read, job_read, []), 1)}
        reader = SimpleNamespace(index=index, submission_line=1, submission_label='command-0001',
                                 driver=SimpleNamespace(controller=SimpleNamespace(vm_id=1)))
        cutoff = {'population': {'command': 'command-0003', 'job_uid': job_meta['uid'],
                                  'owner_before_ns': 10, 'owner_after_ns': 11},
                  'job_recheck': {'command': 'command-0005',
                                  'owner_ns': timing_inputs.RESOURCE_CUTOFF_NS+11}, 'holds': []}
        target = timing_inputs.RESOURCE_CUTOFF_NS+11
        report = {'samples': [{'owner_before_ns': target+1, 'owner_after_ns': target+2,
                               'commands': [{'receipt': 'command-0006'}]}]}
        foreign_job = {**job, 'metadata': {**job_meta, 'uid': 'foreign'}}
        for fault in (None, 'earlier-full', 'foreign-job', 'wrong-serial', 'rename',
                      'extra-controller', 'early-recheck'):
            with self.subTest(fault=fault):
                label = 'command-0010' if fault == 'wrong-serial' else 'command-0005'
                cutoff['job_recheck']['command'] = label
                reader.index = {key if key != 'command-0005' else label: item
                                for key, item in index.items()}
                candidate = deepcopy(pods)
                if fault == 'rename':
                    candidate[0]['metadata']['name'] = 'foreign-name'
                if fault == 'extra-controller':
                    candidate[0]['metadata']['ownerReferences'].append(
                        {'controller': True, 'kind': 'Job', 'name': 'other', 'uid': 'foreign'})
                completion = target+1 if fault == 'early-recheck' else 12
                clocks = {'samples': [{'sample': 1, 'owner_enclosed': True}],
                          'measured_completion': {'command': 'command-0004',
                                                  'owner_ns': completion}}
                sources = {'command-0002': {'kind': 'List', 'apiVersion': 'v1',
                                             'items': pods if fault == 'earlier-full' else pods[:-1]},
                           'command-0003': {'kind': 'List', 'apiVersion': 'v1', 'items': candidate},
                           label: foreign_job if fault == 'foreign-job' else job}
                projection = SimpleNamespace(read=lambda role, _cap: (
                    json.dumps(sources[role.split('.')[0]]).encode()
                    if role.endswith('.stdout') else b''))
                inputs = SimpleNamespace(projection=lambda _cap: projection)
                result = resource_replay._historical_cutoff(
                    inputs, reader, report, clocks, cutoff=cutoff, job=job,
                    measured_pods={row['metadata']['uid']: row['metadata']['name']
                                   for row in pods}, fences=(1, target+3))
                if fault:
                    self.assertEqual(result['status'], 'held')
                    self.assertNotIn('right_edge_attempt', result)
                else:
                    self.assertEqual(result['status'], 'right_edge_observed')
                    self.assertEqual(result['prior_lists_verified'], 1)
                    self.assertEqual(result['right_edge_attempt'], 1)

    def test_historical_cutoff_interrupt_finalizes_without_reading_again(self):
        resources = timing_inputs.Resources(self.run)
        resources.started = True
        resources.clock_deadline = 300
        resources.cutoff['population'] = {'owner_after_ns': 5_000_000_000}
        self.now[0] = 195
        with (patch.object(resources, 'owner_now', return_value=195_000_000_000),
              patch.object(timing_inputs.time, 'sleep', side_effect=KeyboardInterrupt),
              patch.object(resources, 'finish_clock_window') as finish,
              patch.object(self.run, 'get_job') as job_read):
            with self.assertRaises(KeyboardInterrupt):
                resources.complete({'metadata': {'uid': 'fixture-job'}}, 40)
        job_read.assert_not_called()
        self.assertEqual(finish.call_args.kwargs['completion']['command'], 'command-0040')

    def test_fixed_count_and_byte_caps_stop_resources_without_widening_driver_limits(self):
        self.resources.begin()
        self.resources.samples = [deepcopy(self.resources.samples[0]) for _ in range(32)]
        self.resources.acquire('measured_boundary')
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(self.resources.stop_reason, 'fixed_sample_cap')
        self.resources = timing_inputs.Resources(self.run, clocked=False)
        self.resources.read_bytes = 4*1024*1024
        self.resources.begin()
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(self.resources.stop_reason, 'resource_capture_failed')

    def test_stale_source_hold_is_explicit_without_manufacturing_a_first_cpu_delta(self):
        self.fault = 'metadata-only'
        self.resources.begin()
        self.now[0] = 5
        self.resources.acquire('measured_boundary')
        self.resources.finish()
        receipt = json.loads((self.run.directory/'benchmark/resource-inputs.json').read_bytes())
        self.assertFalse(receipt['complete'])
        self.assertEqual(len(receipt['holds']), 6)
        self.assertIsNone(receipt['first_cpu_delta'])


class KataCausalInputTests(fixtures.KataTimingCase):
    """Exercise the live collector using native record shapes and bounded batches."""

    def setUp(self):
        super().setUp()
        self.run.boot = 'worker-boot'
        self.window = SimpleNamespace(closed=False, files={}, observers=[], start=lambda: None)
        def finish():
            self.window.closed = True
        self.window.finish = finish
        self.capture.causal_window = self.window
        self.capture.causal_deadline = timing_inputs.time.monotonic()+100

    def records(self, count=100):
        records = [{'pod': {'metadata': {'name': 'pod-'+str(i), 'uid': 'uid-'+str(i)}},
                 'cri': {'pod_uid': 'uid-'+str(i), 'container_id': f'{i+1:064x}',
                         'sandbox_id': f'{i+101:064x}', 'container_attempt': 0,
                         'sandbox_attempt': 0}, 'seen_running': True} for i in range(count)]
        self.run.proofs = {row['cri']['pod_uid']: {'current': row['cri']} for row in records}
        self.run.current = {'records': {row['cri']['pod_uid']: row for row in records}}
        return records

    def response(self, paths, raw=b'2026-11-25T01:48:01Z stdout F Start the application\n'):
        return {'boot_id': self.run.boot, 'logs': [{'path': path, 'device': 1, 'inode': 2,
                'bytes': len(raw), 'sha256': analysis.sha(raw),
                'data': base64.b64encode(raw).decode()} for path in paths]}

    def reader(self, make_document):
        def command(_guest, argv, *, payload, receipt, timeout):
            self.assertEqual(argv[-1], timing_inputs.START_LOG_BATCH)
            self.assertLessEqual(timeout, 10)
            paths = json.loads(payload)['paths']
            self.assertLessEqual(len(paths), 16)
            document = make_document(paths)
            raw = json.dumps(document).encode()
            self.capture.save(receipt, raw)
            return raw
        return command

    def test_retry_then_stop_after_all_hundred_owned_start_frames(self):
        records = self.records()
        with patch.object(self.capture, 'command', side_effect=self.reader(
                lambda paths: self.response(paths, b''))):
            self.capture.observe_starts(records[:16])
        self.assertFalse(self.window.closed)
        with patch.object(self.capture, 'command', side_effect=self.reader(self.response)):
            for offset in range(0, 100, 16):
                self.capture.observe_starts(records[offset:offset+16])
        self.assertEqual(len(self.capture.causal_starts), 100)
        self.assertFalse(self.capture.causal_errors)
        self.assertTrue(self.window.closed)
        start = self.capture.causal_starts['uid-0']
        self.assertLessEqual(start['owner_before_ns'], start['owner_after_ns'])
        self.assertEqual(start['line'], 1)
        self.assertEqual(start['path'], '/var/log/pods/default_pod-0_uid-0/empty/0.log')
        self.assertTrue((self.run.directory/start['file']).exists())
        self.assertNotIn('measured-uid-0.application.cri', self.run.artifacts)

    def test_missing_logs_exhaust_finite_retries_without_changing_raw_errors(self):
        with patch.object(self.capture, 'command', side_effect=self.reader(lambda paths: {
                'boot_id': self.run.boot, 'logs': [{'path': path, 'missing': True}
                                                for path in paths]})):
            for _ in range(9):
                self.capture.observe_starts(self.records(1))
        self.assertTrue(self.window.closed)
        self.assertEqual(len(self.capture.causal_errors), 1)
        self.assertFalse(self.capture.errors)
        self.assertFalse(self.capture.causal_starts)

    def test_wrong_boot_duplicate_marker_rotated_log_and_deadline_are_held(self):
        for fault in ('boot', 'duplicate', 'rotation', 'deadline'):
            with self.subTest(fault=fault):
                self.capture.causal_errors.clear()
                self.capture.causal_prefixes.clear()
                self.window.closed = False
                self.capture.causal_deadline = timing_inputs.time.monotonic()+100
                def response(paths):
                    raw = b'2026-11-25T01:48:01Z stdout F Start the application\n'
                    document = self.response(paths, raw*2 if fault == 'duplicate' else raw)
                    if fault == 'boot':
                        document['boot_id'] = 'other'
                    return document
                if fault == 'rotation':
                    self.capture.causal_prefixes['uid-0'] = (1, 99, b'')
                if fault == 'deadline':
                    self.capture.causal_deadline = 0
                with patch.object(self.capture, 'command', side_effect=self.reader(response)):
                    self.capture.observe_starts(self.records(1))
                self.assertTrue(self.window.closed)
                self.assertTrue(self.capture.causal_errors)
                self.assertFalse(self.capture.errors)

    def test_clock_start_failure_finalizes_window_and_remains_separate(self):
        self.capture.nodes = {1: {}, 2: {}}
        self.window.start = lambda: (_ for _ in ()).throw(TimeoutError('known deadline'))
        with patch.object(timing_inputs.clock, 'Window', return_value=self.window) as create:
            self.capture.start_window()
        self.assertEqual(create.call_args.kwargs['sample_interval'], .015)
        self.assertEqual(create.call_args.kwargs['initial_sampling'], (.003, 10))
        self.assertTrue(self.window.closed)
        self.assertEqual(self.capture.causal_errors[0]['stage'], 'clock.start')
        self.assertFalse(self.capture.errors)

    def test_transport_timeout_closes_window_with_explicit_incomplete_hold(self):
        with patch.object(self.capture, 'command', side_effect=TimeoutError('capture deadline')):
            self.capture.observe_starts(self.records(1))
        self.assertTrue(self.window.closed)
        self.assertEqual(self.capture.causal_errors[0]['type'], 'TimeoutError')
        self.assertFalse(self.capture.errors)

    def test_deadline_with_no_bound_records_and_global_batch_cap_close_before_effects(self):
        for deadline in (True, False):
            with self.subTest(deadline=deadline):
                self.window.closed = False
                self.capture.causal_deadline = 0 if deadline else timing_inputs.time.monotonic()+100
                self.capture.causal_batches = 64
                with patch.object(self.capture, 'command') as command:
                    self.capture.observe_starts([] if deadline else self.records(1))
                command.assert_not_called()
                self.assertTrue(self.window.closed)
                self.assertTrue(self.capture.causal_errors)

    def test_final_clock_failure_keeps_raw_source_completeness_independent(self):
        self.capture.resources.started, self.capture.resources.next_due = True, 0
        self.window.observers = [SimpleNamespace(snapshot=lambda: {
            'remote_exit': 'unverified_until_owned_guest_teardown', 'errors': ['watch expired']})]
        self.capture.streams = dict.fromkeys((*timing_inputs.COMPONENTS, 'kubelet'), {})
        self.run.artifacts.update({f'measured-uid-{i}.application.cri': 'unused'
                                   for i in range(100)})
        with (patch.object(self.capture, 'ready_nodes'), patch.object(self.capture, 'component'),
              patch.object(self.capture, 'collect_component_log'),
              patch.object(self.capture, 'collect_kubelet')):
            self.capture.finish()
        native = json.loads((self.run.directory/'benchmark/timing-inputs.json').read_bytes())
        causal = json.loads((self.run.directory/'benchmark/causal-inputs.json').read_bytes())
        self.assertTrue(native['raw_complete'])
        self.assertEqual(native['errors'], [])
        self.assertTrue(native['causal_errors'])
        self.assertFalse(causal['complete'])
        self.assertFalse(causal['clock_qualified'])
        resources = json.loads((self.run.directory/'benchmark/resource-inputs.json').read_bytes())
        self.assertEqual(resources['final_relation'], 'not_requested')
        self.assertFalse(resources['complete'])
        count = len(self.capture.causal_errors)
        self.capture.finish_window()
        self.assertEqual(len(self.capture.causal_errors), count)

    def test_resource_polling_and_clock_lifetime_continue_after_causal_shutdown(self):
        resources = self.capture.resources
        resources.started = True
        self.capture.causal_starts = dict.fromkeys(range(100))
        with patch.object(resources, 'acquire') as acquire:
            self.capture.finish_window()
            self.assertTrue(self.window.closed)
            self.assertFalse(resources.stopped)
            self.assertFalse(resources.clock_finished)
            acquire.assert_not_called()
            self.capture.resource_due()
        acquire.assert_called_once_with('measured_boundary')
        self.assertEqual(resources.starts_observed, 100)

    def test_native_batch_rejects_unbounded_count_before_filesystem_reads(self):
        # Execute the exact fixed helper with a supplied stream, never a subprocess.
        with patch('sys.stdin', io.StringIO(json.dumps({'paths': ['x']*17}))):
            with self.assertRaises(AssertionError):
                exec(timing_inputs.START_LOG_BATCH, {})  # pylint: disable=exec-used

    def test_native_batch_preserves_exact_regular_file_bytes_and_reports_size_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            local = Path(temporary)/'0.log'
            path = '/var/log/pods/default_pod_uid/empty/0.log'
            native_open = os.open
            for raw in (b'2026-11-25T01:48:01Z stdout F Start the application\n', b'x'*65537):
                local.write_bytes(raw)
                output = io.StringIO()
                with (patch('sys.stdin', io.StringIO(json.dumps({'paths': [path]}))),
                      patch('os.open', side_effect=lambda _path, flags: native_open(local, flags)),
                      patch('os.listdir', return_value=['0.log']),
                      patch('os.path.realpath', side_effect=lambda value: value),
                      contextlib.redirect_stdout(output)):
                    exec(timing_inputs.START_LOG_BATCH, {})  # pylint: disable=exec-used
                record = json.loads(output.getvalue())['logs'][0]
                if len(raw) > 65536:
                    self.assertEqual(record['error_type'], 'AssertionError')
                else:
                    self.assertEqual(base64.b64decode(record['data']), raw)
                    self.assertEqual(record['sha256'], analysis.sha(raw))
