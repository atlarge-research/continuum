"""Fresh KubeEdge software execution on exact admitted cloud and edge guests."""

from pathlib import Path
import json
import re
import time
from uuid import uuid4

from infrastructure.orchestration_schema import guest_login_name
from infrastructure.qemu.qemu import BaseRecipe
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.software.kubeedge.descriptor import CLUSTER_PLAYBOOK, REGISTRY_PLAYBOOK
from modules.software.kubeedge.runtime_assets import EDGECORE_SHA256, prepare_assets
from modules.software.kubernetes.runtime import base_recipe as stock_base_recipe
from modules.software.kubernetes.runtime_assets import (
    check_containerd_config, check_cri_image, check_pause_container, ready_sandbox_ids,
)
from modules.software.phase_execution import retained_query
from resource_manager.kubernetes.kubernetes import check_scoped_nodes, wait_for_scoped_cluster


_COMPONENTS = {
    'cloudcore': {'containers': {'cloudcore': 'cloudcore'}},
    'cloud-iptables-manager': {'containers': {'iptables-manager': 'iptables-manager'}},
    'edge-eclipse-mosquitto': {'containers': {'edge-eclipse-mosquitto': 'mosquitto'}},
    'kube-proxy': {'containers': {'kube-proxy': 'kube-proxy'}},
    'coredns': {'containers': {'coredns': 'coredns'}},
    'kube-flannel-ds': {
        'containers': {'kube-flannel': 'flannel'},
        'initContainers': {'install-cni': 'flannel', 'install-cni-plugin': 'flannel-cni-plugin'},
    },
}


def preflight(experiment, plan, selection, actions):
    """Reject incomplete or altered module actions and image obligations before effects."""
    if (selection.config['kube_version'] != 'v1.27.0'
        or experiment.provider.config.get('guest_release') != '22.04'):
        raise ValueError('Fresh KubeEdge requires explicit Jammy and pinned Kubernetes v1.27.0')
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    selection.descriptor.placement_tags(resources, selection.config)
    if len(actions) != 2 or any(
        entry.action.playbook != path or entry.action.vm_ids != selection.assigned_vm_ids
        or entry.action.extra_vars != {}
        for entry, path in zip(actions, (REGISTRY_PLAYBOOK, CLUSTER_PLAYBOOK))
    ):
        raise ValueError('KubeEdge requires its two exact scoped actions')
    phase, = (row for row in plan.phases if row.phase == 'software')
    actual = tuple(row for row in phase.images if row.owner == 'software.module:'+selection.id)
    expected = selection.descriptor.plan_images(
        selection, 'software.module:'+selection.id, resources, actions)
    if sorted(actual, key=lambda row: row.role) != sorted(expected, key=lambda row: row.role):
        raise ValueError('KubeEdge requires its complete stock and edge image obligations')


def base_recipe(selection, registry_authority):
    """Reuse the stock package cohort and the retained KubeEdge prerequisite role."""
    stock = stock_base_recipe(selection, registry_authority)
    return BaseRecipe((
        'playbooks/resource_manager/kubeedge_base_install.yml',
        'playbooks/infrastructure/common_base_install.yml',
    ), {**stock.variables, 'continuum_scoped_kubeedge': True})


def _inventory(context, assets):
    groups, names, controller = {}, {}, None
    for resource, guest in context.targets:
        hostname = guest.name.replace('_', '')
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', hostname) or hostname in names:
            raise ValueError('Invalid or duplicate KubeEdge guest hostname')
        names[hostname] = guest
        group = 'cloudcontroller' if resource.tier == 'cloud' else 'edges'
        if group == 'cloudcontroller':
            if controller is not None:
                raise ValueError('KubeEdge requires exactly one controller')
            controller = guest
        elif resource.tier != 'edge':
            raise ValueError('KubeEdge assignment contains a foreign tier')
        groups.setdefault(group, {'hosts': {}})['hosts']['vm_'+str(guest.vm_id)] = {
            'ansible_host': guest.ip, 'ansible_user': guest_login_name(guest.name),
            'ansible_ssh_private_key_file': str(context.ssh_key),
        }
    if controller is None or 'edges' not in groups:
        raise ValueError('KubeEdge requires its controller and edges')
    token = 'kubeedge-'+uuid4().hex
    variables = {
        'continuum_scoped_kubeedge': True, 'continuum_registry_ip': assets.authority,
        'continuum_scoped_kubeedge_token_file': str(context.scratch/token),
        'continuum_scoped_kubeedge_guest_token_file': '/tmp/'+token,
        'continuum_scoped_flannel_manifest': assets.flannel_manifest,
        'continuum_scoped_flannel_path': '/tmp/'+token+'-flannel.yml',
        'rm_kubeedge_cloudcore_cloud_ip': controller.ip,
        'rm_kubeedge_edge_join_cloud_ip': controller.ip,
        'rm_kubeedge_cloudcore_username': '{{ ansible_user }}',
        'rm_containerd_setup_registry_ip': assets.authority,
        'rm_containerd_setup_pause_image': assets.image('pause').immutable_ref,
        'rm_containerd_setup_config_src': str(
            Path(__file__).resolve().parents[3]/'resource_manager/kubernetes/cloud/config.toml'),
    }
    return {'all': {'children': groups, 'vars': variables}}, controller, names


def _verify_images(context, assets, query, *, pull):
    """Check only declared images on each authorized guest, including installer images."""
    for _resource, guest in context.targets:
        config = json.loads('\n'.join(query(guest, ('sudo', '-n', 'crictl', 'info'))))
        check_containerd_config(config, assets.authority, assets.image('pause').immutable_ref)
        for image in assets.images:
            if guest.vm_id not in image.vm_ids:
                continue
            if pull:
                query(guest, ('sudo', '-n', 'crictl', 'pull', image.alias), timeout=120)
            actual = json.loads('\n'.join(query(guest, (
                'sudo', '-n', 'crictl', 'inspecti', '-o', 'json', image.alias))))
            check_cri_image(actual, image.immutable_ref, image.config_digest)


def _verify_ready(assets, query, controller, names):
    """Verify edgecore's own node version instead of treating it as an ordinary kubelet."""
    arguments = ('kubectl', '--request-timeout=10s', 'get', 'nodes', '-o', 'json')
    wait_for_scoped_cluster(lambda: (query(controller, arguments), []),
                            {name: guest.ip for name, guest in names.items()}, attempts=60)
    nodes = json.loads('\n'.join(query(controller, arguments)))
    check_scoped_nodes(nodes, {name: guest.ip for name, guest in names.items()})
    for node in nodes['items']:
        guest = names[node['metadata']['name']]
        if query(guest, ('sha256sum', '/usr/local/bin/keadm')) != [
            'af36b787e02f1a9dd355ecfeb25fc3eb9a1ab212df43fdc7b343ca20e435ecf4  '
            '/usr/local/bin/keadm',
        ]:
            raise ValueError('KubeEdge installer binary differs from the verified release')
        expected = 'v1.27.0' if guest == controller else 'v1.31.12-kubeedge-v1.22.0'
        if node['status']['nodeInfo']['kubeletVersion'] != expected:
            raise ValueError('KubeEdge node version differs from its selected implementation')
        if node['status']['nodeInfo']['containerRuntimeVersion'] != 'containerd://1.7.27':
            raise ValueError('KubeEdge container runtime differs from its selected cohort')
        if guest != controller:
            if query(guest, ('systemctl', 'is-active', 'edgecore')) != ['active']:
                raise ValueError('Assigned edgecore service is not active')
            if query(guest, ('sudo', '-n', 'sha256sum', '/usr/local/bin/edgecore')) != [
                EDGECORE_SHA256+'  /usr/local/bin/edgecore',
            ]:
                raise ValueError('Assigned edgecore binary differs from its pinned image')
            public_config = query(guest, (
                'sudo', '-n', 'grep', '-E',
                '^[[:space:]]*(cgroupDriver|containerRuntimeEndpoint|imageServiceEndpoint):',
                '/etc/kubeedge/config/edgecore.yaml',
            ))
            if sorted(line.strip() for line in public_config) != [
                'cgroupDriver: systemd',
                'containerRuntimeEndpoint: unix:///run/containerd/containerd.sock',
                'imageServiceEndpoint: unix:///run/containerd/containerd.sock',
            ]:
                raise ValueError('Assigned edgecore public runtime configuration differs')
    version = json.loads('\n'.join(query(controller, (
        'kubectl', '--request-timeout=10s', 'version', '-o', 'json'))))
    if any(version[key]['gitVersion'] != 'v1.27.0'
           for key in ('clientVersion', 'serverVersion')):
        raise ValueError('KubeEdge controller Kubernetes version differs')
    for namespace in ('kube-system', 'kube-flannel', 'kubeedge'):
        for attempt in range(6):
            try:
                _verify_namespace_pods(query, controller, names, assets, namespace,
                                       node_uids={row['metadata']['name']: row['metadata']['uid']
                                                  for row in nodes['items']})
                break
            except ValueError:
                if attempt == 5:
                    raise
                time.sleep(5)


def _verify_namespace_pods(query, controller, names, assets, namespace, *, node_uids):
    """Bind every provider Pod to an exact node, native owner and admitted image."""
    # Keep the finite API/CRI binding checks together with their raw query sequence.
    # pylint: disable=too-many-locals
    owners, deployments, components = {}, {}, {}
    expected_deployments = {'kube-system': {'coredns'}, 'kube-flannel': set(),
                            'kubeedge': {'cloudcore'}}[namespace]
    expected_daemons = {'kube-system': {'kube-proxy'}, 'kube-flannel': {'kube-flannel-ds'},
                        'kubeedge': {'cloud-iptables-manager', 'edge-eclipse-mosquitto'}}[namespace]
    for kind in ('deployments', 'daemonsets', 'replicasets'):
        listing = json.loads('\n'.join(query(controller, (
            'kubectl', '--request-timeout=10s', 'get', kind, '-n', namespace, '-o', 'json'))))
        for row in listing['items']:
            if kind == 'deployments':
                if row['metadata']['name'] not in expected_deployments:
                    raise ValueError('Unexpected KubeEdge provider Deployment')
                deployments[row['metadata']['uid']] = row['metadata']['name']
            elif kind == 'daemonsets':
                if row['metadata']['name'] not in expected_daemons:
                    raise ValueError('Unexpected KubeEdge provider DaemonSet')
                components[row['metadata']['uid']] = _COMPONENTS[row['metadata']['name']]
            else:
                parent, = row['metadata']['ownerReferences']
                if (parent['kind'] != 'Deployment' or parent.get('controller') is not True
                    or deployments.get(parent['uid']) != parent['name']):
                    raise ValueError('KubeEdge provider ReplicaSet ownership differs')
                components[row['metadata']['uid']] = _COMPONENTS[parent['name']]
            owners[row['metadata']['uid']] = (row['kind'], row['metadata']['name'])
        if (kind == 'deployments' and set(deployments.values()) != expected_deployments
            or kind == 'daemonsets' and {row['metadata']['name'] for row in listing['items']}
            != expected_daemons):
            raise ValueError('Missing KubeEdge provider controllers')
    pods = json.loads('\n'.join(query(controller, (
        'kubectl', '--request-timeout=10s', 'get', 'pods', '-n', namespace, '-o', 'json'))))
    refs = {reference: image for image in assets.images
            for reference in (image.alias, image.immutable_ref)}
    roles, coverage, seen_pods, seen_containers = set(), {}, set(), set()
    sandboxes = {name: set() for name in names}
    native_pod_uids = {}
    for pod in pods['items']:
        guest = names.get(pod['spec'].get('nodeName'))
        if (guest is None or pod['metadata'].get('deletionTimestamp') is not None
            or pod['status'].get('phase') != 'Running'
            or [row['status'] for row in pod['status'].get('conditions', [])
                if row['type'] == 'Ready'] != ['True']):
            raise ValueError('KubeEdge provider Pod is not Ready on an assigned guest')
        owner, = pod['metadata']['ownerReferences']
        pod_uid = pod['metadata']['uid']
        if pod_uid in seen_pods or owner.get('controller') is not True:
            raise ValueError('Duplicate or unowned KubeEdge provider Pod')
        seen_pods.add(pod_uid)
        native_pod_uid = pod_uid
        sandboxes[pod['spec']['nodeName']].add((namespace, pod['metadata']['name']))
        if owner['kind'] == 'Node':
            if (owner['name'] != pod['spec']['nodeName'] or namespace != 'kube-system'
                or node_uids.get(owner['name']) != owner['uid']):
                raise ValueError('KubeEdge static Pod owner differs')
            static = next((role for role in ('kube-apiserver', 'kube-controller-manager',
                                             'kube-scheduler', 'etcd')
                           if pod['metadata']['name'] == role+'-'+owner['name']), None)
            if static is None:
                raise ValueError('Unexpected KubeEdge static Pod component')
            annotations = pod['metadata'].get('annotations', {})
            mirror = annotations.get('kubernetes.io/config.mirror', '')
            if (not isinstance(mirror, str) or not re.fullmatch('[0-9a-f]{32}', mirror)
                or annotations.get('kubernetes.io/config.hash') != mirror
                or annotations.get('kubernetes.io/config.source') != 'file'):
                raise ValueError('KubeEdge static mirror Pod identity differs')
            native_pod_uid = mirror
            expected_components = {'containers': {static: static}}
        elif (owner['kind'] not in {'DaemonSet', 'ReplicaSet'}
              or owners.get(owner['uid']) != (owner['kind'], owner['name'])):
            raise ValueError('KubeEdge provider Pod controller identity differs')
        else:
            expected_components = components[owner['uid']]
        if native_pod_uid in native_pod_uids.values():
            raise ValueError('Duplicate KubeEdge native Pod identity')
        native_pod_uids[pod_uid] = native_pod_uid
        for section, status_section in (('containers', 'containerStatuses'),
                                         ('initContainers', 'initContainerStatuses')):
            statuses = {row['name']: row for row in pod['status'].get(status_section, [])}
            if (len(statuses) != len(pod['status'].get(status_section, []))
                or set(statuses) != {row['name'] for row in pod['spec'].get(section, [])}):
                raise ValueError('KubeEdge provider container status coverage differs')
            if set(statuses) != set(expected_components.get(section, {})):
                raise ValueError('KubeEdge controller component coverage differs')
            for container in pod['spec'].get(section, []):
                image = refs.get(container['image'])
                status = statuses.get(container['name'])
                if (image is None or image.role != expected_components[section][container['name']]
                    or guest.vm_id not in image.vm_ids or status is None
                    or status['restartCount'] != 0):
                    raise ValueError('KubeEdge provider container image or placement differs')
                terminal = status['state'].get('terminated', {})
                if (section == 'containers' and status.get('ready') is not True
                    or section == 'initContainers' and terminal.get('exitCode') != 0):
                    raise ValueError('KubeEdge provider container is not healthy')
                identity = status['containerID'].removeprefix('containerd://')
                if (not status['containerID'].startswith('containerd://')
                    or not re.fullmatch('[0-9a-f]{64}', identity) or identity in seen_containers):
                    raise ValueError('KubeEdge native container identity is malformed')
                seen_containers.add(identity)
                if section == 'initContainers':
                    if (container.get('restartPolicy') is not None
                        or terminal.get('reason') != 'Completed'
                        or terminal.get('containerID') != status['containerID']
                        or status.get('imageID') != image.immutable_ref):
                        raise ValueError('KubeEdge completed init identity or image differs')
                    # Completion is API evidence; the past process need not remain in CRI.
                    native = json.loads('\n'.join(query(guest, (
                        'sudo', '-n', 'crictl', 'inspecti', '-o', 'json', image.immutable_ref))))
                    check_cri_image(native, image.immutable_ref, image.config_digest)
                else:
                    native = json.loads('\n'.join(query(guest, (
                        'sudo', '-n', 'crictl', 'inspect', '-o', 'json', identity))))['status']
                    if native['state'] != 'CONTAINER_RUNNING':
                        raise ValueError('KubeEdge native container is not healthy')
                    if (native['id'] != identity
                        or native['labels'].get('io.kubernetes.pod.uid') != native_pod_uid
                        or native['metadata']['name'] != container['name']
                        or native['imageRef'].split('@')[-1] not in {
                            image.config_digest, image.immutable_ref.split('@')[-1]}):
                        raise ValueError('KubeEdge native container binding differs')
                roles.add(image.role)
                coverage.setdefault(image.role, set()).add(guest.vm_id)
    required = {'kube-flannel': {'flannel', 'flannel-cni-plugin'},
                'kubeedge': {'cloudcore', 'iptables-manager', 'mosquitto'},
                'kube-system': {'kube-apiserver', 'kube-controller-manager', 'kube-scheduler',
                                'etcd', 'kube-proxy', 'coredns'}}[namespace]
    if not required <= roles:
        raise ValueError('Missing required KubeEdge provider containers')
    for role in required & {'flannel', 'flannel-cni-plugin', 'cloudcore',
                            'iptables-manager', 'mosquitto'}:
        if coverage[role] != set(assets.image(role).vm_ids):
            raise ValueError('Incomplete KubeEdge per-node provider coverage')
    pause = assets.image('pause')
    for name, expected in sandboxes.items():
        guest = names[name]
        listing = json.loads('\n'.join(query(guest, (
            'sudo', '-n', 'crictl', 'pods', '--namespace', '^'+namespace+'$', '-o', 'json'))))
        for sandbox in ready_sandbox_ids(listing, expected):
            actual = json.loads('\n'.join(query(guest, (
                'sudo', '-n', 'crictl', 'inspectp', '-o', 'json', sandbox))))
            metadata = actual['status']['metadata']
            if not any(native_pod_uids[row['metadata']['uid']] == metadata['uid']
                       and row['metadata']['name'] == metadata['name']
                       and row['metadata']['namespace'] == metadata['namespace']
                       and row['spec']['nodeName'] == name for row in pods['items']):
                raise ValueError('KubeEdge native sandbox Pod identity differs')
            reference = check_pause_container(actual, sandbox, pause.immutable_ref, pause.alias)
            native = json.loads('\n'.join(query(guest, (
                'sudo', '-n', 'crictl', 'inspecti', '-o', 'json', reference))))
            check_cri_image(native, pause.immutable_ref, pause.config_digest)


def prepare(context):
    """Prepare scoped inventories and finite native checks through existing query capture."""
    assets = prepare_assets(context)
    inventory, controller, names = _inventory(context, assets)
    kubeconfig = '/home/'+guest_login_name(controller.name)+'/.kube/config'

    def query(guest, arguments, *, timeout=30):
        if arguments[0] == 'kubectl':
            arguments = ('kubectl', '--kubeconfig='+kubeconfig, *arguments[1:])
        return retained_query(context, guest, arguments, timeout=timeout)

    def after_action(index):
        context.forwards.assert_live()
        if index == 0:
            _verify_images(context, assets, query, pull=True)
        else:
            _verify_ready(assets, query, controller, names)
            _verify_images(context, assets, query, pull=False)

    return PreparedSoftware((inventory, inventory), after_action)


RUNTIME = SoftwareRuntime('kubeedge', preflight, base_recipe, prepare)
