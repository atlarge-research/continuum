"""Admission and identity checks for paired memory windows on one worker."""

# Keep the deployment's Kubernetes name and canonical UID validation.
# pylint: disable=protected-access
from uuid import UUID

from input.configuration.image_requirements import verified_image_ref
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kube_headroom
from modules.benchmarks.analysis import decode, integer, require
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.mem_usage import bindings, measurement
from modules.software.kubernetes.runtime_assets import check_cri_image


def pause_image(experiment, plan):
    """Select the pinned sandbox image from the same two-node software plan."""
    software, = experiment.software
    phase, = (p for p in plan.phases if p.phase == 'software')
    owner = 'software.module:'+software.id
    image, = (i for i in phase.images if i.owner == owner and i.role == 'pause')
    pin = software.config['image_pins']['pause']
    require(image.target_vm_ids == (1, 2) and image.platform == 'linux/amd64'
            and image.source_ref == pin['source_ref']
            and image.expected_config_digest == pin['config_digest'],
            'Memory sandbox image declaration differs')
    return image


def staged_pause(declaration, staged, registry):
    """Match the software binding and actual loopback destination, including shared mode."""
    key = declaration.owner, declaration.role
    image, = (item for item in staged if key in item.bindings)
    ref = verified_image_ref((declaration,), {image.local_name: image.immutable_ref},
                             registry.guest_authority, *key,
                             mapped_repository=registry.destination(declaration))
    require(image.identity.manifest_digest == declaration.source_manifest_digest
            and image.identity.config_digest == declaration.expected_config_digest
            and image.identity.platform == declaration.platform,
            'Memory sandbox staged image differs')
    return ref


def _node(guest, node):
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
            and info['systemUUID'] == getattr(guest, 'uuid', info['systemUUID']),
            'Memory guest identity differs')
    capacity = status['capacity']
    memory = kube_headroom.quantity(capacity['memory'], 'memory')
    require(capacity['cpu'] == '8' and 60*1024**3 <= memory <= 64*1024**3
            and info['architecture'] == 'amd64' and info['operatingSystem'] == 'linux'
            and info['osImage'].startswith('Ubuntu 22.04')
            and info['kubeletVersion'] == info['kubeProxyVersion']
            == 'v1.27.0-16+1b4ffff113e941.r03corr1'
            and info['containerRuntimeVersion'] == 'containerd://1.7.27',
            'Memory guest sizing or software differs')
    return {'uid': meta['uid'], 'info': info, 'memory_bytes': int(memory),
            'pod_cidr': node['spec']['podCIDR']}


def nodes(run):
    """Check both nodes on each admission, without requesting a RuntimeClass for runc."""
    body = decode(run.kube('get', 'nodes', '-o', 'json'))
    require(body['apiVersion'] == 'v1' and body['kind'] == 'List' and len(body['items']) == 2,
            'Memory Node list differs')
    values = {}
    for guest in (run.controller, run.worker):
        node, = (n for n in body['items'] if n['metadata']['name'] == shared._hostname(guest))
        values[guest.vm_id] = _node(guest, node)
    first, last = values[run.controller.vm_id], values[run.worker.vm_id]
    require(first['uid'] != last['uid']
            and all(first['info'][k] != last['info'][k] for k in ('systemUUID', 'bootID'))
            and (not run.node_identities or run.node_identities == values),
            'Memory Node identities changed or overlap')
    run.node_identities = values
    run.boot = last['info']['bootID']
    boot = run.command(run.worker, ('/usr/bin/cat', '/proc/sys/kernel/random/boot_id'))
    require(boot == (run.boot+'\n').encode(), 'Memory worker rebooted')
    worker, = (n for n in body['items'] if n['metadata']['name'] == run.worker_name)
    require(not worker['spec'].get('unschedulable')
            and worker['status']['capacity']['pods']
            == worker['status']['allocatable']['pods'] == '110',
            'Worker is unschedulable or stock slots differ')
    return worker


def headroom(run, pause, role):
    """Reserve conservative capacity on an stock worker, never in the Job."""
    node = nodes(run)
    config = decode(run.raw('/api/v1/nodes/'+run.worker_name+'/proxy/configz'))['kubeletconfig']
    require(integer(config['maxPods']) == 110 and integer(config.get('podsPerCore', 0)) == 0,
            'Kubelet stock slots differ')
    bindings.route(run, pause)
    assigned, version = run.assigned()
    require(all(pod['spec']['nodeName'] == run.worker_name for pod in assigned),
            'Worker assignment differs')
    checked = kube_headroom.for_hundred(node, assigned)
    memory = run.command(run.worker, ('/usr/bin/cat', '/proc/meminfo')).decode()
    total = measurement.memory_kib(memory, 'MemTotal')
    require(total*1024 == run.node_identities[run.worker.vm_id]['memory_bytes']
            and measurement.memory_kib(memory, 'MemAvailable')*1024 >= kube_headroom.MEMORY_BYTES,
            'Worker memory or current headroom differs')
    run.save(role, canonical_json({'boot_id': run.boot, 'worker': run.worker_name,
        'total_kib': total, 'worker_list_version': version,
        'background_pods': len(assigned), 'free_addresses': checked['cni_free_addresses'],
        'demand_with_allowance': checked['required_requests']}))
    return total


def pull(run):
    """Pre-pull the exact digest on the worker, then check image and original shell command."""
    raw = run.command(run.worker, ('sudo', '-n', 'crictl', 'pull', run.reference), timeout=120)
    require(raw == f'Image is up to date for {run.config_digest}\n'.encode(),
            'Memory image pull acknowledgement differs')
    image = decode(run.command(run.worker,
                   ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', run.reference)))
    check_cri_image(image, run.reference, run.config_digest)
    config = image['info']['imageSpec']['config']
    require(config.get('Cmd') == bindings.COMMAND and not config.get('Entrypoint'),
            'Memory image command differs')
    return image['status']['id']
