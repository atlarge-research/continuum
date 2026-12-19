"""Scheduler-managed sleep Jobs with UID-bound Kubernetes and CRI cleanup."""

# Reuse the maintained guest transport and exact UID and deletion contracts.
# pylint: disable=protected-access
from dataclasses import dataclass, field
import re
import time
from urllib.parse import urlencode

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared
from resource_manager.owned_plan import ModuleInvocation

NODE_PIN = 'f243cb4940e2d8c967099280bb15884e0c19abf0dcfe5dacb0b4a12339a864d6'
MANIFEST_PIN = '6ae44bed6eff011129a13222b82913975762e978499bd234aeac18061ff08f4d'
CLEANUP_PHASE_SECONDS = 150
PAGE_BYTES = 2 * 1024 * 1024
JOB_API = '/apis/batch/v1/namespaces/default/jobs/'


@dataclass(frozen=True)
class SleepImage:
    """The recovered shell command and the cache run that must finish before measurement."""

    command: tuple[str, ...]
    cache_seconds: int
    cache_output: bytes


# Keep the exact Cmd of the recovered amd64 image, including its spaces.
REDPLANET = SleepImage(
    ('sh', '-c', "    echo 'Start the application';     sleep ${SLEEP_TIME};     "
                 "echo 'End the application';     "),
    30, b'Start the application\nEnd the application\n')


def planned_scope(experiment, plan, *, descriptor, runtime, memory, cores=8):
    """Admit a fresh exact two-guest topology with the supported stock scheduler settings."""
    selection = experiment.benchmark
    require(selection is not None and selection.descriptor.name == descriptor.name,
            'Expected '+descriptor.name+' benchmark')
    validated = descriptor.resolve_options(selection.config, descriptor.name, 'config')
    image_pin = validated['image_pins']['worker']
    provider = experiment.provider.config
    require(experiment.provider.descriptor.name == 'qemu'
            and provider.get('cpu_pin') is True and provider.get('delete_on_exit') is True
            and provider.get('guest_release') == '22.04' and not provider.get('netperf', False)
            and not provider.get('external_physical_machines')
            and not experiment.infrastructure.network.emulation
            and experiment.run.required_prior_phase is None
            and not experiment.run.prepare_for_resume, 'Expected fresh pinned Jammy QEMU')
    resources = experiment.infrastructure.resources
    require(len(resources) == 2 and all(vm.tier == 'cloud' and vm.spec.cores == cores
            and vm.spec.cpu_quota == 1 for vm in resources),
            'Expected two full-quota cloud VMs with the selected core count')
    controller, = (vm for vm in resources if vm.tags.get('role') == 'controller')
    worker, = (vm for vm in resources if vm.tags.get('role') == 'worker')
    require((controller.spec.memory_gb, worker.spec.memory_gb) == memory,
            'Unexpected sleep benchmark VM memory')
    software, = experiment.software
    options = software.config
    default = 'devmapper' if runtime == 'kata-fc' else 'overlayfs'
    node = options.get('node_artifact', {})
    participants = {controller.vm_id, worker.vm_id}
    require(software.descriptor.name == 'kube_kata'
            and options.get('runtime') == runtime
            and options.get('runtime_filesystem') == validated.get('runtime_filesystem', default)
            and options.get('kube_version') == 'v1.27.0' and options.get('cache_worker') is True
            and options.get('resource_metrics') == {'kubelet_insecure_tls': True}
            and 'pod_capacity' not in options and 'clock_witness' not in options
            and (node.get('sha256'), node.get('manifest_sha256')) == (NODE_PIN, MANIFEST_PIN)
            and set(software.assigned_vm_ids) == set(selection.assigned_vm_ids) == participants,
            'Expected the pinned stock Kata installation with official Metrics Server')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    action, = phase.actions
    require(action.owner.kind == ModuleKind.BENCHMARK and action.owner.id == selection.id
            and action.owner_type == descriptor.name
            and isinstance(action.action, ModuleInvocation)
            and action.action.participant_capability is None
            and set(action.action.vm_ids) == participants, 'Unexpected sleep benchmark invocation')
    image, = phase.images
    owner = 'benchmark.stage:'+selection.id
    require(image.owner == owner and image.role == 'worker'
            and image.target_vm_ids == (worker.vm_id,)
            and image.platform == 'linux/amd64' and image.source_ref == image_pin['source_ref']
            and image.expected_config_digest == image_pin['config_digest'],
            'Unexpected sleep workload image target')
    return owner, controller.vm_id, worker.vm_id, {'worker': image}


def local_bindings(experiment, plan, deployment, staged, forwards, *, directory, scope):
    """Match the exact worker image and both guests to the same admitted owner."""
    require(re.fullmatch(r'[0-9a-f]{32}', directory.name), 'Invalid invocation token')
    owner, controller, worker, declarations = scope
    guests, bound = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                        owner, declarations)
    require(guests[controller].owner_id == guests[worker].owner_id == 'local'
            and guests[controller].owner_login == guests[worker].owner_login,
            'Sleep controller and worker must share one local owner')
    return guests[controller], guests[worker], bound['worker']


def job(name, labels, worker, reference, *, runtime, pods, seconds, deadline):
    """Run the pinned command on one worker without resource requests or retries."""
    spec = {
        'restartPolicy': 'Never',
        'affinity': {'nodeAffinity': {
            'requiredDuringSchedulingIgnoredDuringExecution': {
                'nodeSelectorTerms': [{'matchFields': [{
                    'key': 'metadata.name', 'operator': 'In', 'values': [worker]}]}]}}},
        'containers': [{'name': 'empty', 'image': reference, 'imagePullPolicy': 'Never',
                        'env': [{'name': 'SLEEP_TIME', 'value': str(seconds)}]}],
    }
    if runtime != 'runc':
        spec['runtimeClassName'] = runtime
    return {'apiVersion': 'batch/v1', 'kind': 'Job',
            'metadata': {'namespace': 'default', 'name': name, 'labels': labels},
            'spec': {'completions': pods, 'parallelism': pods, 'backoffLimit': 0,
                     'activeDeadlineSeconds': deadline,
                     'template': {'metadata': {'labels': labels}, 'spec': spec}}}


def check_sleep(record, seconds, *, image=REDPLANET):
    """Match the actual command and both environment sources for either Job."""
    config = record['info']['config']
    process = record['info']['runtimeSpec']['process']
    values = [e for e in process['env'] if e.startswith('SLEEP_TIME=')]
    require(process['args'] == list(image.command) and values == ['SLEEP_TIME='+seconds]
            and [e['value'] for e in config['envs'] if e['key'] == 'SLEEP_TIME'] == [seconds],
            'Effective sleep command differs')


def check_attempt(native, runtime):
    """Match the first application or sandbox instance and its effective CRI options."""
    require(integer(native['status']['metadata']['attempt']) == 0, 'Unexpected CRI attempt')
    options = native['info']['runtimeOptions']
    if runtime == 'runc':
        require(isinstance(options, dict) and set(options) == {'systemd_cgroup'}
                and options['systemd_cgroup'] is True, 'Sleep runc options differ')
    else:
        require(options is None, 'Sleep Kata options differ')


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
        page = decode(raw)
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
            'Foreign sleep Job UID or labels')
    return metadata['uid']


def check_controller(meta, name, uid):
    """Match the stock Job selector and both sets of Kubernetes 1.27 controller labels."""
    require(shared._matches_labels(meta, {
        'controller-uid': uid, 'job-name': name, 'batch.kubernetes.io/controller-uid': uid,
        'batch.kubernetes.io/job-name': name}), 'Sleep controller labels differ')


def admitted_job(record, expected, uid):
    """Validate the admitted policy without deciding when completion is expected."""
    identifier = job_identity(record, expected, uid)
    actual, wanted = record['spec'], expected['spec']
    require(all(isinstance(actual.get(key), int) and not isinstance(actual[key], bool)
                and actual[key] == wanted[key] for key in
                ('completions', 'parallelism', 'backoffLimit', 'activeDeadlineSeconds'))
            and actual.get('completionMode', 'NonIndexed') == 'NonIndexed'
            and actual['selector'] == {'matchLabels': {
                'batch.kubernetes.io/controller-uid': identifier}}
            and shared._matches_labels(actual['template']['metadata'],
                                       wanted['template']['metadata']['labels']),
            'Sleep Job protocol differs')
    check_controller(actual['template']['metadata'], expected['metadata']['name'], identifier)
    check_pod_spec(actual['template']['spec'], wanted['template']['spec'])
    require(not actual['template']['spec'].get('nodeName'), 'Sleep Job bypassed scheduling')
    return identifier


def check_job(record, expected, uid=None):
    """Require the exact Job to remain active until measurement finishes."""
    identifier = admitted_job(record, expected, uid)
    status = record.get('status', {})
    uncounted = status.get('uncountedTerminatedPods', {})
    terminal = {row['type'] for row in status.get('conditions', []) if row['status'] == 'True'}
    require(not record['metadata'].get('deletionTimestamp') and not record['spec'].get('suspend')
            and not any(status.get(k) or uncounted.get(k) for k in ('failed', 'succeeded'))
            and not terminal & {'Failed', 'Complete', 'Suspended'},
            'Sleep Job is deleting, suspended or terminal')
    return identifier


def check_pod_spec(actual, wanted):
    """Match the selected image, runtime and requested Pod resources."""
    require(('runtimeClassName' in actual) == ('runtimeClassName' in wanted)
            and all(actual.get(key) == wanted.get(key)
                    for key in ('runtimeClassName', 'restartPolicy', 'affinity'))
            and actual.get('schedulerName') == 'default-scheduler'
            and not any(actual.get(key) for key in ('initContainers', 'ephemeralContainers',
                    'hostNetwork', 'hostIPC', 'hostPID', 'overhead'))
            and len(actual['containers']) == 1 and kata.service_account_projection(actual),
            'Sleep Pod template changed')
    container = actual['containers'][0]
    expected = wanted['containers'][0]
    require(all(container.get(key) == value for key, value in expected.items())
            and container.get('resources', {}) == expected.get('resources', {})
            and not any(container.get(key) for key in ('command', 'args', 'envFrom', 'lifecycle')),
            'Sleep Pod application or resources differ')


def owned_pod_uid(pod, request, job_uid):
    """Bind the exact owner independently of admission changes to the Pod spec."""
    metadata = pod['metadata']
    owners = [row for row in metadata.get('ownerReferences', []) if row.get('controller')]
    require(job_uid is not None and metadata.get('namespace') == 'default'
            and shared._matches_labels(metadata, request['metadata']['labels'])
            and len(owners) == 1
            and all(owners[0].get(key) == value for key, value in
                    {'kind': 'Job', 'apiVersion': 'batch/v1', 'name': request['metadata']['name'],
                     'uid': job_uid, 'controller': True}.items()), 'Sleep Pod owner differs')
    return metadata['uid']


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


def cri_inventory(run):
    """Require enough identity to classify each row before checking runtime absence."""
    def read(operation, key):
        raw = run.command(run.worker, ('sudo', '-n', 'crictl', *operation, '-o', 'json'),
                          stream_limit=PAGE_BYTES)
        rows = decode(raw).get(key)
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
            or (run.job_uid is not None and any(
                labels.get(k) == run.job_uid
                for k in ('controller-uid', 'batch.kubernetes.io/controller-uid')))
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
class SleepRun(kata._Run):
    """Keep the live transport and artifact sequence across separately owned Jobs."""

    name: str = field(init=False)
    labels: dict = field(init=False)
    request: dict = field(init=False)
    cleanup_role: str = field(init=False)
    pod_names: dict = field(init=False)
    app_ids: dict = field(init=False)
    sids: set = field(init=False)
    cids: set = field(init=False)

    def __post_init__(self):
        self.worker_name = shared._hostname(self.worker)
        self.attempted = False
        self.class_uid = None
        self.job_uid = None

    def _select_job(self, request, *, cleanup_role='cleanup.json'):
        """Change Job only after proof of teardown, preserving the invocation token."""
        meta = request['metadata']
        require(not self.attempted and meta['labels']['continuum.io/run'] == self.directory.name,
                'Cannot replace an active or foreign sleep Job')
        self.name, self.labels = meta['name'], meta['labels']
        self.request, self.cleanup_role = request, cleanup_role
        self.job_uid = None
        self.pod_names, self.app_ids = {}, {}
        self.sids, self.cids = set(), set()

    def raw(self, route):
        """Run a bounded controller-side raw API GET."""
        return self.command(self.controller, ('/usr/bin/kubectl', '--namespace=default',
            '--request-timeout=10s', 'get', '--raw', route), stream_limit=PAGE_BYTES)

    def pods(self):
        """Include any earlier phase still present under this invocation token."""
        return list_pods(self.raw, '/api/v1/namespaces/default/pods',
                         labelSelector='continuum.io/run='+self.directory.name)

    def assigned(self):
        """List assigned work across namespaces on the exact worker."""
        return list_pods(self.raw, '/api/v1/pods',
                         fieldSelector='spec.nodeName='+self.worker_name)

    def get_job(self, *, identity_only=False):
        """Read the exact Job and optionally validate its running workload contract."""
        raw = self.kube('get', 'job', self.name, '--ignore-not-found', '-o', 'json')
        if not raw.strip():
            return None
        record = decode(raw)
        if identity_only:
            return job_identity(record, self.request, self.job_uid)
        check_job(record, self.request, self.job_uid)
        return record

    def create(self):
        """Record ownership from atomic creation before checking the admitted Job policy."""
        require(not self.attempted and self.job_uid is None
                and self.get_job() is None and not self.pods()[0],
                'Sleep invocation already exists')
        record = self._submit()
        check_job(record, self.request, self.job_uid)

    def _submit(self):
        """Keep the confirmed UID even if a later clock or admission check fails."""
        self.attempted = True
        raw = self.kube('create', '-f', '-', '-o', 'json', payload=canonical_json(self.request))
        record = decode(raw)
        self.job_uid = job_identity(record, self.request)
        return record

    def _remember_pod(self, pod):
        """Keep verified identities for delayed events and cleanup across both Pod lists."""
        uid = owned_pod_uid(pod, self.request, self.job_uid)
        name = pod['metadata']['name']
        require(isinstance(name, str) and shared._NAME.fullmatch(name)
                and self.pod_names.setdefault(uid, name) == name,
                'Sleep Pod name changed for a known UID')

    def _check_pod(self, pod):
        """Check scheduler placement and keep the first reported application identity."""
        check_controller(pod['metadata'], self.name, self.job_uid)
        spec, status = pod['spec'], pod['status']
        require(spec.get('nodeName') in (None, '', self.worker_name)
                and (not status.get('hostIP') or status['hostIP'] == self.worker.ip),
                'Sleep Pod placement differs')
        check_pod_spec(spec, self.request['spec']['template']['spec'])
        containers = status.get('containerStatuses', [])
        require(len(containers) <= 1, 'Multiple sleep application statuses')
        for row in containers:
            require(row['name'] == 'empty'
                    and all(not row.get(k) or row[k] in (self.reference, self.config_digest)
                            for k in ('image', 'imageID')), 'Sleep Pod image differs')
            uid, cid = pod['metadata']['uid'], row.get('containerID')
            if cid:
                require(self.app_ids.setdefault(uid, cid) == cid, 'Sleep Pod container changed')

    def inventory(self):
        """Track all owned generations and return the currently visible objects."""
        return self._track(*cri_inventory(self))

    def _track(self, sandboxes, containers):
        sids, cids = owned_cri(self, sandboxes, containers)
        self.sids.update(sids)
        self.cids.update(cids)
        return ([row for row in sandboxes if row['id'] in sids],
                [row for row in containers if row['id'] in cids])

    def _now(self):
        return time.monotonic()

    def _pause(self, seconds):
        time.sleep(seconds)

    def _delete_job(self):
        if self.get_job(identity_only=True) is None:
            return None
        return self.kube('delete', '--raw', JOB_API+self.name, '-f', '-',
                         payload=canonical_json(shared._delete_options(self.job_uid)))

    def cleanup(self):
        """Delete only the confirmed UID and prove absence in the API and native runtime."""
        if not self.attempted:
            return 'not_started'
        require(self.job_uid is not None, 'Atomic sleep create was unconfirmed')
        # Pending Pods can be assigned while the Job is being removed. Give the
        # last runtime objects a bounded wait after the API first looks empty.
        waiting_for_cri = False
        self.phase_deadline = self._now()+CLEANUP_PHASE_SECONDS
        try:
            self._delete_job()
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
                    self.save(self.cleanup_role, canonical_json({
                        'job_uid': self.job_uid, 'pod_uids': sorted(self.pod_names),
                        'sandbox_ids': sorted(self.sids), 'container_ids': sorted(self.cids),
                        'pod_list_resource_version': version, 'absent': True}))
                    self.attempted = False
                    return 'succeeded'
                self._pause(min(2, remaining))
            raise TimeoutError('Sleep Job, Pod and CRI teardown is unverified')
        finally:
            self.phase_deadline = None
