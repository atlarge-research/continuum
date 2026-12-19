"""Measure one bounded attempt at the stock Kata worker scheduling ceiling."""

# Reuse the dispatcher's existing exact guest, UID and command receipt contracts.
# pylint: disable=protected-access

import ipaddress
import json
from pathlib import Path
import re

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import execution, kube_sleep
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
UNCONFIRMED = 'Stock scheduling ceiling remains unconfirmed in the bounded observations'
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
    """Keep the stock Job bounded independently of its long-running containers."""
    return kube_sleep.job(name, labels, worker, reference, runtime=RUNTIME_CLASS,
                          pods=OPTIONS['pods'], seconds=OPTIONS['sleep_time'], deadline=420)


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


class CapacityRun(kube_sleep.SleepRun):
    """Record the bounded attempt and its stock scheduling observations."""

    def __post_init__(self):
        super().__post_init__()
        token = self.directory.name
        self._select_job(job('kata-capacity-'+token, {'continuum.io/run': token},
                             self.worker_name, self.reference))
        self.observations = []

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

    def snapshot_events(self, blocked):
        """Bind delayed warnings to known identities and slot events to current demand."""
        rows, version = kube_sleep.list_snapshot(
            self.raw, '/api/v1/namespaces/default/events', 'EventList',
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
                    or kube_sleep.candidate_labels(self, meta.get('labels', {}), meta['namespace'])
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
            'route_failures': kube_sleep.route_failures(observed), 'setup_events': setup})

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
