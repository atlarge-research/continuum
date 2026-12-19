"""Measure one bounded attempt at the stock Kata worker scheduling ceiling."""

# Reuse the dispatcher's existing exact guest, UID and command receipt contracts.
# pylint: disable=protected-access

from dataclasses import dataclass
import ipaddress
import json
from pathlib import Path
import re
import time
from urllib.parse import urlencode

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.empty_kata.trace import require
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.kata_capacity.descriptor import IMAGE_PIN, OPTIONS, resolve_options
from modules.runtime_dispatch import BenchmarkRuntime
from resource_manager.owned_plan import ModuleInvocation

NODE_PIN = 'f243cb4940e2d8c967099280bb15884e0c19abf0dcfe5dacb0b4a12339a864d6'
MANIFEST_PIN = '6ae44bed6eff011129a13222b82913975762e978499bd234aeac18061ff08f4d'
RUNTIME_CLASS = 'kata-qemu'
ROLES = ('protocol.json', 'worker-capacity.json', 'observations.json', 'cleanup.json',
         'commands.jsonl')
WAIT_POINTS = (25, 60, 100, 140, 190, OPTIONS['observation_seconds'])
OBSERVATION_LIMIT = 300
CLEANUP_PHASE_SECONDS = 150
PAGE_BYTES = 2 * 1024 * 1024
UNCONFIRMED = 'Stock scheduling ceiling remains unconfirmed in the bounded observations'
JOB_API = '/apis/batch/v1/namespaces/default/jobs/'
POSITIVE_SLOTS = re.compile(r'[1-9][0-9]{0,3}')
SINGLE_NODE_SLOT_REASON = re.compile(r'(?:^|[ .;,])1 Too many pods(?:[.,; ]|$)')


def planned_scope(experiment, plan):
    """Admit a fresh exact two-guest topology with the supported stock scheduler settings."""
    selection = experiment.benchmark
    require(selection is not None and selection.descriptor.name == 'kata_capacity',
            'Expected the Kata worker capacity benchmark')
    resolve_options(selection.config, 'kata_capacity', 'config')
    provider = experiment.provider.config
    require(experiment.provider.descriptor.name == 'qemu'
            and provider.get('cpu_pin') is True and provider.get('delete_on_exit') is True
            and provider.get('guest_release') == '22.04' and not provider.get('netperf', False)
            and not provider.get('external_physical_machines')
            and not experiment.infrastructure.network.emulation
            and experiment.run.required_prior_phase is None
            and not experiment.run.prepare_for_resume, 'Expected fresh pinned Jammy QEMU')
    resources = experiment.infrastructure.resources
    require(len(resources) == 2 and all(vm.tier == 'cloud' and vm.spec.cores == 8
            and vm.spec.cpu_quota == 1 for vm in resources), 'Expected two eight-core cloud VMs')
    controller, = (vm for vm in resources if vm.tags.get('role') == 'controller')
    worker, = (vm for vm in resources if vm.tags.get('role') == 'worker')
    require((controller.spec.memory_gb, worker.spec.memory_gb) == (16, 128),
            'Expected 16-GiB controller and 128-GiB worker')
    software, = experiment.software
    options = software.config
    node = options.get('node_artifact', {})
    participants = {controller.vm_id, worker.vm_id}
    require(software.descriptor.name == 'kube_kata'
            and options.get('runtime') == RUNTIME_CLASS
            and options.get('runtime_filesystem') == 'overlayfs'
            and options.get('kube_version') == 'v1.27.0' and options.get('cache_worker') is True
            and options.get('resource_metrics') == {'kubelet_insecure_tls': True}
            and 'pod_capacity' not in options and 'clock_witness' not in options
            and (node.get('sha256'), node.get('manifest_sha256')) == (NODE_PIN, MANIFEST_PIN)
            and set(software.assigned_vm_ids) == set(selection.assigned_vm_ids) == participants,
            'Expected the pinned stock Kata installation with official Metrics Server')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    action, = phase.actions
    require(action.owner.kind == ModuleKind.BENCHMARK and action.owner.id == selection.id
            and action.owner_type == 'kata_capacity' and isinstance(action.action, ModuleInvocation)
            and action.action.participant_capability is None
            and set(action.action.vm_ids) == participants, 'Unexpected capacity invocation')
    image, = phase.images
    owner = 'benchmark.stage:'+selection.id
    require(image.owner == owner and image.role == 'worker'
            and image.target_vm_ids == (worker.vm_id,)
            and image.platform == 'linux/amd64' and image.source_ref == IMAGE_PIN['source_ref']
            and image.expected_config_digest == IMAGE_PIN['config_digest'],
            'Unexpected capacity workload image target')
    return owner, controller.vm_id, worker.vm_id, {'worker': image}


def preflight(prepared):
    """Check the experiment and plan before infrastructure side effects."""
    planned_scope(prepared.experiment, prepared.plan)


def job(name, labels, worker, reference):
    """Use the native scheduler and keep assigned workloads alive during observation."""
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
            'metadata': {'namespace': 'default', 'name': name, 'labels': labels},
            'spec': {'completions': OPTIONS['pods'], 'parallelism': OPTIONS['pods'],
                     'backoffLimit': 0, 'activeDeadlineSeconds': 420,
                     'template': {'metadata': {'labels': labels}, 'spec': {
                         'runtimeClassName': RUNTIME_CLASS, 'restartPolicy': 'Never',
                         'affinity': {'nodeAffinity': {
                             'requiredDuringSchedulingIgnoredDuringExecution': {
                                 'nodeSelectorTerms': [{'matchFields': [{
                                     'key': 'metadata.name', 'operator': 'In',
                                     'values': [worker]}]}]}}},
                         'containers': [{'name': 'empty', 'image': reference,
                             'imagePullPolicy': 'Never', 'env': [{'name': 'SLEEP_TIME',
                                 'value': str(OPTIONS['sleep_time'])}]}]}}}}


def list_snapshot(fetch, path, kind, **selector):
    """Read one bounded API snapshot while retaining server-issued pagination tokens."""
    objects, seen, tokens = [], set(), set()
    token, version = '', None
    for _ in range(6 if kind == 'PodList' else 8):
        query = {'limit': 250, **selector}
        if token:
            query['continue'] = token
        raw = fetch(path+'?'+urlencode(query))
        require(len(raw) <= PAGE_BYTES, kind+' snapshot page is oversized')
        page = json.loads(raw)
        require(page.get('apiVersion') == 'v1' and page.get('kind') == kind, 'Expected '+kind)
        current = page['metadata']['resourceVersion']
        require(isinstance(current, str) and current and version in (None, current),
                kind+' snapshot resourceVersion changed')
        version = current
        require(isinstance(page['items'], list) and len(page['items']) <= 250,
                'Invalid '+kind+' snapshot page size')
        for row in page['items']:
            uid = row['metadata']['uid']
            require(shared._uid(uid) and uid not in seen, 'Invalid or repeated '+kind+' UID')
            seen.add(uid)
            objects.append(row)
        token = page['metadata'].get('continue', '')
        require(isinstance(token, str) and len(token) <= 4096 and token not in tokens,
                'Invalid or repeated '+kind+' snapshot token')
        if not token:
            return objects, version
        tokens.add(token)
    raise ValueError(kind+' snapshot page count exceeded')


def list_pods(fetch, path, **selector):
    """Use the exact v1 Pod list shape for owned and worker-wide reads."""
    return list_snapshot(fetch, path, 'PodList', **selector)


def job_identity(record, expected, uid=None):
    """Accept only the requested namespaced Job and a verified API identity."""
    metadata = record['metadata']
    require(record.get('kind') == 'Job' and record.get('apiVersion') == 'batch/v1'
            and shared._uid(metadata.get('uid')) and uid in (None, metadata['uid'])
            and metadata.get('namespace') == 'default'
            and metadata.get('name') == expected['metadata']['name']
            and shared._matches_labels(metadata, expected['metadata']['labels']),
            'Foreign capacity Job UID or labels')
    return metadata['uid']


def check_controller(meta, name, uid):
    """Match the stock Job selector and both sets of Kubernetes 1.27 controller labels."""
    require(shared._matches_labels(meta, {
        'controller-uid': uid, 'job-name': name, 'batch.kubernetes.io/controller-uid': uid,
        'batch.kubernetes.io/job-name': name}), 'Capacity controller labels differ')


def check_job(record, expected, uid=None):
    """Check the admitted, still active Job and its workload before deletion."""
    identifier = job_identity(record, expected, uid)
    actual, wanted = record['spec'], expected['spec']
    status = record.get('status', {})
    uncounted = status.get('uncountedTerminatedPods', {})
    terminal = {row['type'] for row in status.get('conditions', []) if row['status'] == 'True'}
    require(not record['metadata'].get('deletionTimestamp') and not actual.get('suspend')
            and not any(status.get(k) or uncounted.get(k) for k in ('failed', 'succeeded'))
            and not terminal & {'Failed', 'Complete', 'Suspended'},
            'Capacity Job is deleting, suspended or terminal')
    require(all(actual.get(key) == wanted[key] for key in
                ('completions', 'parallelism', 'backoffLimit', 'activeDeadlineSeconds'))
            and actual['selector'] == {'matchLabels': {
                'batch.kubernetes.io/controller-uid': identifier}}
            and shared._matches_labels(actual['template']['metadata'],
                                       wanted['template']['metadata']['labels']),
            'Capacity Job protocol differs')
    check_controller(actual['template']['metadata'], expected['metadata']['name'], identifier)
    check_pod_spec(actual['template']['spec'], wanted['template']['spec'])
    require(not actual['template']['spec'].get('nodeName'), 'Capacity Job bypassed scheduling')
    return identifier


def check_pod_spec(actual, wanted):
    """Admit the selected image, exact runtime and no requests or limits."""
    require(all(actual.get(key) == wanted[key]
                for key in ('runtimeClassName', 'restartPolicy', 'affinity'))
            and actual.get('schedulerName') == 'default-scheduler'
            and not any(actual.get(key) for key in ('initContainers', 'ephemeralContainers'))
            and len(actual['containers']) == 1 and kata.service_account_projection(actual),
            'Capacity Pod template changed')
    container = actual['containers'][0]
    require(all(container.get(key) == value for key, value in wanted['containers'][0].items())
            and not any(container.get(key) for key in
                        ('command', 'args', 'envFrom', 'lifecycle', 'resources')),
            'Capacity Pod application or resources differ')


def owned_pod_uid(pod, request, job_uid):
    """Bind the exact owner independently of admission changes to the Pod spec."""
    metadata = pod['metadata']
    owners = [row for row in metadata.get('ownerReferences', []) if row.get('controller')]
    require(metadata.get('namespace') == 'default'
            and shared._matches_labels(metadata, request['metadata']['labels'])
            and len(owners) == 1
            and all(owners[0].get(key) == value for key, value in
                    {'kind': 'Job', 'apiVersion': 'batch/v1', 'name': request['metadata']['name'],
                     'uid': job_uid, 'controller': True}.items()), 'Capacity Pod owner differs')
    return metadata['uid']


def pod_counters(owned, assigned, worker, slots, pod_uids):
    """Attribute observed contention only when separately captured worker slots reconcile."""
    def active(rows):
        return {pod['metadata']['uid'] for pod in rows
                if pod['status'].get('phase') not in ('Succeeded', 'Failed')}

    require(all(row['spec'].get('nodeName') == worker for row in assigned),
            'Worker Pod field-selector scope changed')
    here = [row for row in owned if row['spec'].get('nodeName') == worker]
    running = [row for row in here if row['status'].get('phase') == 'Running'
               and not row['metadata'].get('deletionTimestamp')]
    pending = [row for row in owned if row['status'].get('phase') == 'Pending'
               and not row['metadata'].get('deletionTimestamp')]
    unassigned = [row for row in pending if not row['spec'].get('nodeName')]
    blocked = [row['metadata']['uid'] for row in unassigned
               if any(condition.get('type') == 'PodScheduled' and condition.get('status') == 'False'
                      and condition.get('reason') == 'Unschedulable'
                      and SINGLE_NODE_SLOT_REASON.search(condition.get('message', ''))
                      for condition in row['status'].get('conditions', []))]
    worker_ids, owned_here = active(assigned), active(here)
    assigned_here = worker_ids & pod_uids
    reconciled = assigned_here == owned_here
    return {'running': len(running), 'pending_total': len(pending),
            'pending_assigned': len(pending)-len(unassigned), 'pending_unassigned': len(unassigned),
            'owned_slots': len(owned_here), 'worker_slots': len(worker_ids),
            'background_slots': len(worker_ids-assigned_here), 'owned_sets_agree': reconciled,
            'too_many_pods': blocked, 'slots_saturated': bool(
                reconciled and len(worker_ids) == slots and blocked)}


def route_failures(pods):
    """Keep native early exits, deletes or explicit container setup errors visible."""
    failures = {}
    for pod in pods:
        meta, status = pod['metadata'], pod['status']
        reasons = set()
        if meta.get('deletionTimestamp'):
            reasons.add('deleting')
        if status.get('phase') in ('Failed', 'Succeeded'):
            reasons.add(status.get('reason') or status['phase'])
        for container in status.get('containerStatuses', []):
            state = container.get('state', {})
            if container.get('restartCount', 0) or 'terminated' in state:
                reasons.add(state.get('terminated', {}).get('reason') or 'container_restart')
            previous = container.get('lastState', {})
            if 'terminated' in previous:
                reasons.add(previous['terminated'].get('reason') or 'container_restart')
            waiting = state.get('waiting', {}).get('reason')
            if waiting and waiting not in ('ContainerCreating', 'PodInitializing'):
                reasons.add(waiting)
        if reasons:
            failures.setdefault(meta['uid'], set()).update(reasons)
    return [{'pod_uid': uid, 'reasons': sorted(reasons)} for uid, reasons in failures.items()]


def qualifies(observations):
    """An attributed slot observation includes all its Running Pods and no route failures."""
    if any(row['route_failures'] or row['setup_events'] for row in observations):
        return False
    return any(row['slots_saturated'] and row['pod_cap_events'] and row['running']
               and len({item['pod_uid'] for item in row['cri_running']}) == row['running']
               and row['running'] == row['owned_slots'] for row in observations)


def summarize(observations):
    """Derive peak counts and the number of individually qualifying polls."""
    metrics = {'kubernetes.observed_peak_running': float(max(
        (row['running'] for row in observations), default=0)),
        'cri.observed_peak_joined_running': float(max(
            (len({item['pod_uid'] for item in row['cri_running']})
             for row in observations), default=0))}
    counts = {'pods.requested': OPTIONS['pods'], 'observations': len(observations),
              'observations.stock_slot_ceiling': sum(qualifies([row]) for row in observations)}
    return counts, metrics


def cri_inventory(run):
    """Require enough identity to classify each row before checking runtime absence."""
    def read(operation, key):
        raw = run.command(run.worker, ('sudo', '-n', 'crictl', *operation, '-o', 'json'),
                          stream_limit=PAGE_BYTES)
        rows = json.loads(raw).get(key)
        require(isinstance(rows, list) and all(kata.trace.CID.fullmatch(row['id']) for row in rows)
                and len({row['id'] for row in rows}) == len(rows), 'Invalid CRI '+key+' inventory')
        for row in rows:
            labels = row.get('labels', {})
            pod = {k: labels.get('io.kubernetes.pod.'+k) for k in ('uid', 'namespace', 'name')}
            require(shared._uid(pod['uid']) and all(pod.values()), 'Missing CRI Pod identity')
            if key == 'items':
                require(all(row['metadata'].get(k) == v for k, v in pod.items()),
                        'Contradictory sandbox metadata')
            else:
                require(kata.trace.CID.fullmatch(row['podSandboxId']), 'Invalid sandbox reference')
        return rows

    return read(('pods',), 'items'), read(('ps', '-a'), 'containers')


def candidate_labels(run, labels, namespace):
    """Recognize even a partially labelled Pod before checking its exact ownership."""
    return (labels.get('continuum.io/run') == run.directory.name
            or any(labels.get(k) == run.job_uid
                   for k in ('controller-uid', 'batch.kubernetes.io/controller-uid'))
            or (namespace == 'default' and any(
                labels.get(k) == run.name for k in ('job-name', 'batch.kubernetes.io/job-name'))))


def owned_cri(run, sandboxes, containers):
    """Track each generation, including a sandbox first discovered in the container list."""
    def named(name, namespace):
        return namespace == 'default' and re.fullmatch(re.escape(run.name)+r'-[a-z0-9]{5}', name)

    def owned(row):
        labels = row.get('labels', {})
        meta = row.get('metadata', {})
        namespace = labels.get('io.kubernetes.pod.namespace', meta.get('namespace'))
        return (candidate_labels(run, labels, namespace)
                or labels.get('io.kubernetes.pod.uid') in run.pod_names
                or meta.get('uid') in run.pod_names
                or named(meta.get('name', ''), meta.get('namespace'))
                or named(labels.get('io.kubernetes.pod.name', ''), namespace))

    sids = {r['id'] for r in sandboxes if r['id'] in run.sids or owned(r)}
    for row in containers:
        if row.get('podSandboxId') and (row['id'] in run.cids or owned(row)):
            sids.add(row['podSandboxId'])
    known = sids | run.sids
    cids = {r['id'] for r in containers if r['id'] in run.cids or r.get('podSandboxId') in known}
    return sids, cids


@dataclass
class CapacityRun(kata._Run):
    """Use the normal transport while keeping the capacity lifecycle independent."""

    def __post_init__(self):
        self.name = 'kata-capacity-'+self.directory.name
        self.labels = {'continuum.io/run': self.directory.name}
        self.worker_name = shared._hostname(self.worker)
        self.request = job(self.name, self.labels, self.worker_name, self.reference)
        self.attempted = False
        self.job_uid = None
        self.class_uid = None
        self.pod_names, self.app_ids = {}, {}
        self.sids, self.cids = set(), set()
        self.observations = []

    def raw(self, route):
        """Run a bounded controller-side raw API GET."""
        return self.command(self.controller, ('/usr/bin/kubectl', '--namespace=default',
            '--request-timeout=10s', 'get', '--raw', route), stream_limit=PAGE_BYTES)

    def pods(self):
        return list_pods(self.raw, '/api/v1/namespaces/default/pods',
                         labelSelector='continuum.io/run='+self.directory.name)

    def assigned(self):
        """List assigned work across namespaces on the exact worker."""
        return list_pods(self.raw, '/api/v1/pods',
                         fieldSelector='spec.nodeName='+self.worker_name)

    def check_worker(self):
        """Verify live slots, address pool, readiness and selected runtime before creating a Job."""
        self.nodes()
        raw_class = json.loads(self.kube('get', 'runtimeclass', RUNTIME_CLASS, '-o', 'json'))
        uid = raw_class['metadata']['uid']
        require(raw_class['metadata']['name'] == raw_class['handler'] == RUNTIME_CLASS
                and shared._uid(uid) and self.class_uid in (None, uid),
                'Kata RuntimeClass changed')
        self.class_uid = uid
        node = json.loads(self.kube('get', 'node', self.worker_name, '-o', 'json'))
        identity = self.node_identities[self.worker.vm_id]
        require(node['metadata']['uid'] == identity['node_uid']
                and node['status']['nodeInfo']['bootID'] == self.boot
                and not node['spec'].get('unschedulable'),
                'Worker identity or schedulability changed')
        conditions = {row['type']: row['status'] for row in node['status']['conditions']}
        require(all(conditions.get(name) == 'False'
                    for name in ('MemoryPressure', 'DiskPressure', 'PIDPressure')),
                'Worker resource pressure is present or unknown')
        config = json.loads(self.raw('/api/v1/nodes/'+self.worker_name+'/proxy/configz'))
        kubelet = config['kubeletconfig']
        slots = node['status']['allocatable']['pods']
        require(POSITIVE_SLOTS.fullmatch(slots) and kubelet['maxPods'] == int(slots)
                and kubelet.get('podsPerCore', 0) == 0
                and node['status']['capacity']['pods'] == slots, 'Actual kubelet slots differ')
        pool = ipaddress.IPv4Network(node['spec']['podCIDR'], strict=True)
        require(node['spec'].get('podCIDRs', [str(pool)]) == [str(pool)],
                'Expected one exact IPv4 worker PodCIDR')
        return node, int(slots), pool

    def capacity(self):
        """Retain initial worker capacity and live host/runtime prerequisite reads."""
        node, slots, pool = self.check_worker()
        assigned, version = self.assigned()
        require(pool.num_addresses-3 >= slots
                and any(row['metadata'].get('labels', {}).get('app') == 'flannel'
                        and row['status'].get('phase') == 'Running'
                        and any(item['type'] == 'Ready' and item['status'] == 'True'
                                for item in row['status'].get('conditions', []))
                        for row in assigned), 'Worker is missing CNI address headroom or readiness')
        for row in assigned:
            require(row['spec'].get('nodeName') == self.worker_name
                    and (row['spec'].get('hostNetwork') or all(
                        ipaddress.IPv4Address(item['ip']) in pool
                        for item in row['status'].get('podIPs', []))),
                    'Existing worker Pod is outside the worker address scope')
        self.command(self.worker, ('sudo', '-n', '/usr/bin/test', '-c', '/dev/kvm'))
        boot = self.command(self.worker, ('/usr/bin/cat', '/proc/sys/kernel/random/boot_id'))
        mem = self.command(self.worker, ('/usr/bin/cat', '/proc/meminfo')).decode()
        memory_kib = int(re.search(r'^MemTotal:\s+([0-9]+) kB$', mem, re.MULTILINE)[1])
        require(boot.decode().strip() == self.boot and 120*1024**2 <= memory_kib <= 128*1024**2,
                'Guest boot or physical memory differs from the prepared worker')
        runtime = json.loads(self.command(self.worker, ('sudo', '-n', 'crictl', 'info')))
        containerd = runtime['config']['containerd']
        handler = containerd['runtimes'][RUNTIME_CLASS]
        require(containerd['snapshotter'] == 'overlayfs'
                and handler['runtimeType'] == 'io.containerd.kata-qemu.v2',
                'Loaded Kata runtime handler or snapshotter differs')
        self.save('worker-capacity.json', canonical_json({
            'worker': self.worker_name, 'node_uid': node['metadata']['uid'],
            'boot_id': self.boot, 'runtime_class_uid': self.class_uid,
            'pod_slots': slots, 'pod_cidr': str(pool), 'memory_kib': memory_kib,
            'background_resource_version': version,
            'background_uids': sorted(row['metadata']['uid'] for row in assigned)}))
        return slots

    def record_protocol(self):
        """Retain the exact pre-admission Job and scope."""
        self.save('protocol.json', canonical_json({
            'kind': 'KataStockWorkerPodCapacityAttempt', 'options': OPTIONS,
            'scope': 'maintained inputs with official Metrics Server and normal scheduling',
            'claim': 'native stock slot attribution and observed Running count only',
            'job_request': self.request}))

    def prepare_worker(self):
        """Bind the worker runtime and image before creating the Job."""
        slots = self.capacity()
        self.command(self.worker, ('sudo', '-n', 'crictl', 'pull', self.reference),
                     timeout=120)
        inspected = json.loads(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', self.reference)))
        kata.check_cri_image(inspected, self.reference, self.config_digest)
        return slots, inspected['status']['id']

    def get_job(self, *, identity_only=False):
        """Read the exact Job and optionally validate its running workload contract."""
        raw = self.kube('get', 'job', self.name, '--ignore-not-found', '-o', 'json')
        if not raw.strip():
            return None
        record = json.loads(raw)
        if identity_only:
            return job_identity(record, self.request, self.job_uid)
        check_job(record, self.request, self.job_uid)
        return record

    def create(self):
        """Record ownership from atomic creation before checking the admitted Job policy."""
        require(self.get_job() is None and not self.pods()[0], 'Capacity invocation already exists')
        self.attempted = True
        raw = self.kube('create', '-f', '-', '-o', 'json', payload=canonical_json(self.request))
        record = json.loads(raw)
        self.job_uid = job_identity(record, self.request)
        check_job(record, self.request, self.job_uid)

    def _remember_pod(self, pod):
        """Keep verified identities for delayed events and cleanup across both Pod lists."""
        uid = owned_pod_uid(pod, self.request, self.job_uid)
        name = pod['metadata']['name']
        require(isinstance(name, str) and name and self.pod_names.setdefault(uid, name) == name,
                'Capacity Pod name changed for a known UID')

    def _check_pod(self, pod):
        """Check scheduler placement and keep the first reported application identity."""
        check_controller(pod['metadata'], self.name, self.job_uid)
        spec, status = pod['spec'], pod['status']
        require(spec.get('nodeName') in (None, '', self.worker_name)
                and (not status.get('hostIP') or status['hostIP'] == self.worker.ip),
                'Capacity Pod placement differs')
        check_pod_spec(spec, self.request['spec']['template']['spec'])
        containers = status.get('containerStatuses', [])
        require(len(containers) <= 1, 'Multiple capacity application statuses')
        for row in containers:
            require(row['name'] == 'empty'
                    and all(not row.get(k) or row[k] in (self.reference, self.config_digest)
                            for k in ('image', 'imageID')), 'Capacity Pod image differs')
            uid, cid = pod['metadata']['uid'], row.get('containerID')
            if cid:
                require(self.app_ids.setdefault(uid, cid) == cid, 'Capacity Pod container changed')

    def snapshot_events(self, blocked):
        """Bind delayed warnings to known identities and slot events to current demand."""
        rows, version = list_snapshot(self.raw, '/api/v1/namespaces/default/events', 'EventList',
            fieldSelector='involvedObject.kind=Pod,involvedObject.namespace=default')
        events, failures = [], []
        for row in rows:
            target = row['involvedObject']
            pod_uid = target.get('uid')
            if pod_uid not in self.pod_names:
                continue
            require(target.get('name') == self.pod_names[pod_uid] and target.get('kind') == 'Pod'
                    and target.get('namespace') == 'default', 'Capacity event identity differs')
            reason = row.get('reason')
            scheduler = {row.get('reportingComponent'), row.get('source', {}).get('component')}
            if (reason == 'FailedScheduling' and pod_uid in blocked
                    and 'default-scheduler' in scheduler
                    and SINGLE_NODE_SLOT_REASON.search(row.get('message', ''))):
                events.append(row['metadata']['uid'])
            if reason in ('FailedCreatePodSandBox', 'FailedMount', 'FailedAttachVolume',
                          'Failed', 'BackOff', 'FailedKillPod'):
                failures.append({'pod_uid': pod_uid, 'reason': reason,
                                 'event_uid': row['metadata']['uid']})
        return events, failures, version

    def inventory(self):
        """Track all owned generations and return the currently visible objects."""
        sandboxes, containers = cri_inventory(self)
        sids, cids = owned_cri(self, sandboxes, containers)
        self.sids.update(sids)
        self.cids.update(cids)
        return ([row for row in sandboxes if row['id'] in sids],
                [row for row in containers if row['id'] in cids])

    def _now(self):
        return time.monotonic()

    def _pause(self, seconds):
        time.sleep(seconds)

    def sample(self, slots, started):
        """Capture scheduler and CRI evidence while the Job owns these Pods."""
        owned, owned_version = self.pods()
        require(len(owned) <= OPTIONS['pods'], 'More capacity Pods than requested')
        for pod in owned:
            self._remember_pod(pod)

        # The worker may see new assignments after the label-selected list.
        assigned, worker_version = self.assigned()
        observed = list(owned)
        for pod in assigned:
            meta = pod['metadata']
            owners = meta.get('ownerReferences', [])
            if (meta['uid'] in self.pod_names
                    or candidate_labels(self, meta.get('labels', {}), meta['namespace'])
                    or any(ref.get('uid') == self.job_uid for ref in owners)):
                self._remember_pod(pod)
                observed.append(pod)
        for pod in observed:
            self._check_pod(pod)
        counters = pod_counters(owned, assigned, self.worker_name, slots, self.pod_names.keys())
        sandboxes, containers = self.inventory()
        running = {row['metadata']['uid']: row for row in owned
                   if row['spec'].get('nodeName') == self.worker_name
                   and row['status'].get('phase') == 'Running'
                   and not row['metadata'].get('deletionTimestamp')}
        ready = {row['id']: row['metadata'] for row in sandboxes
                 if row.get('state') == 'SANDBOX_READY'}
        current = []
        for row in containers:
            sandbox = ready.get(row.get('podSandboxId'))
            if not sandbox or sandbox.get('attempt', 0) != 0:
                continue
            if (row.get('state') != 'CONTAINER_RUNNING'
                    or row['metadata'].get('name') != 'empty'
                    or row['metadata'].get('attempt', 0) != 0
                    or row.get('imageRef') not in (self.reference, self.config_digest)):
                continue
            pod = running.get(sandbox.get('uid'))
            if (pod and sandbox['name'] == pod['metadata']['name']
                    and sandbox['namespace'] == 'default'):
                statuses = pod['status'].get('containerStatuses', [])
                if any(item['name'] == 'empty' and item['restartCount'] == 0
                       and item.get('containerID') == 'containerd://'+row['id']
                       and 'running' in item['state'] for item in statuses):
                    current.append({'pod_uid': sandbox['uid'], 'cid': row['id'],
                                    'sid': row['podSandboxId']})
        events, setup, event_version = self.snapshot_events(set(counters['too_many_pods']))
        self.observations.append({
            **counters, 'elapsed_seconds': self._now()-started,
            'owned_resource_version': owned_version, 'worker_resource_version': worker_version,
            'event_resource_version': event_version,
            'cri_running': current, 'pod_cap_events': events,
            'route_failures': route_failures(observed), 'setup_events': setup})

    def observe(self, slots):
        """Follow the fixed schedule and retain completed samples on interruption."""
        started = self._now()
        self.phase_deadline = started+OBSERVATION_LIMIT
        try:
            for offset in WAIT_POINTS:
                self._pause(max(0, started+offset-self._now()))
                require(self.get_job() is not None, 'Capacity Job disappeared during observation')
                self.sample(slots, started)
            _, final_slots, _ = self.check_worker()
            require(final_slots == slots, 'Worker slot count changed during the attempt')
        finally:
            self.phase_deadline = None
            self.save('observations.json', canonical_json(self.observations))

    def cleanup(self):
        """Delete only the confirmed UID and prove absence in the API and native runtime."""
        if not self.attempted:
            return 'not_started'
        require(self.job_uid is not None, 'Atomic capacity create was unconfirmed')
        # Pending Pods can be assigned while the Job is being removed. Give the
        # last runtime objects a bounded wait after the API first looks empty.
        waiting_for_cri = False
        self.phase_deadline = self._now()+CLEANUP_PHASE_SECONDS
        try:
            if self.get_job(identity_only=True) is not None:
                self.kube('delete', '--raw', JOB_API+self.name, '-f', '-',
                          payload=canonical_json(shared._delete_options(self.job_uid)))
            while self._now() < self.phase_deadline:
                remaining_job = self.get_job(identity_only=True)
                pods, version = self.pods()
                now = self._now()
                if now >= self.phase_deadline:
                    break
                api_empty = remaining_job is None and not pods
                if api_empty and not waiting_for_cri:
                    self.phase_deadline = now+CLEANUP_PHASE_SECONDS
                    waiting_for_cri = True
                for pod in pods:
                    self._remember_pod(pod)
                sandboxes, containers = self.inventory()
                remaining = self.phase_deadline-self._now()
                if remaining <= 0:
                    break
                if api_empty and not sandboxes and not containers:
                    self.save('cleanup.json', canonical_json({
                        'job_uid': self.job_uid, 'pod_uids': sorted(self.pod_names),
                        'sandbox_ids': sorted(self.sids), 'container_ids': sorted(self.cids),
                        'pod_list_resource_version': version, 'absent': True}))
                    return 'succeeded'
                self._pause(min(2, remaining))
            raise TimeoutError('Capacity Job, Pod and CRI teardown is unverified')
        finally:
            self.phase_deadline = None


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Preserve partial scheduling evidence and report teardown independently."""
    # pylint: disable=too-many-arguments,too-many-locals
    del runner
    current, cause, detail = None, None, None
    images, placements = (), ()
    status, cleanup, cleanup_detail = 'invalid_input', 'not_started', None
    try:
        directory = Path(directory)
        require(re.fullmatch(r'[0-9a-f]{32}', directory.name), 'Invalid invocation token')
        owner, controller, worker, declarations = planned_scope(experiment, plan)
        guests, bound = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                            owner, declarations)
        require(guests[controller].owner_id == guests[worker].owner_id == 'local'
                and guests[controller].owner_login == guests[worker].owner_login,
                'Capacity controller and worker must be on one local owner')
        (directory/'benchmark').mkdir(mode=0o700)
        image = bound['worker'][1]
        current = CapacityRun(directory, deployment, guests[controller], guests[worker],
                              image.immutable_ref, image.identity.config_digest, {}, '', '')
        current.record_protocol()
        status = 'launch_failed'
        slots, image_id = current.prepare_worker()
        images = ({'role': 'worker', 'vm_id': worker,
                   'source_ref': declarations['worker'].source_ref,
                   'manifest_digest': image.identity.manifest_digest,
                   'config_digest': current.config_digest, 'staged_ref': current.reference,
                   'observed_image_id': image_id},)
        placements = ({'role': 'worker', 'vm_id': worker, 'guest_name': current.worker.name,
                       'runtime_node': current.worker_name},)
        current.create()
        status = 'execution_failed'
        current.observe(slots)
        status = 'succeeded'
        if not qualifies(current.observations):
            status = 'missing_required_data'
            detail = UNCONFIRMED
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
    finally:
        if current is not None:
            try:
                cleanup = current.cleanup()
            except BaseException as error:
                cleanup, cleanup_detail = 'failed', str(error) or type(error).__name__
    observations = current.observations if current is not None else []
    counts, metrics = summarize(observations)
    evidence = execution.BenchmarkExecution('kata_capacity', dict(OPTIONS), ROLES,
        dict(current.artifacts) if current is not None else {}, images, placements,
        counts, metrics, status, detail, cleanup, cleanup_detail)
    if cause is not None or status != 'succeeded' or cleanup != 'succeeded':
        raise execution.BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Publish the bounded native result with the deployment teardown receipt."""
    return execution.publish_completion(completion, procedure_id='kata_capacity',
        expected_artifact_roles=ROLES, missing_detail='Kata capacity observations are missing',
        label='Kata worker Pod-capacity development attempt')


RUNTIME = BenchmarkRuntime('kata_capacity', preflight, run_benchmark, finalize_result)
