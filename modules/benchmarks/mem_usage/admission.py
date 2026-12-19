"""Check guest identities and per-worker headroom for cached sleep Jobs."""

# Keep the deployment's Kubernetes name and canonical UID validation.
# pylint: disable=protected-access
from ipaddress import IPv4Network
from itertools import combinations
from uuid import UUID

from input.configuration.image_requirements import verified_image_ref
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_headroom
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.mem_usage import bindings, measurement
from modules.software.kubernetes.runtime_assets import check_cri_image


def software_image(experiment, plan, role):
    """Select the pinned sandbox or collector image for its exact guest set."""
    software, = experiment.software
    phase, = (p for p in plan.phases if p.phase == 'software')
    owner = 'software.module:'+software.id
    image, = (i for i in phase.images if i.owner == owner and i.role == role)
    pin = software.config['image_pins'][role]
    resources = experiment.infrastructure.resources
    targets = {'pause': tuple(vm.vm_id for vm in resources),
               'jaeger': tuple(vm.vm_id for vm in resources if vm.tags.get('role') == 'worker')}
    require(image.target_vm_ids == targets[role] and image.platform == 'linux/amd64'
            and image.source_ref == pin['source_ref']
            and image.expected_config_digest == pin['config_digest'],
            f'Memory {role} image declaration differs')
    return image


def staged_image(declaration, staged, registry):
    """Match the software binding and actual loopback destination, including shared mode."""
    key = declaration.owner, declaration.role
    image, = (item for item in staged if key in item.bindings)
    ref = verified_image_ref((declaration,), {image.local_name: image.immutable_ref},
                             registry.guest_authority, *key,
                             mapped_repository=registry.destination(declaration))
    require(image.identity.manifest_digest == declaration.source_manifest_digest
            and image.identity.config_digest == declaration.expected_config_digest
            and image.identity.platform == declaration.platform,
            f'Memory {declaration.role} staged image differs')
    return ref


def kata_inputs(experiment, plan, staged, registry):
    """Pin installed executables and the software owner's worker-side Jaeger image."""
    software, = experiment.software
    if software.config['runtime'] == 'runc':
        return {}, '', ''
    image = software_image(experiment, plan, 'jaeger')
    reference = staged_image(image, staged, registry)
    hashes = kata.archive_hashes(kata.verify_archive(software.config['kata_artifact']))
    if software.config['runtime'] == 'kata-fc':
        hashes[kata.FC_EXECUTABLE] = kata.FIRECRACKER_SHA256
    return hashes, image.owner, reference


def _runtime_class(run):
    """Check the cluster-wide selection once per Node list."""
    current = decode(run.kube('get', 'runtimeclass', run.runtime, '-o', 'json'))
    meta = current['metadata']
    uid = meta['uid']
    require(current['apiVersion'] == 'node.k8s.io/v1' and current['kind'] == 'RuntimeClass'
            and meta['name'] == current['handler'] == run.runtime
            and shared._uid(uid) and UUID(uid).int and run.class_uid in (None, uid)
            and not meta.get('deletionTimestamp')
            and not current.get('overhead') and not current.get('scheduling'),
            'Memory RuntimeClass differs')
    run.class_uid = uid


def _check_kata(run, worker):
    """Keep the original hypervisor configuration and collector across both Jobs."""
    require(run.command(worker.guest, ('sudo', '-n', '/usr/bin/test', '-c', '/dev/kvm')) == b'',
            'KVM device check differs')
    path = kata.FC_CONFIG if run.runtime == 'kata-fc' else kata.CONFIG
    raw = run.command(worker.guest, ('sudo', '-n', 'cat', path))
    digest = kata.configuration_digest(raw, run.runtime, snapshotter=run.snapshotter)
    require(worker.configuration in (None, digest), 'Kata configuration changed')
    worker.configuration = digest
    worker.collector_id = kata.read_collector(run, worker.guest, worker.collector_id)


def _node(guest, node, size):
    """Bind the QEMU guest UUID in live runs and retain each observed identity."""
    meta, status = node['metadata'], node['status']
    info = status['nodeInfo']
    conditions = status['conditions']
    flags = {row['type']: row['status'] for row in conditions}
    require(node['kind'] == 'Node' and node['apiVersion'] == 'v1'
            and not meta.get('deletionTimestamp')
            and len(flags) == len(conditions) and flags['Ready'] == 'True'
            and all(flags[k] == 'False' for k in
                    ('NetworkUnavailable', 'MemoryPressure', 'DiskPressure', 'PIDPressure'))
            and [a['address'] for a in status['addresses']
                 if a['type'] == 'InternalIP'] == [guest.ip],
            'Memory Node changed or not Ready')
    require(all(shared._uid(key) and UUID(key).int
                for key in (meta['uid'], info['systemUUID'], info['bootID']))
            and info['systemUUID'] == guest.uuid,
            'Memory guest identity differs')
    capacity = status['capacity']
    memory = kube_headroom.quantity(capacity['memory'], 'memory')
    # Allow for guest kernel reservations, as in the original 60–64 GiB range.
    expected = size.memory_gib*1024**3
    require(capacity['cpu'] == str(size.cores) and expected*15//16 <= memory <= expected
            and info['architecture'] == 'amd64' and info['operatingSystem'] == 'linux'
            and info['osImage'].startswith('Ubuntu 22.04')
            and info['kubeletVersion'] == info['kubeProxyVersion']
            == 'v1.27.0-16+1b4ffff113e941.r03corr1'
            and info['containerRuntimeVersion'] == 'containerd://1.7.27',
            'Memory guest sizing or software differs')
    return {'uid': meta['uid'], 'info': info, 'memory_bytes': int(memory),
            'pod_cidr': node['spec']['podCIDR']}


def nodes(run):
    """Join the exact controller and worker set to live Nodes on every admission."""
    body = decode(run.kube('get', 'nodes', '-o', 'json'))
    guests = [run.controller, *(worker.guest for worker in run.workers.values())]
    count = len(guests)
    by_name = {row['metadata']['name']: row for row in body['items']}
    require(body['apiVersion'] == 'v1' and body['kind'] == 'List'
            and len(body['items']) == len(by_name) == count
            and {shared._hostname(guest) for guest in guests} == by_name.keys()
            and all(name == shared._hostname(worker.guest) for name, worker in run.workers.items()),
            'Sleep Node list differs')
    values = {g.vm_id: _node(g, by_name[shared._hostname(g)], run.size) for g in guests}
    pools = [IPv4Network(node['pod_cidr']) for node in values.values()]
    require(len(values) == len({g.ip for g in guests}) == count
            and len({node['uid'] for node in values.values()}) == count
            and all(len({node['info'][key] for node in values.values()}) == count
                    for key in ('bootID', 'systemUUID'))
            and not any(a.overlaps(b) for a, b in combinations(pools, 2))
            and (not run.node_identities or run.node_identities == values),
            'Sleep Node identities changed or overlap')
    run.node_identities = values
    for name, worker in run.workers.items():
        node = by_name[name]
        worker.boot = values[worker.guest.vm_id]['info']['bootID']
        raw = run.command(worker.guest, ('/usr/bin/cat', '/proc/sys/kernel/random/boot_id'))
        require(raw == (worker.boot+'\n').encode(), 'Sleep worker rebooted')
        require(not node['spec'].get('unschedulable')
                and node['status']['capacity']['pods'] == node['status']['allocatable']['pods']
                == '110', 'Worker is unschedulable or stock slots differ')
        if len(run.workers) > 1:
            require(node['metadata']['labels']['kubernetes.io/hostname'] == name,
                    'Worker topology label differs')
    if run.runtime != 'runc':
        _runtime_class(run)
        for worker in run.workers.values():
            _check_kata(run, worker)
    return by_name


def _capacity(run, name, worker, node, pause):
    config = decode(run.raw('/api/v1/nodes/'+name+'/proxy/configz'))['kubeletconfig']
    require(integer(config['maxPods']) == 110 and integer(config.get('podsPerCore', 0)) == 0,
            'Kubelet stock slots differ')
    bindings.route(run, worker.guest, pause)
    assigned, version = run.assigned(name)
    require(all(pod['spec']['nodeName'] == name for pod in assigned), 'Worker assignment differs')
    checked = kube_headroom.for_worker(node, assigned, run.size)
    memory = run.command(worker.guest, ('/usr/bin/cat', '/proc/meminfo')).decode()
    total = measurement.memory_kib(memory, 'MemTotal')
    require(total*1024 == run.node_identities[worker.guest.vm_id]['memory_bytes']
            and measurement.memory_kib(memory, 'MemAvailable')*1024 >= run.size.request_bytes,
            'Worker memory or current headroom differs')
    return {'boot_id': worker.boot, 'worker': name, 'total_kib': total,
            'worker_list_version': version, 'background_pods': len(assigned),
            'free_addresses': checked['cni_free_addresses'],
            'demand_with_allowance': checked['required_requests']}


def headroom(run, pause, role):
    """Require room for both Jobs independently on every assigned worker."""
    current = nodes(run)
    records = {name: _capacity(run, name, worker, current[name], pause)
               for name, worker in run.workers.items()}
    document = next(iter(records.values())) if len(records) == 1 else {'workers': records}
    run.save(role, canonical_json(document))
    return records


def pull(run, worker):
    """Pre-pull the exact digest on the worker, then check image and original shell command."""
    raw = run.command(worker.guest, ('sudo', '-n', 'crictl', 'pull', run.reference), timeout=120)
    require(raw == f'Image is up to date for {run.config_digest}\n'.encode(),
            'Sleep image pull acknowledgement differs')
    image = decode(run.command(worker.guest,
                   ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', run.reference)))
    check_cri_image(image, run.reference, run.config_digest)
    config = image['info']['imageSpec']['config']
    require(config.get('Cmd') == list(run.sleep_image.command) and not config.get('Entrypoint'),
            'Sleep image command differs')
    return image['status']['id']
