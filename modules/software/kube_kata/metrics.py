"""Optional pinned Metrics Server for the maintained Kata resource CSV workflow."""

from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import time

import yaml

from input.configuration.image_requirements import local_oci_archive_path, verified_image_ref
from modules.software.kubernetes.runtime_assets import check_cri_image

SOURCE = ('registry.k8s.io/metrics-server/metrics-server@sha256:'
          '78e46b57096ec75e302fbc853e36359555df5c827bb009ecfe66f97474cc2a5a')
CONFIG = 'sha256:48d9cfaaf3904a3821b1e71e50d7cbcf52fb19d5286c59e0f86b1389d189b19c'
CAPTURE_LEAF = 'sha256:9ae09518bdd47f7adb522b45db89d6adce5d996e8e832dcf570c610a33bcab6c'
CAPTURE_CONFIG = 'sha256:8e936557fb2678b7c9c872a06bb3e492a9bf94137403eafab575e3913487598d'
CAPTURE_PATH = '/tmp/continuum-r12-selection.jsonl'
R12_DENSE_CAPTURE_LEAF = (
    'sha256:7e27510ee4cccf0fa53be99670cc592d9d9fc5adfc14666b1aecd350f784a9e7')
R12_DENSE_CAPTURE_CONFIG = (
    'sha256:1c2a98b8f33823cec079e56f303b628a09525b5d61bb1950daa83182943a9624')
R12_DENSE_CAPTURE_PATH = '/tmp/continuum-r12-dense-selection.jsonl'
R12_DENSE_400_OPTION = 'r12_dense_400_selection_capture'
R12_DENSE_400_CAPTURE_LEAF = (
    'sha256:284c7279942d66378a663a5bf9d91b51b41d5bc41c26f270cea305d96bbbf37b')
R12_DENSE_400_CAPTURE_CONFIG = (
    'sha256:83af8879f32831f14b2030eb0b66a9dfff5c7ba63e25fc2d8b32cfda7b334fd2')
R12_DENSE_400_CAPTURE_PATH = '/tmp/continuum-r12-dense-400-selection.jsonl'
R04_CAPTURE_LEAF = 'sha256:7daa25adc390934036bdd1edea65d5ff4736060cac364a15ec022c7fd710af84'
R04_CAPTURE_CONFIG = 'sha256:3755fa3b849205ea9ed48da5f127874d3e0c42a80dce51e19e6d79617f856f3f'
R04_TRANSPORT_LEAF = 'sha256:ceedea47c03fb528a815e64d4091ed1e345fb99cc04b0c01796d5c822c46310f'
R04_TRANSPORT_CONFIG = 'sha256:0ecf1badd547da05865704414f0bf2be73889d0c7c7e37452364774cd772afdb'
R04_CAPTURE_PATH = '/tmp/continuum-r04-selection.jsonl'
MANIFEST = Path(__file__).with_name('metrics-server-v0.7.2.yaml')
MANIFEST_SHA256 = 'f103539a54ed72efe66616afc74a8bfaed651703cb3918797599046af5617441'
PLAYBOOK = 'modules/software/kube_kata/metrics.yml'
_OBJECTS = (('ServiceAccount', 'metrics-server', 'kube-system'),
            ('ClusterRole', 'system:aggregated-metrics-reader', None),
            ('ClusterRole', 'system:metrics-server', None),
            ('RoleBinding', 'metrics-server-auth-reader', 'kube-system'),
            ('ClusterRoleBinding', 'metrics-server:system:auth-delegator', None),
            ('ClusterRoleBinding', 'system:metrics-server', None),
            ('Service', 'metrics-server', 'kube-system'),
            ('Deployment', 'metrics-server', 'kube-system'),
            ('APIService', 'v1beta1.metrics.k8s.io', None))
_CORE = frozenset(('kube-apiserver', 'kube-controller-manager', 'kube-scheduler', 'etcd'))
_QUANTITY = re.compile(r'(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:n|u|m|Ki|Mi|Gi|Ti|k|M|G)?\Z')
_CAPTURE_NODE = re.compile(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?')
_CAPTURE_OPTIONS = frozenset(('r12_selection_capture', 'r12_dense_selection_capture',
                              R12_DENSE_400_OPTION, 'r04_selection_capture'))


def require(value, message):
    """Keep absent or foreign observations separate from successful readiness."""
    if not value:
        raise ValueError('Kata resource metrics: ' + message)


def resolve_option(value):
    """Require an explicit TLS choice whenever the optional workload is selected."""
    require(isinstance(value, Mapping)
            and type(value.get('kubelet_insecure_tls')) is bool,  # pylint: disable=unidiomatic-typecheck
            'resource_metrics requires boolean kubelet_insecure_tls')
    capture = set(value)-{'kubelet_insecure_tls'}
    require(len(capture) <= 1 and capture <= _CAPTURE_OPTIONS,
            'resource_metrics requires boolean kubelet_insecure_tls and permits '
            'at most one private selection capture')
    for name in capture:
        require(value[name] is True, f'{name} must be true when present')
    return dict(value)


def image_identity(option, reference=''):
    """Return the exact Metrics Server image manifest and config for the selected mode."""
    if option.get('r04_selection_capture'):
        if reference.rpartition('@')[2] == R04_TRANSPORT_LEAF:
            return R04_TRANSPORT_LEAF, R04_TRANSPORT_CONFIG
        return R04_CAPTURE_LEAF, R04_CAPTURE_CONFIG
    if option.get(R12_DENSE_400_OPTION):
        return R12_DENSE_400_CAPTURE_LEAF, R12_DENSE_400_CAPTURE_CONFIG
    if option.get('r12_dense_selection_capture'):
        return R12_DENSE_CAPTURE_LEAF, R12_DENSE_CAPTURE_CONFIG
    if option.get('r12_selection_capture'):
        return CAPTURE_LEAF, CAPTURE_CONFIG
    return SOURCE.rpartition('@')[2], CONFIG


def capture_path(option):
    """Choose the exclusive mounted receipt path from the private image mode."""
    if option.get('r04_selection_capture'):
        return R04_CAPTURE_PATH
    if option.get(R12_DENSE_400_OPTION):
        return R12_DENSE_400_CAPTURE_PATH
    if option.get('r12_dense_selection_capture'):
        return R12_DENSE_CAPTURE_PATH
    if option.get('r12_selection_capture'):
        return CAPTURE_PATH
    return None


def r12_capture_pods(option):
    """Return the single workload count admitted by an opted-in R12 observer."""
    if option.get(R12_DENSE_400_OPTION):
        return 400
    if option.get('r12_dense_selection_capture'):
        return 100
    return 10 if option.get('r12_selection_capture') else None


def r12_capture_supported(arm, pods):
    """Match private Metrics acquisition to the admitted exact memory cohorts."""
    return (arm == 'runc-python' and pods in (10, 100, 400)
            or arm == 'crun-wamr' and pods in (100, 400))


def validate_pin(source, config, option):
    """Keep the stock and exact private OCI sources mutually exclusive."""
    leaf, expected_config = image_identity(option, source)
    if capture_path(option):
        valid = (local_oci_archive_path(source) is not None
                 and source.partition('@')[2] == leaf and config == expected_config)
    else:
        valid = (source, config) == (SOURCE, CONFIG)
    require(valid, 'requires pinned Metrics Server v0.7.2 or its opted-in private selection image')


def _capture_environment(option, node, second):
    dual = option.get('r04_selection_capture')
    path = capture_path(option)
    if path is None:
        require(node is None and second is None, 'capture targets differ from selected arm')
        return []
    names = (node, second) if dual else (node,)
    require(all(isinstance(name, str) and len(name) <= 253 and _CAPTURE_NODE.fullmatch(name)
                for name in names) and (node != second if dual else second is None),
            'capture targets differ from selected arm')
    result = [{'name': 'CONTINUUM_METRICS_CAPTURE_NODE', 'value': node}]
    if dual:
        result.append({'name': 'CONTINUUM_METRICS_CAPTURE_SECOND_NODE', 'value': second})
    result.append({'name': 'CONTINUUM_METRICS_CAPTURE_FILE', 'value': path})
    return result


def render_manifest(source, reference, option, *, capture_node=None, capture_second_node=None):
    """Render the bound image, TLS argument and optional fixed capture environment."""
    resolve_option(option)
    environment = _capture_environment(option, capture_node, capture_second_node)
    leaf, _config = image_identity(option, reference)
    require(isinstance(source, bytes) and hashlib.sha256(source).hexdigest() == MANIFEST_SHA256,
            'manifest checksum differs from official v0.7.2 bytes')
    require(isinstance(reference, str) and re.fullmatch(
        r'127\.0\.0\.1:[0-9]+/'
        r'(?:continuum(?:/[a-z0-9]+(?:[-_.][a-z0-9]+)*)+/software/[0-9a-f]{64}/)?'
        r'metrics-server@' + re.escape(leaf), reference),
        'expected the verified loopback metrics-server leaf')
    documents = list(yaml.safe_load_all(source))
    require(tuple((row['kind'], row['metadata']['name'], row['metadata'].get('namespace'))
                  for row in documents) == _OBJECTS, 'unexpected manifest objects')
    deployment = next(row for row in documents if row['kind'] == 'Deployment')
    container, = deployment['spec']['template']['spec']['containers']
    require(container['name'] == 'metrics-server' and container['image'] ==
            'registry.k8s.io/metrics-server/metrics-server:v0.7.2', 'unexpected upstream image')
    container['image'] = reference
    if option['kubelet_insecure_tls']:
        container['args'].append('--kubelet-insecure-tls')
    if environment:
        container['env'] = environment
    return yaml.safe_dump_all(documents, sort_keys=False)


def bind(context, *, capture_node=None, capture_second_node=None):
    """Validate the optional owned staged input before any software preparation query."""
    owner = 'software.module:' + context.selection.id
    nodes = tuple(sorted(guest.vm_id for _resource, guest in context.targets))
    declaration, = (image for image in context.images
                     if image.owner == owner and image.role == 'metrics-server')
    option = context.selection.config['resource_metrics']
    validate_pin(declaration.source_ref, declaration.expected_config_digest, option)
    require((declaration.target_vm_ids, declaration.local_name, declaration.platform)
            == (nodes, 'metrics-server:v0.7.2', 'linux/amd64'),
            'declaration differs from the selected node cohort')
    staged, = (image for image in context.staged_images
                if (owner, 'metrics-server') in image.bindings)
    require(staged.local_name == declaration.local_name
            and staged.identity.manifest_digest == declaration.source_manifest_digest
            and staged.identity.config_digest == declaration.expected_config_digest
            and staged.identity.platform == 'linux/amd64', 'staged image identity differs')
    reference = verified_image_ref(context.images, {staged.local_name: staged.immutable_ref},
                                   context.forwards.registry.guest_authority,
                                   owner, 'metrics-server',
                                   mapped_repository=context.forwards.registry.destination(
                                       declaration))
    return reference, render_manifest(MANIFEST.read_bytes(), reference, option,
                                      capture_node=capture_node,
                                      capture_second_node=capture_second_node)


def _contains(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _contains(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _contains(left, right) for left, right in zip(actual, expected))
    return type(actual) is type(expected) and actual == expected


def _owner(metadata, kind, uid):
    return any(row.get('kind') == kind and row.get('uid') == uid
               and row.get('controller') is True for row in metadata.get('ownerReferences', []))


def _quantities(usage):
    return isinstance(usage, dict) and all(isinstance(usage.get(key), str)
        and _QUANTITY.fullmatch(usage[key]) for key in ('cpu', 'memory'))


def _pod_settings(actual, expected):
    """Preserve explicit settings while allowing Kubernetes' service-account projection."""
    actual = deepcopy(actual)
    automatic = set()
    for volume in actual.get('volumes', []):
        sources = volume.get('projected', {}).get('sources', [])
        if (volume['name'].startswith('kube-api-access-') and len(sources) == 3
            and {key for source in sources for key in source} == {
                'serviceAccountToken', 'configMap', 'downwardAPI'}):
            automatic.add(volume['name'])
    if len(automatic) > 1:
        return False
    actual['volumes'] = [row for row in actual.get('volumes', [])
                         if row['name'] not in automatic]
    for container in actual['containers']:
        container['volumeMounts'] = [row for row in container.get('volumeMounts', [])
            if not (row['name'] in automatic and row.get('readOnly') is True
                    and row.get('mountPath') == '/var/run/secrets/kubernetes.io/serviceaccount')]
    return _contains(actual, expected)


def _top(lines, names, *, nodes):
    rows = [line.split() for line in lines]
    require(rows and all(len(row) == (5 if nodes else 3) for row in rows)
            and len({row[0] for row in rows}) == len(rows), 'malformed top rows')
    observed = {row[0] for row in rows}
    require(observed == names if nodes else names <= observed, 'top node/pod coverage differs')
    require(all(_QUANTITY.fullmatch(row[1]) and _QUANTITY.fullmatch(row[3 if nodes else 2])
                for row in rows), 'top contains invalid or nonfinite quantities')


def producer(document, call, names, *, uid, pod_spec, reference, config):
    """Join the Deployment to its current Pod, native container and pinned image."""
    pods = document('-n', 'kube-system', 'get', 'pods', '-l', 'k8s-app=metrics-server', '-o',
                    'json')['items']
    if not pods:
        return None
    require(len(pods) == 1, 'expected one current metrics-server pod')
    pod = pods[0]
    replicas = document('-n', 'kube-system', 'get', 'replicasets', '-l',
                        'k8s-app=metrics-server', '-o', 'json')['items']
    owners = {row['metadata']['uid'] for row in replicas
              if _owner(row['metadata'], 'Deployment', uid)}
    require(len(owners) == 1 and _owner(pod['metadata'], 'ReplicaSet', next(iter(owners)))
            and pod['metadata']['namespace'] == 'kube-system'
            and pod['spec'].get('nodeName') in names
            and not pod['metadata'].get('deletionTimestamp')
            and not pod['spec'].get('runtimeClassName')
            and _pod_settings(pod['spec'], pod_spec), 'current pod ownership/spec differs')
    container, = pod['status']['containerStatuses']
    require(container['name'] == 'metrics-server' and container.get('ready') is True
            and pod['status']['phase'] == 'Running', 'current pod is not ready')
    prefix, _, cid = container['containerID'].partition('://')
    require(prefix == 'containerd' and re.fullmatch(r'[0-9a-f]{64}', cid),
            'current pod container identity differs')
    guest = names[pod['spec']['nodeName']]
    inspected = json.loads('\n'.join(call(guest, ['sudo', '-n', 'crictl', 'inspect', cid])))
    cri = inspected['status']
    require(cri['id'] == cid and cri['state'] == 'CONTAINER_RUNNING'
            and cri['metadata'] == {'name': 'metrics-server', 'attempt': container['restartCount']}
            and cri['imageRef'] in (reference, config)
            and cri['labels'].get('io.kubernetes.pod.uid') == pod['metadata']['uid'],
            'current CRI pod/container binding differs')
    image = json.loads('\n'.join(call(guest, ['sudo', '-n', 'crictl', 'inspecti', reference])))
    check_cri_image(image, reference, config)
    return pod, guest, inspected, next(iter(owners))


def _workload(document, call, names, *, uid, pod_spec, reference, config):
    observed = producer(document, call, names, uid=uid, pod_spec=pod_spec,
                        reference=reference, config=config)
    if observed is None:
        return None
    pod, _, _, _ = observed
    all_pods = document('-n', 'kube-system', 'get', 'pods', '-o', 'json')['items']
    core = [(row['metadata']['name'], row['metadata'].get('labels', {}).get('component'))
            for row in all_pods if row['metadata'].get('labels', {}).get('component') in _CORE]
    require(len(core) == 4 and len({name for name, _component in core}) == 4
            and {component for _name, component in core} == _CORE,
            'missing control-plane resource targets')
    return {name for name, _component in core} | {pod['metadata']['name']}


def verify(query, controller, guests, reference, option, *, seconds=600, capture_node=None,
           capture_second_node=None):
    """Verify rollout, actual pod/image identity, aggregation and finite native top results."""
    deadline = time.monotonic() + seconds
    expected = list(yaml.safe_load_all(render_manifest(MANIFEST.read_bytes(), reference, option,
        capture_node=capture_node, capture_second_node=capture_second_node)))
    names = {guest.name.replace('_', ''): guest for guest in guests}
    if option.get('r04_selection_capture'):
        controller_name = controller.name.replace('_', '')
        require(len(names) == 2 and names.get(controller_name) == controller
                and capture_node == controller_name
                and {capture_node, capture_second_node} == set(names),
                'capture targets differ from the owned controller and worker')
    else:
        require(capture_node is None or capture_node in names,
                'capture worker is outside owned guests')
    pod_spec = next(row for row in expected if row['kind'] == 'Deployment')['spec']['template'][
        'spec']
    api_spec = next(row for row in expected if row['kind'] == 'APIService')['spec']
    _leaf, config = image_identity(option, reference)
    deployment_uid = None

    def call(guest, arguments):
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'readiness deadline expired')
        return query(guest, arguments, timeout=min(30, remaining))

    def kubectl(*arguments):
        return call(controller, ['/usr/bin/kubectl', '--request-timeout=10s', *arguments])

    def document(*arguments):
        return json.loads('\n'.join(kubectl(*arguments)))

    def wait():
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'readiness deadline expired')
        time.sleep(min(3, remaining))

    while True:
        deployment = document('-n', 'kube-system', 'get', 'deployment', 'metrics-server', '-o',
                              'json')
        metadata, spec, status = deployment['metadata'], deployment['spec'], deployment['status']
        uid = metadata['uid']
        require(isinstance(uid, str) and bool(uid) and metadata['name'] == 'metrics-server'
                and metadata['namespace'] == 'kube-system' and spec.get('replicas', 1) == 1
                and _contains(spec['template']['spec'], pod_spec), 'deployment input differs')
        require(deployment_uid in (None, uid), 'deployment was replaced during readiness')
        deployment_uid = uid
        require(not any(row.get('type') == 'ReplicaFailure' and row.get('status') == 'True'
                        or row.get('reason') == 'ProgressDeadlineExceeded'
                        for row in status.get('conditions', [])), 'deployment rollout failed')
        if (status.get('observedGeneration', 0) < metadata['generation']
            or any(status.get(key, 0) != 1 for key in
                   ('updatedReplicas', 'readyReplicas', 'availableReplicas'))):
            wait()
            continue
        api = document('get', 'apiservice', 'v1beta1.metrics.k8s.io', '-o', 'json')
        require(_contains(api['spec'], api_spec)
                and api['spec']['service'].get('port', 443) == 443,
                'APIService binding or TLS policy differs')
        if not any(row.get('type') == 'Available' and row.get('status') == 'True'
                   for row in api.get('status', {}).get('conditions', [])):
            wait()
            continue
        expected_pods = _workload(document, call, names, uid=uid, pod_spec=pod_spec,
                                  reference=reference, config=config)
        if expected_pods is None:
            wait()
            continue
        nodes = document('get', '--raw=/apis/metrics.k8s.io/v1beta1/nodes')['items']
        samples = document('get', '--raw=/apis/metrics.k8s.io/v1beta1/namespaces/kube-system/pods')[
            'items']
        if ({row['metadata']['name'] for row in nodes} != set(names)
            or not expected_pods <= {row['metadata']['name'] for row in samples}):
            wait()
            continue
        require(all(_quantities(row['usage']) for row in nodes)
                and all(row.get('containers') and all(_quantities(item['usage'])
                        for item in row['containers']) for row in samples),
                'invalid native metrics API quantities')
        _top(kubectl('top', 'nodes', '--no-headers=true'), set(names), nodes=True)
        _top(kubectl('top', 'pods', '-n', 'kube-system', '--no-headers=true'), expected_pods,
             nodes=False)
        return
