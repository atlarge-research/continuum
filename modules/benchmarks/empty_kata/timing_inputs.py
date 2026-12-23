"""Bounded raw R04 sources; neither fourteen-phase semantics nor clocks are qualified."""

# Reuse the concrete R03 source-custody implementation, never its workload or analyzer.
# pylint: disable=protected-access

import base64
import re
from subprocess import TimeoutExpired
import threading
import time
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.execution import CaptureFailure
from modules.benchmarks.empty import runtime as r03, trace
from modules.benchmarks.empty import clock
from modules.software.kubecontrol.node_artifact import read_node_manifest
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.benchmarks import analysis
from modules.benchmarks.empty.analysis import parse_event

COMPONENTS = ('apiserver', 'controller-manager', 'scheduler')
LEGACY_CODES = ('0400', '0401', '0200', '0028', '0277', '0202', '0124', '0204',
                '0500', '0504', '0505', '0514', '0517')
R04_PATCH_SHA256 = 'bc36a71cd539ce07e1e6622d1d4e78c1427940355c35d6c49c1ce591594b2bc1'
R04_SOURCE_COMMIT = '1b4ffff113e941f5197a7161b86e04f85ce40795'
RESOURCE_COMPONENTS = ('kube-apiserver', 'kube-controller-manager', 'kube-scheduler', 'etcd')
RESOURCE_OS = r'''
import json,os,subprocess
def read(path):
 with open(path,'rb') as stream: raw=stream.read(65537)
 assert 0<len(raw)<=65536
 return raw.decode('ascii')
out={}
try:
 boot=read('/proc/sys/kernel/random/boot_id').strip();out['boot_id']=boot
 out['stat']=read('/proc/stat');out['meminfo']=read('/proc/meminfo')
 out['clock_ticks_per_second']=os.sysconf('SC_CLK_TCK')
 result=subprocess.run(['/usr/bin/env','LC_ALL=C','/usr/bin/free','--bytes'],
  stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=1,check=False)
 out['free']=result.stdout.decode('ascii');out['free_stderr']=result.stderr.decode('ascii')
 out['free_returncode']=result.returncode
 assert result.returncode==0 and not result.stderr and 0<len(result.stdout)<=65536
 out['boot_id_after']=read('/proc/sys/kernel/random/boot_id').strip()
 assert out['boot_id_after']==boot
except Exception as error:out['error_type']=type(error).__name__
print(json.dumps(out,sort_keys=True))
'''


RESOURCE_KINDS = ('KataR04RawResourceInputs', 'KataR04RawResourceInputsV2')
RAW_CLOCK = 'CLOCK_MONOTONIC_RAW'
RESOURCE_CLOCK_ROLE = 'resource-clock-window.json'
RESOURCE_CLOCK_KIND = 'KataR04ResourceClockWindow'
RESOURCE_CLOCK_EXTENDED_KIND = 'KataR04ResourceClockWindowV2'
RESOURCE_CLOCK_CUTOFF_KIND = 'KataR04ResourceClockWindowV3'
RESOURCE_SETTLE_SECONDS = 45
RESOURCE_TIMEOUT_LIMIT = 2
RESOURCE_STREAM_LIMIT = 256*1024
RESOURCE_READ_LIMIT = 4*1024*1024
RESOURCE_TIMEOUT_KIND = 'KataR04ResourceCommandTimeout'
RESOURCE_CLOCK_SECONDS = 900
RESOURCE_SAMPLE_SECONDS = 45
RESOURCE_CUTOFF_NS = 200 * 10**9
RESOURCE_CLOCK_DEADLINE = 'R04 resource clock deadline reached'
OS_READS = ('stat', 'meminfo', 'free')
RESOURCE_OS_CLOCKED = r'''
import json,os,subprocess,time
def read(path):
 with open(path,'rb') as stream: raw=stream.read(65537)
 assert 0<len(raw)<=65536
 return raw.decode('ascii')
def raw():
 return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
def timed(key,reader):
 lower=raw(); before=time.time_ns()
 value=reader()
 after=time.time_ns(); upper=raw()
 out['read_brackets'][key]=[lower,before,after,upper]
 return value
out={'read_brackets':{}}
try:
 boot=read('/proc/sys/kernel/random/boot_id').strip();out['boot_id']=boot
 out['stat']=timed('stat',lambda:read('/proc/stat'))
 out['meminfo']=timed('meminfo',lambda:read('/proc/meminfo'))
 out['clock_ticks_per_second']=os.sysconf('SC_CLK_TCK')
 result=timed('free',lambda:subprocess.run(['/usr/bin/env','LC_ALL=C','/usr/bin/free','--bytes'],
  stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=1,check=False))
 out['free']=result.stdout.decode('ascii');out['free_stderr']=result.stderr.decode('ascii')
 out['free_returncode']=result.returncode
 assert result.returncode==0 and not result.stderr and 0<len(result.stdout)<=65536
 out['boot_id_after']=read('/proc/sys/kernel/random/boot_id').strip()
 assert out['boot_id_after']==boot
except Exception as error:out['error_type']=type(error).__name__
print(json.dumps(out,sort_keys=True))
'''


def _owner_raw_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def full_population(pods):
    """Count the initial Job's full observed Running-or-Succeeded set."""
    return len(pods) == 100 and all(
        row.get('status', {}).get('phase') in ('Running', 'Succeeded') for row in pods)


class Resources:  # pylint: disable=too-many-instance-attributes
    """Finite raw resource reads at serial hundred-Pod workload boundaries."""

    def __init__(self, driver, *, clocked=True):
        self.driver = driver
        self.clocked = clocked
        self.command_count = 8 if clocked else 7
        self.owner_now = _owner_raw_ns if clocked else time.monotonic_ns
        self.owner_boot_id = None
        self.clock_window = None
        self.clock_deadline = None
        self.clock_finished = False
        self.clock_errors = []
        self.recovered_timeouts = 0
        self.clock_expired = threading.Event()
        self.clock_timer = None
        self.os_ends = {}
        self.started = self.stopped = False
        self.identities = None
        self.samples, self.errors, self.sources = [], [], {}
        self.next_due = None
        self.read_bytes = 0
        self.commands = []
        self.stop_reason = None
        self.starts_observed = 0
        self.final_relation = 'not_requested'
        self.cutoff = {'population': None, 'job_recheck': None, 'holds': []}

    def command(self, arguments, *, guest=None):
        """Keep original scoped receipts, with no duplicate raw artifact aliases."""
        serial, raw = self.driver.serial, None
        timeout = False
        guest = guest or self.driver.controller
        before = self.owner_now() if self.clocked else None
        try:
            raw = self.driver.command(guest, arguments, timeout=3)
        except CaptureFailure as failure:
            timeout = (self.clocked
                       and isinstance(failure.__cause__, (TimeoutError, TimeoutExpired))
                       and max(len(failure.stdout), len(failure.stderr)) <= RESOURCE_STREAM_LIMIT)
            raise
        finally:
            self.record_command(serial, before, raw is not None)
            if timeout and self.driver.serial > serial and self.read_bytes <= RESOURCE_READ_LIMIT:
                binding = self.commands[-1]
                if ('owner_raw_after_ns' in binding
                        and set(binding['streams']) == {'stdout', 'stderr'}):
                    role = binding['receipt']+'.timeout.json'
                    receipt = {'kind': RESOURCE_TIMEOUT_KIND, 'receipt': binding['receipt'],
                               'vm_id': guest.vm_id, 'argv': list(arguments)}
                    self.driver.save(role, canonical_json(receipt))
                    binding['timeout'] = self.driver.artifacts[role]
        trace.require(len(raw) <= RESOURCE_STREAM_LIMIT and self.read_bytes <= RESOURCE_READ_LIMIT,
                      'R04 resource read budget exceeded')
        return analysis.decode(raw)

    def record_command(self, serial, before, succeeded):
        """Keep native streams even when the owner clock cannot close their bracket."""
        if self.driver.serial == serial:
            return
        prefix = f'command-{self.driver.serial:04d}'
        binding = {'receipt': prefix, 'streams': {
            suffix: self.driver.artifacts[prefix+'.'+suffix]
            for suffix in ('stdout', 'stderr') if prefix+'.'+suffix in self.driver.artifacts}}
        self.commands.append(binding)
        if 'stdout' in binding['streams']:
            self.read_bytes += (self.driver.directory/binding['streams']['stdout']).stat().st_size
        if self.clocked:
            binding['owner_raw_before_ns'] = before
            try:
                binding['owner_raw_after_ns'] = self.owner_now()
            except OSError:
                if succeeded:
                    raise

    def kube(self, *arguments):
        """Fresh controller API reads bypass the timing component listing cache."""
        return self.command(('/usr/bin/kubectl', '--namespace=default',
            '--request-timeout=2s', *arguments))

    def identity(self):
        """Bind both current Node boots and four exact singleton control-plane Pods."""
        nodes = self.kube('get', 'nodes', '-o', 'json')['items']
        trace.require(len(nodes) == 2, 'R04 resource Node count differs')
        selected_nodes = {}
        for guest in (self.driver.controller, self.driver.worker):
            name = r03.shared._hostname(guest)
            node, = (row for row in nodes if row['metadata']['name'] == name)
            identity = {'node_uid': node['metadata']['uid'],
                        'boot_id': node['status']['nodeInfo']['bootID']}
            trace.require(identity == self.driver.node_identities[guest.vm_id]
                and any(row['type'] == 'Ready' and row['status'] == 'True'
                        for row in node['status']['conditions']), 'R04 resource Node changed')
            selected_nodes[name] = identity
        pods = self.kube('get', 'pods', '--namespace=kube-system', '-o', 'json')['items']
        selected_pods = {}
        for component in RESOURCE_COMPONENTS:
            pod, = (row for row in pods if row['metadata'].get('labels', {}).get('component')
                    == component)
            metadata, spec, status = pod['metadata'], pod['spec'], pod['status']
            container, = status['containerStatuses']
            declared, = spec['containers']
            trace.require(metadata['namespace'] == 'kube-system' and metadata['uid']
                and not metadata.get('deletionTimestamp') and status['phase'] == 'Running'
                and spec['nodeName'] == r03.shared._hostname(self.driver.controller)
                and container['name'] == declared['name'] and container['ready'] is True
                and container['restartCount'] == 0 and 'running' in container['state']
                and re.fullmatch(r'containerd://[0-9a-f]{64}', container['containerID']),
                'R04 resource component not live/initial')
            selected_pods[metadata['name']] = {'pod_uid': metadata['uid'],
                'component': component, 'container_id': container['containerID'],
                'container_name': container['name'], 'image': declared['image'],
                'node_name': spec['nodeName']}
        trace.require(len(selected_pods) == 4
            and len({row['pod_uid'] for row in selected_pods.values()}) == 4
            and len({row['container_id'] for row in selected_pods.values()}) == 4,
            'R04 resource component identity reused')
        identity = {'nodes': selected_nodes, 'pods': selected_pods}
        trace.require(self.identities in (None, identity), 'R04 resource identity changed')
        self.identities = identity
        return identity

    def metrics(self, document, kind, sample):
        """Validate each selected producer independently, retaining missing/stale scrapes."""
        trace.require(isinstance(document['items'], list), 'R04 Metrics items must be a list')
        selected = {}
        for row in document['items']:
            name = row['metadata']['name']
            trace.require(name not in selected, 'R04 duplicate resource Metrics name')
            selected[name] = row
        expected = self.identities[kind]
        for name, identity in expected.items():
            source = kind+'/'+name
            if name not in selected:
                sample['missing'].append(source)
                continue
            record = selected[name]
            if kind == 'pods':
                trace.require(record['metadata']['namespace'] == 'kube-system'
                    and record['metadata'].get('uid', identity['pod_uid']) == identity['pod_uid'],
                    'R04 resource Pod Metrics UID differs')
                container, = record['containers']
                trace.require(container['name'] == identity['container_name'],
                              'R04 resource Metrics container differs')
                usages = [container['usage']]
            else:
                trace.require(record['metadata'].get('uid', identity['node_uid'])
                              == identity['node_uid'], 'R04 resource Node Metrics UID differs')
                usages = [record['usage']]
            for usage in usages:
                trace.require(set(usage) == {'cpu', 'memory'} and re.fullmatch(
                    r'[0-9]+(?:\.[0-9]+)?(?:n|u|m)?', usage['cpu']) and re.fullmatch(
                    r'[0-9]+(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti|K|M|G|T)?', usage['memory']),
                    'R04 resource Metrics quantity differs')
            stamp = analysis.timestamp(record['timestamp'])
            trace.require(isinstance(record['window'], str)
                and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:ns|us|ms|s|m|h)', record['window']),
                'R04 resource Metrics window missing')
            producer = {**record, 'metadata': {key: value for key, value in
                record['metadata'].items() if key != 'creationTimestamp'}}
            previous = self.sources.get(source)
            trace.require(previous is None or stamp >= previous['timestamp_ns'],
                          'R04 resource Metrics regressed')
            trace.require(previous is None or stamp != previous['timestamp_ns']
                or producer == previous['producer'], 'R04 conflicting resource scrape identity')
            advancing = previous is None or stamp > previous['timestamp_ns']
            self.sources[source] = {'timestamp_ns': stamp, 'producer': producer,
                'distinct': (previous['distinct'] if previous else 0)+int(advancing)}
            sample['sources'][source] = {'timestamp_ns': stamp, 'timestamp': record['timestamp'],
                'window': record['window'], 'usage': usages[0], 'advancing': advancing}

    def read_os(self, guest):
        """Bind original OS values and local read brackets to this guest boot."""
        script = RESOURCE_OS_CLOCKED if self.clocked else RESOURCE_OS
        os_record = self.command(('/usr/bin/python3', '-I', '-B', '-c', script), guest=guest)
        trace.require('error_type' not in os_record, 'R04 guest resource OS read failed')
        trace.require(analysis.integer(os_record['free_returncode']) == 0
                      and os_record['free_stderr'] == '', 'R04 guest free read failed')
        trace.require(os_record['boot_id'] == os_record['boot_id_after']
            == self.identities['nodes'][r03.shared._hostname(guest)]['boot_id'],
            'R04 guest resource OS boot changed')
        ticks = analysis.integer(os_record['clock_ticks_per_second'])
        trace.require(ticks > 0, 'R04 resource CPU counter unit missing')
        cpu, = re.findall(r'^cpu\s+([0-9 ]+)$', os_record['stat'], re.MULTILINE)
        trace.require(len(cpu.split()) >= 8, 'R04 incomplete /proc/stat CPU read')
        for key in ('MemTotal', 'MemFree', 'MemAvailable'):
            trace.require(len(re.findall(r'^'+key+r':\s+[0-9]+ kB$', os_record['meminfo'],
                                         re.MULTILINE)) == 1, 'R04 incomplete meminfo')
        memory, = re.findall(r'^Mem:\s+([0-9 ]+)$', os_record['free'], re.MULTILINE)
        trace.require(len(memory.split()) == 6, 'R04 incomplete free byte output')
        units = {'stat': 'USER_HZ counters', 'clock_ticks_per_second': ticks,
            'free': 'bytes', 'meminfo': 'native kB'}
        values = {'cpu_ticks': [int(value) for value in cpu.split()],
                  'free_mem_row_bytes': [int(value) for value in memory.split()]}
        if self.clocked:
            brackets = os_record['read_brackets']
            trace.require(set(brackets) == set(OS_READS), 'R04 guest OS reads differ')
            raw_end, wall_end = self.os_ends.get(guest.vm_id, (0, 0))
            for key in OS_READS:
                bracket = brackets[key]
                raw_before, wall_before, wall_after, raw_after = map(analysis.integer, bracket)
                trace.require(0 < raw_before <= raw_after and raw_end <= raw_before
                    and 0 < wall_before <= wall_after and wall_end <= wall_before,
                    'R04 guest OS read bracket differs')
                raw_end, wall_end = raw_after, wall_after
            self.os_ends[guest.vm_id] = raw_end, wall_end
            values.update(boot_id=os_record['boot_id'], read_brackets=brackets)
        return units, values

    def read_sample(self, sample):
        """Read and validate one complete identity-bracketed resource sample."""
        sample['identities'] = self.identity()
        self.metrics(self.kube('get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes'),
                     'nodes', sample)
        self.metrics(self.kube('get', '--raw',
            '/apis/metrics.k8s.io/v1beta1/namespaces/kube-system/pods'), 'pods', sample)
        units, values = self.read_os(self.driver.controller)
        sample['os_units'] = units
        observations = {'controller_os': values}
        if self.clocked:
            worker_units, observations['worker_os'] = self.read_os(self.driver.worker)
            sample['worker_os_units'] = worker_units
        self.identity()
        return observations

    def start_clock_window(self):
        """Sample faster around the baseline before causal clock coverage begins."""
        self.clock_deadline = time.monotonic()+RESOURCE_CLOCK_SECONDS
        try:
            guests = []
            for guest in (self.driver.controller, self.driver.worker):
                identity = self.driver.node_identities[guest.vm_id]
                guests.append((guest, {'metadata': {'uid': identity['node_uid']},
                    'status': {'nodeInfo': {'bootID': identity['boot_id']}}}))
            self.clock_window = clock.Window(self.driver.deployment, guests,
                self.driver.directory.name,
                lambda name, raw: self.driver.save('resource-'+name, raw),
                sample_interval=.1, initial_sampling=(.020, 90), resource=True)
            self.clock_window.start()
            delay = max(0, self.clock_deadline-time.monotonic())
            self.clock_timer = threading.Timer(delay, self.expire_clock_window,
                                               args=(self.clock_window,))
            self.clock_timer.daemon = True
            self.clock_timer.start()
            return RESOURCE_SETTLE_SECONDS
        except Exception as error:
            self.clock_errors.append('clock.start: '+str(error)[:512])
            self.finish_clock_window()
            self.clock_deadline = None
            return 10

    def expire_clock_window(self, window):
        """Request both stops even while the workload owner is blocked in native I/O."""
        self.clock_expired.set()
        window.request_stop()

    def finish_clock_window(self, *, completion=None):
        """Finalize the optional resource window independently of causal timing."""
        if self.clock_deadline is None or self.clock_finished:
            return
        self.clock_finished = True
        try:
            if self.clock_timer is not None:
                self.clock_timer.cancel()
                if self.clock_timer.ident is not None:
                    self.clock_timer.join(timeout=1)
        except RuntimeError as error:
            self.clock_errors.append('clock.timer: '+str(error)[:512])
        finally:
            self._finish_clock_observers(completion)

    def _finish_clock_observers(self, completion):
        """Retire observers and retain their receipts even if the timer was interrupted."""
        if self.clock_expired.is_set():
            self.clock_errors.append(RESOURCE_CLOCK_DEADLINE)
        if self.clock_window is not None:
            try:
                self.clock_window.finish()
            except Exception as error:
                self.clock_errors.append('clock.finish: '+str(error)[:512])
        files = self.clock_window.files if self.clock_window is not None else {}
        try:
            self.driver.save(RESOURCE_CLOCK_ROLE, canonical_json({
                'kind': RESOURCE_CLOCK_CUTOFF_KIND, 'errors': self.clock_errors,
                'completion': completion, 'cutoff': self.cutoff,
                'clock_files': {key: {**pin, 'path': 'benchmark/resource-'+pin['path']}
                                for key, pin in files.items()}}))
        except Exception as error:
            self.clock_errors.append('clock.receipt: '+str(error)[:512])

    def clock_within_deadline(self):
        """Leave a fixed shutdown reserve within the existing observer lifetime."""
        if self.clock_deadline is None or (not self.clock_expired.is_set()
                                           and time.monotonic() < self.clock_deadline):
            return True
        if not self.clock_finished:
            if not self.clock_expired.is_set():
                self.expire_clock_window(self.clock_window)
            self.finish_clock_window()
        return False

    def acquisition_failed(self, error, sample=None):
        """Retain the first sample failure and hold subsequent resource reads."""
        failure = {'type': type(error).__name__, 'detail': str(error)[:512]}
        if sample is not None:
            sample.setdefault('error', failure)
        self.errors.append(failure)
        self.stopped, self.stop_reason = True, 'resource_capture_failed'

    def acquire(self, relation, deadline=None):
        """Sample within the phase fences; a proved transport timeout can leave a gap."""
        if len(self.samples) >= 32:
            self.stopped, self.stop_reason = True, 'fixed_sample_cap'
            return
        before = time.monotonic()
        self.next_due = before+(RESOURCE_SAMPLE_SECONDS if self.clocked else 5)
        sample = {'relation': relation, 'commands': [], 'missing': [],
                  'sources': {}, 'authenticated_starts_observed': self.starts_observed,
                  'job_uid': self.driver.current.get('uid') if self.driver.current
                      and relation != 'baseline_before_timing_begin' else None}
        previous, start = self.driver.phase_deadline, len(self.commands)
        snapshot = self.observation_state()
        previous_errors = len(self.errors)
        if self.clocked:
            sample['owner_clock'] = RAW_CLOCK
        self.driver.phase_deadline = min(previous or float('inf'), deadline or float('inf'),
                                         self.clock_deadline or float('inf'),
                                         before+(5 if self.clocked else 3))
        try:
            sample.update(owner_before_ns=self.owner_now(), owner_wall_before_ns=time.time_ns())
            trace.require(self.driver.serial+self.command_count <= 4096-512,
                          'R04 resource capture leaves native command reserve')
            self.read_sample(sample)
        except Exception as error:
            self.acquisition_failed(error, sample)
        finally:
            self.driver.phase_deadline = previous
            try:
                sample.update(owner_after_ns=self.owner_now(), owner_wall_after_ns=time.time_ns())
            except Exception as error:
                self.acquisition_failed(error, sample)
            sample['commands'] = self.commands[start:]
            verified_baseline = self.samples and 'error' not in self.samples[0]
            confirmed_timeout = (len(self.errors) == previous_errors+1
                                 and 'owner_after_ns' in sample and sample['commands']
                                 and 'timeout' in sample['commands'][-1])
            if (relation == 'measured_boundary' and verified_baseline and confirmed_timeout
                    and self.recovered_timeouts < RESOURCE_TIMEOUT_LIMIT):
                self.restore_observations(snapshot)
                self.recovered_timeouts += 1
                sample['resume_after_timeout'] = True
                self.stopped, self.stop_reason = False, None
            self.samples.append(sample)

    def observation_state(self):
        """Snapshot accepted producer and OS progress before any new reads."""
        return self.identities, self.sources.copy(), self.os_ends.copy()

    def restore_observations(self, snapshot):
        """Discard incomplete observations while retaining command receipts and byte charges."""
        self.identities, self.sources, self.os_ends = snapshot

    def begin(self):
        """Baseline after warmup settling, before the measured timing preflight."""
        self.started = True
        if self.clocked:
            try:
                self.owner_boot_id = clock.owner_boot()
                trace.require(self.owner_boot_id, 'R04 resource owner boot missing')
            except (OSError, ValueError) as error:
                self.acquisition_failed(error)
                return
        if self.clock_within_deadline():
            self.acquire('baseline_before_timing_begin')

    def due(self, *, deadline=None):
        """Poll at existing boundaries; missed deadlines never generate catch-up reads."""
        if not self.started or self.stopped or not self.clock_within_deadline():
            return
        if self.next_due is None or time.monotonic() >= self.next_due:
            if deadline is None:
                self.acquire('measured_boundary')
            elif time.monotonic() < deadline:
                self.acquire('measured_boundary', deadline)

    def read_population(self):
        """Retain the exact first full Pod-list read without adding an API call."""
        if self.cutoff['population'] or self.cutoff['holds']:
            return self.driver.pods()
        try:
            before = self.owner_now()
        except (OSError, ValueError):
            self.cutoff['holds'].append('R04 first population owner clock unavailable')
            return self.driver.pods()
        pods = self.driver.pods()
        if full_population(pods):
            try:
                after = self.owner_now()
                trace.require(0 < before <= after, 'R04 first population owner fence differs')
                self.cutoff['population'] = {
                    'command': f'command-{self.driver.serial:04d}',
                    'job_uid': self.driver.current['uid'],
                    'owner_before_ns': before, 'owner_after_ns': after}
            except (OSError, ValueError) as error:
                self.cutoff['holds'].append(str(error)[:512])
        return pods

    def _sample_cutoff(self, job, target):
        """Acquire at most one right-edge sample after success and before owned cleanup."""
        if any('error' not in row and row['owner_before_ns'] >= target for row in self.samples):
            return
        available = (self.started and not self.stopped and not self.clock_finished
                     and self.clock_deadline is not None)
        budget = (len(self.samples) < 32 and self.read_bytes < RESOURCE_READ_LIMIT
                  and self.driver.serial+self.command_count+1 <= 4096-512)
        if not available or not budget:
            self.cutoff['holds'].append('R04 cutoff sample budget unavailable')
            return
        deadline = min(self.driver.phase_deadline or float('inf'), self.clock_deadline)
        while True:
            remaining = max(0, target-self.owner_now())/10**9
            if time.monotonic()+remaining+10 > deadline or not self.clock_within_deadline():
                self.cutoff['holds'].append('R04 cutoff sample exceeds acquisition deadline')
                return
            if remaining == 0:
                break
            time.sleep(min(remaining, 1))
        previous = self.driver.phase_deadline
        self.driver.phase_deadline = min(deadline, time.monotonic()+5)
        try:
            retained = self.driver.get_job()
            trace.require(retained is not None
                          and retained['metadata']['uid'] == job['metadata']['uid']
                          and retained.get('status', {}).get('succeeded') == 100,
                          'R04 cutoff Job identity or completion differs')
            self.cutoff['job_recheck'] = {
                'command': f'command-{self.driver.serial:04d}', 'owner_ns': self.owner_now()}
        finally:
            self.driver.phase_deadline = previous
        self.acquire('measured_boundary')

    def complete(self, job, serial):
        """Record the final owned Job read and close this optional clock window."""
        completion = None
        try:
            completion = {'job_uid': job['metadata']['uid'],
                          'command': f'command-{serial:04d}',
                          'owner_ns': self.owner_now()}
            before = len(self.samples)
            population = self.cutoff['population']
            if population is None:
                self.due()
            else:
                self._sample_cutoff(job, population['owner_after_ns'] + RESOURCE_CUTOFF_NS)
            if not self.stopped:
                self.stopped, self.stop_reason = True, 'measured_completed'
            if len(self.samples) > before and 'error' not in self.samples[-1]:
                self.final_relation = ('historical_cutoff_sample' if self.cutoff['job_recheck']
                                       else 'measured_completion_sample')
            else:
                self.final_relation = 'no_additional_completion_sample'
        except Exception as error:
            self.acquisition_failed(error)
        finally:
            self.finish_clock_window(completion=completion)

    def finish(self):
        """Retain partial/gapped sources without deriving CPU or aligned CSVs."""
        self.finish_clock_window()
        if not self.started:
            return
        if self.clocked:
            try:
                trace.require(self.owner_boot_id == clock.owner_boot(),
                              'R04 resource owner boot changed')
            except (OSError, ValueError) as error:
                self.errors.append({'type': type(error).__name__, 'detail': str(error)[:512]})
        sources = self.sources
        expected = ([kind+'/'+name for kind in ('nodes', 'pods')
                     for name in self.identities[kind]] if self.identities else [])
        holds = [source+': fewer than two distinct advancing scrapes' for source in expected
                 if sources.get(source, {}).get('distinct', 0) < 2]
        if any(sample['missing'] for sample in self.samples):
            holds.append('Missing selected Metrics observations; see per-sample gaps')
        if self.stop_reason == 'fixed_sample_cap':
            holds.append('Fixed resource sample cap exhausted')
        complete = (not self.errors and self.identities is not None and len(sources) == 6
                    and not holds)
        try:
            self.driver.save('resource-inputs.json', canonical_json({
                'kind': RESOURCE_KINDS[self.clocked], 'complete': complete,
                **({'owner_clock': RAW_CLOCK} if self.clocked else {}),
                'samples': self.samples, 'identities': self.identities, 'errors': self.errors,
                'holds': holds,
                'advancing_scrapes': {key: row['distinct'] for key, row in sources.items()},
                'stop_reason': self.stop_reason, 'max_samples': 32,
                'minimum_spacing_seconds': RESOURCE_SAMPLE_SECONDS if self.clocked else 5,
                'final_relation': self.final_relation,
                'read_bytes': self.read_bytes, 'read_cap_bytes': 4*1024*1024,
                'owner_boot_id': self.owner_boot_id if self.clocked else clock.owner_boot(),
                'continuous_coverage': False,
                'cpu_estimator': 'raw /proc/stat counters; legacy used top -bn1',
                'cpu_delta_derived': False, 'first_cpu_delta': None,
                'counter_policy': 'No deltas derived; later calculations must distinguish '
                    'iowait and avoid counting guest/guest_nice twice with user/nice',
                'clock_qualified': False, 'csv_families_qualified': False,
                'scientific_qualified': False,
                'limit': 'Boundary sampling may have gaps; scrape windows may precede capture; '
                         'name-selected Metrics associated with bracketed current API UIDs only'}))
        except Exception as error:
            self.errors.append({'type': type(error).__name__, 'detail': str(error)[:512]})

# The existing one-file observer remains byte-stable. This fixed batch uses the
# same regular-file/rotation checks, with tighter per-file and aggregate bounds.
START_LOG_BATCH = r'''
import base64,hashlib,json,os,pathlib,stat,sys
q=json.load(sys.stdin)
assert set(q)=={'paths'} and type(q['paths']) is list and 1<=len(q['paths'])<=16
assert len(set(q['paths']))==len(q['paths'])
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
out={'boot_id':boot,'logs':[]};remaining=1024*1024
for path in q['paths']:
 row={'path':path};out['logs'].append(row)
 try:
  assert type(path)is str and len(path)<=2048
  assert path.startswith('/var/log/pods/') and path.endswith('/empty/0.log')
  assert str(pathlib.PurePosixPath(path))==path and '..' not in path.split('/')
  assert os.path.realpath(path)==path
  assert sorted(os.listdir(os.path.dirname(path)))==['0.log'],'rotated log window'
  fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
  with os.fdopen(fd,'rb') as stream:
   before=os.fstat(stream.fileno())
   assert stat.S_ISREG(before.st_mode) and 0<=before.st_size<=min(65536,remaining)
   raw=stream.read(before.st_size);after=os.fstat(stream.fileno())
   assert len(raw)==before.st_size and after.st_size>=before.st_size
   assert (before.st_dev,before.st_ino)==(after.st_dev,after.st_ino)
  remaining-=len(raw)
  row.update(device=before.st_dev,inode=before.st_ino,bytes=len(raw),
   sha256=hashlib.sha256(raw).hexdigest(),data=base64.b64encode(raw).decode())
  assert sorted(os.listdir(os.path.dirname(path)))==['0.log'],'rotated log window'
 except FileNotFoundError:row['missing']=True
 except BaseException as error:row['error_type']=type(error).__name__
assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot
print(json.dumps(out,sort_keys=True))
'''


def successor_source(artifact):
    """Recognize only the reviewed successor of the authenticated R03 node source."""
    return (artifact is not None and artifact.source.get('patch_sha256') == R04_PATCH_SHA256
            and artifact.source.get('commit') == R04_SOURCE_COMMIT)


def accept_create_stderr(stderr, stdout, request):
    """Accept the exact successor producer for one successful measured atomic Job create."""
    # Strict JSON numeric fields exclude booleans and floating timestamps/identities.
    # pylint: disable=unidiomatic-typecheck,too-many-locals
    if (not isinstance(stderr, bytes) or not stderr.endswith(b'\n') or b'\r' in stderr
            or len(stderr) > 3*analysis.LINE_CAP or len(stdout) > trace.RAW_CAP):
        return False
    lines = stderr.splitlines(keepends=True)
    if (len(lines) != 3 or any(len(line) > analysis.LINE_CAP for line in lines)
            or not accept_kubectl_trace_stderr(lines[0]+lines[2])):
        return False
    middle = re.fullmatch(
        rb'I(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]) '
        rb'(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6}'
        rb' +([1-9][0-9]*) continuum_r04\.go:46\] '
        rb'\[CONTINUUM-R04-CORRELATED-v1\] (\{[^\n]+\})\n', lines[1])
    if middle is None:
        return False
    try:
        record, response = analysis.decode(middle[2]), analysis.decode(stdout)
        if (type(record) is not dict or set(record) != {
                'schema_version', 'event', 'phase', 'wall_ns', 'component', 'pid',
                'local_event_id', 'namespace', 'job_name', 'job_uid', 'resource_version'}
                or type(response) is not dict or response.get('apiVersion') != 'batch/v1'
                or response.get('kind') != 'Job'):
            return False
        metadata = response['metadata']
        expected = request['metadata']
        first = re.search(rb' +([1-9][0-9]*) kubectl\.go:32\] %!s\(int64=([0-9]+)\)', lines[0])
        last = re.search(rb'int64=([0-9]+)', lines[2])
        return (type(metadata) is dict
                and all(type(record[key]) is int for key in (
                    'schema_version', 'pid', 'local_event_id', 'wall_ns'))
                and record['schema_version'] == record['local_event_id'] == 1
                and record['event'] == '0401' and record['phase'] == 'pre_create'
                and record['component'] == 'kubectl'
                and record['pid'] == int(middle[1]) == int(first[1])
                and int(first[2]) <= record['wall_ns'] <= int(last[1])
                and record['namespace'] == metadata['namespace'] == expected['namespace']
                == 'default'
                and record['job_name'] == metadata['name'] == expected['name']
                and metadata.get('labels') == expected['labels']
                and type(record['job_uid']) is str
                and record['job_uid'] == metadata['uid'] == str(UUID(metadata['uid']))
                and type(record['resource_version']) is str
                and re.fullmatch('[1-9][0-9]*', record['resource_version']) is not None
                and record['resource_version'] == metadata['resourceVersion'])
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return False


class Capture(r03._Run):
    """Adapt existing current-source readers to the Kata driver's command and artifact custody."""

    # Existing source/image/transport operands are supplied by the benchmark driver.
    # pylint: disable-next=too-many-positional-arguments
    def __init__(self, driver, selection, phase, staged, forwards):
        super().__init__(driver.directory, driver.deployment, forwards, driver.controller,
                         driver.worker, {}, {}, None)
        self.driver = driver
        self.selection, self.phase, self.staged = selection, phase, staged
        self.errors = []
        self.validated = []
        self.started = False
        self.causal_window = None
        self.causal_deadline = None
        self.causal_errors = []
        self.causal_starts = {}
        self.causal_attempts = {}
        self.causal_prefixes = {}
        self.causal_read_bytes = 0
        self.causal_batches = 0
        self.driver.causal_capture = self
        self.resources = Resources(driver)
        self.listing = None

    def causal_error(self, stage, error):
        """Keep timing observation loss independent from raw source and functional verdicts."""
        if len(self.causal_errors) < 16:
            self.causal_errors.append({'stage': stage, 'type': type(error).__name__,
                                       'detail': str(error)[:512]})

    def finish_window(self):
        """The shared Window independently finalizes both foreground observers."""
        if self.causal_window is not None and not self.causal_window.closed:
            try:
                self.causal_window.finish()
                for observer in self.causal_window.observers:
                    record = observer.snapshot()
                    trace.require(record['remote_exit'] == 'normal_foreground_stop'
                                  and not record['errors'], 'R04 clock observer incomplete')
            except Exception as error:
                self.causal_error('clock.finish', error)

    def resource_due(self):
        """Keep optional resource acquisition behind task/Start proof at batch boundaries."""
        self.resources.starts_observed = len(self.causal_starts)
        self.resources.due(deadline=self.causal_deadline if self.check_window() else None)

    def start_window(self):
        """Arm both current guests after preflight and immediately before measured create."""
        try:
            trace.require(not self.errors, 'R04 timing preflight incomplete')
            self.causal_deadline = time.monotonic()+150
            self.causal_window = clock.Window(self.deployment,
                ((guest, self.node(guest)) for guest in (self.controller, self.worker)),
                self.directory.name, self.save, sample_interval=.015, initial_sampling=(.003, 10))
            self.causal_window.start()
        except Exception as error:
            self.causal_error('clock.start', error)
            self.finish_window()

    def observe_starts(self, records):
        """Retry bound initial native paths under one finite window and byte/attempt budget."""
        if not self.check_window():
            return
        try:
            trace.require(not self.causal_errors and len(records) <= 16,
                          'R04 causal batch unavailable/bound')
            selected = [row for row in records
                        if row['cri']['pod_uid'] not in self.causal_starts]
            if not selected:
                return
            trace.require(self.causal_batches < 64, 'R04 native start command budget exhausted')
            remaining = self.causal_deadline-time.monotonic()
            trace.require(remaining > 0, 'R04 causal window exhausted before all starts')
            paths = []
            for row in selected:
                uid = row['cri']['pod_uid']
                trace.require(row['pod']['metadata']['uid'] == uid
                              and row['cri']['container_attempt'] == row['cri']['sandbox_attempt']
                              == 0 and row['seen_running'] is True
                              and self.driver.proofs[uid]['current'] == row['cri']
                              and self.driver.current['records'][uid] is row,
                              'R04 causal initial Pod association differs')
                self.causal_attempts[uid] = self.causal_attempts.get(uid, 0)+1
                trace.require(self.causal_attempts[uid] <= 8 and len(self.causal_attempts) <= 100,
                              'R04 finite start retries exhausted')
                paths.append('/var/log/pods/default_'+row['pod']['metadata']['name']+'_'+uid+
                             '/empty/0.log')
            trace.require(len(set(paths)) == len(paths), 'R04 duplicate start paths')
            suffix = 'start-batch-'+str(sum(self.causal_attempts.values()))
            self.causal_batches += 1
            before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            raw_document = self.command(self.worker,
                ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', START_LOG_BATCH),
                payload=canonical_json({'paths': paths}), timeout=min(10, remaining),
                receipt=suffix+'.json')
            after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            document = analysis.decode(raw_document)
            trace.require(document['boot_id'] == self.driver.boot
                          and [row['path'] for row in document['logs']] == paths,
                          'R04 native start batch boot/path differs')
            for record, observation in zip(selected, document['logs']):
                uid = record['cri']['pod_uid']
                trace.require('error_type' not in observation, 'R04 native start read failed')
                if observation.get('missing') is True:
                    continue
                raw = base64.b64decode(observation['data'], validate=True)
                self.causal_read_bytes += len(raw)
                trace.require(len(raw) == observation['bytes'] <= 65536
                              and self.causal_read_bytes <= 16*1024*1024
                              and analysis.sha(raw) == observation['sha256'],
                              'R04 native start bytes/hash bound differs')
                previous = self.causal_prefixes.get(uid)
                if previous is not None:
                    trace.require(previous[:2] == (observation['device'], observation['inode'])
                                  and raw.startswith(previous[2]), 'R04 native start log changed')
                self.causal_prefixes[uid] = (observation['device'], observation['inode'], raw)
                trace.cri_messages(raw)
                starts = [(number, line) for number, line in enumerate(raw.splitlines(), 1)
                          if b'Start the application' in line]
                if not starts:
                    continue
                trace.require(len(starts) == 1 and parse_event(starts[0][1].decode())
                              ['event'] == 'application', 'R04 ambiguous native Start')
                name = 'start-'+uid+'.cri'
                self.save(name, raw)
                self.causal_starts[uid] = {'pod_uid': uid, **record['cri'],
                    'path': observation['path'], 'line': starts[0][0],
                    'raw_sha256': analysis.sha(starts[0][1]), 'file': self.artifacts[name],
                    'file_sha256': analysis.sha(raw), 'native_read': {
                        'file': self.artifacts[suffix+'.json'],
                        'file_sha256': analysis.sha(raw_document)},
                    'owner_before_ns': before, 'owner_after_ns': after}
            if len(self.causal_starts) == 100:
                self.finish_window()
        except Exception as error:
            self.causal_error('application.start', error)
            self.finish_window()

    def check_window(self):
        """Close an expired window even while no Pod has become bindable."""
        if self.causal_window is None or self.causal_window.closed:
            return False
        if time.monotonic() >= self.causal_deadline:
            self.causal_error('clock.deadline', TimeoutError('R04 causal window exhausted'))
            self.finish_window()
            return False
        return True

    @property
    def root(self):
        return self.directory/'benchmark'/'timing-inputs'

    def save(self, name, raw):
        """Use the driver's exclusive artifact binding with distinct portable role names."""
        self.driver.save('timing-inputs/'+name, raw, artifact_role='timing.'+name)
        self.artifacts[name] = 'benchmark/timing-inputs/'+name
        return raw

    def command(self, guest, args, *, payload=None, timeout=30, receipt=None):
        """Delegate once; retain named aliases even when the driver's strict validation fails."""
        serial = self.driver.serial
        primary = None
        try:
            return self.driver.command(guest, args, payload=payload, timeout=timeout)
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                if receipt and self.driver.serial > serial:
                    prefix = f'command-{self.driver.serial:04d}'
                    for suffix, target in (('.stdin', receipt+'.stdin'),
                                           ('.stdout', receipt), ('.stderr', receipt+'.stderr')):
                        role = prefix+suffix
                        if role in self.driver.artifacts:
                            self.save(target,
                                      (self.directory/self.driver.artifacts[role]).read_bytes())
            except BaseException as error:
                if primary is None:
                    raise
                primary.add_note('Raw timing receipt alias: '+str(error))

    def kube(self, *args, payload=None, receipt=None):
        """Share one exact system-Pod listing across component checks at each boundary."""
        if args == ('get', 'pods', '--namespace=kube-system', '-o', 'json'):
            if self.listing is None:
                self.listing = super().kube(*args, payload=payload, receipt=receipt)
            elif receipt:
                self.save(receipt, self.listing)
            return self.listing
        return super().kube(*args, payload=payload, receipt=receipt)

    def attempt(self, label, action):
        """Retain partial collection holds without changing the independent functional verdict."""
        try:
            action()
            self.validated.append(label)
        except Exception as error:  # Every independent final source must still be attempted.
            self.errors.append({'stage': label, 'type': type(error).__name__,
                                'detail': str(error)[:512]})

    def component(self, role, suffix):
        """Extend the same static/mirror UID, CRI and process checks to the API server."""
        super().control_plane(suffix, role)
        if role == 'apiserver':
            before = self.components[role+'.'+str(self.controller.vm_id)]
            self.process(role, self.controller, before['identity'][2],
                         cid='containerd://'+before['identity'][1], suffix=suffix)
            if suffix == 'before':
                row, raw = self.read_log(role, self.controller, before['identity'][3], suffix)
                before.update(log=row, prefix=raw)

    def inputs(self):
        """Bind the pinned node manifest and four selected software images."""
        self.driver.node_artifact = None
        self.artifact = read_node_manifest(self.selection.config['node_artifact'])
        trace.require(self.artifact.source['patch_sha256'] == trace.PATCH_SHA256
                      or successor_source(self.artifact),
                      'Unrecognized R04 instrumented source')
        self.software_images = r03.software_images(
            self.phase, self.selection, self.staged, self.forwards)
        self.driver.node_artifact = self.artifact

    def nodes_before(self):
        """Recheck the current guest bindings already owned by the functional driver."""
        self.ready_nodes('before')
        for vm_id, node in self.nodes.items():
            trace.require(self.driver.node_identities[vm_id] == {
                'node_uid': node['metadata']['uid'],
                'boot_id': node['status']['nodeInfo']['bootID']}, 'Current R04 Node changed')

    def kubelet_begin(self):
        """Bind the running node kubelet and retain one exact native journal cursor."""
        raw = self.command(self.worker, ('systemctl', 'show', 'kubelet', '--property=MainPID',
                                         '--value'), receipt='kubelet.pid')
        pid = int(raw)
        self.components['kubelet'] = {'pid': pid}
        self.process('kubelet', self.worker, pid, expected=self.artifact.member_hashes['kubelet'])
        raw = self.command(self.worker, ('sudo', '-n', 'journalctl', '-u', 'kubelet', '-n', '1',
                                         '--show-cursor', '--no-pager', '-o', 'json'),
                           receipt='kubelet.cursor')
        cursors = re.findall(rb'^-- cursor: (\S+)$', raw, re.MULTILINE)
        trace.require(len(cursors) == 1, 'Missing exact kubelet journal cursor')
        self.cursor = cursors[0].decode('ascii')

    def collect_kubelet(self, *, native_cap=32 * 1024 * 1024):
        """Allow hundred-Pod native metadata up to the existing transport ceiling."""
        super().collect_kubelet(native_cap=native_cap)

    def begin(self):
        """Start after warmup retirement; no new clock window or workload is launched."""
        self.root.mkdir(mode=0o700)
        self.started = True
        previous = self.driver.phase_deadline
        self.driver.phase_deadline = time.monotonic()+60
        try:
            self.attempt('inputs', self.inputs)
            self.attempt('nodes.before', self.nodes_before)
            for role in COMPONENTS:
                self.attempt(role+'.before', lambda role=role: self.component(role, 'before'))
            self.attempt('kubelet.before', self.kubelet_begin)
        finally:
            self.driver.phase_deadline = previous

    def finish(self):
        """Attempt every final source within one separate sixty-second collection budget."""
        self.finish_window()
        self.resources.finish()
        if len(self.causal_starts) != 100:
            self.causal_error('application.coverage',
                              ValueError('Not all 100 native Starts observed'))
        try:
            self.driver.save('causal-inputs.json', canonical_json({
                'kind': 'KataR04RawCausalInputs', 'complete': not self.causal_errors
                    and len(self.causal_starts) == 100,
                'starts': self.causal_starts, 'errors': self.causal_errors,
                'clock_files': {key: {**row, 'path': self.artifacts[row['path']]}
                                for key, row in self.causal_window.files.items()}
                                if self.causal_window else {},
                'read_bytes': self.causal_read_bytes, 'attempts': self.causal_attempts,
                'batch_commands': self.causal_batches,
                'clock_qualified': False, 'timing_qualified': False,
                'fourteen_stages_qualified': False, 'csv_families_qualified': False}))
        except Exception as error:
            self.causal_error('causal.receipt', error)
        previous = self.driver.phase_deadline
        self.driver.phase_deadline = time.monotonic()+60
        self.listing = None
        try:
            self.attempt('nodes.after', lambda: self.ready_nodes('after'))
            for role in COMPONENTS:
                self.attempt(role+'.raw', lambda role=role: self.collect_component_log(role))
                self.attempt(role+'.after', lambda role=role: self.component(role, 'after'))
            self.attempt('kubelet.raw', self.collect_kubelet)
        finally:
            self.driver.phase_deadline = previous
            applications = {name: path for name, path in self.driver.artifacts.items()
                            if name.startswith('measured-') and name.endswith('.application.cri')}
            complete = (not self.errors and len(applications) == 100
                        and set(self.streams) == {*COMPONENTS, 'kubelet'})
            self.driver.save('timing-inputs.json', canonical_json({
                'kind': 'KataR04RawTimingInputs', 'raw_complete': complete,
                'timing_qualified': False, 'errors': self.errors, 'validated': self.validated,
                'causal_inputs': self.driver.artifacts.get('causal-inputs.json'),
                'causal_errors': self.causal_errors,
                'source': self.artifact.source if self.artifact else None,
                'streams_base': 'benchmark/timing-inputs', 'streams': self.streams,
                'processes': self.processes, 'raw_artifacts': self.artifacts,
                'applications': applications, 'legacy_codes': LEGACY_CODES,
                'measured_request': self.driver.artifacts.get('measured.request.json'),
                'measured_completion': self.driver.artifacts.get('measured.completed.json'),
                'command_receipts': self.driver.artifacts.get('commands.jsonl'),
                'resource_inputs': self.driver.artifacts.get('resource-inputs.json'),
                'resource_errors': self.resources.errors,
                'holds': ['Raw operands only; fourteen-phase semantics and four CSVs held',
                          ('Successor atomic-create0401 is raw; timing joins remain held'
                           if successor_source(self.driver.node_artifact) else
                           'Atomic create has no apply-only0401; no substituted timestamp'),
                          'Anonymous/name-only markers have no inferred Pod/attempt binding',
                          'Contemporaneous causal capture is raw; calibrated timing remains held']}))
