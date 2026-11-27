"""Pinned Kata metrics rendering and native-shaped readiness evidence, without guests."""

from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from infrastructure import oci_image_identity as oci
from infrastructure.pinned_image_registry import SharedRegistry, StagedImage
from input.configuration.image_requirements import ImageDeclaration
from modules.software.kube_kata import metrics


class KataMetricsTests(unittest.TestCase):
    """Keep the optional metrics workload bound to upstream bytes and actual identities."""

    reference = '127.0.0.1:5000/metrics-server@' + metrics.SOURCE.rpartition('@')[2]
    option = {'kubelet_insecure_tls': True}

    def test_private_render_and_readiness_require_exact_capture_inputs(self):
        """The private producer retains the verified upstream deployment and exact config."""
        option = {**self.option, 'r12_selection_capture': True}
        leaf = 'sha256:9ae09518bdd47f7adb522b45db89d6adce5d996e8e832dcf570c610a33bcab6c'
        reference = '127.0.0.1:5000/continuum/r12/software/' + 'a'*64 + '/metrics-server@' + leaf
        native = self.native(reference=reference, option=option, capture_node='worker')
        container, = native['pod']['spec']['containers']
        self.assertEqual(container['env'], [
            {'name': 'CONTINUUM_METRICS_CAPTURE_NODE', 'value': 'worker'},
            {'name': 'CONTINUUM_METRICS_CAPTURE_FILE',
             'value': '/tmp/continuum-r12-selection.jsonl'}])
        self.assertIn({'name': 'tmp-dir', 'mountPath': '/tmp'}, container['volumeMounts'])
        self.assertIn(['sudo', '-n', 'crictl', 'inspecti', reference], self.verify(
            native, reference=reference, option=option, capture_node='worker'))
        native['image']['status']['id'] = metrics.CONFIG
        with self.assertRaises(ValueError):
            self.verify(native, reference=reference, option=option, capture_node='worker')
        for image, enabled, node in ((self.reference, option, 'worker'),
                                     (reference, self.option, None), (reference, option, None)):
            with self.subTest(reference=image, option=enabled, node=node), \
                    self.assertRaises(ValueError):
                metrics.render_manifest(metrics.MANIFEST.read_bytes(), image, enabled,
                                        capture_node=node)

    def test_shared_registry_bind_render_and_readiness_keep_exact_software_mapping(self):
        """The normal shared software destination reaches rendering and native readback."""
        declaration = ImageDeclaration('software.module:kata', 'metrics-server', metrics.SOURCE,
            'metrics-server:v0.7.2', (1, 2), 'linux/amd64', metrics.CONFIG)
        identity = oci.ImageIdentity(oci.LeafManifest(declaration.source_manifest_digest,
            oci.BlobDescriptor(metrics.CONFIG, 1, 'application/vnd.oci.image.config.v1+json'),
            ()), 'linux/amd64')
        for namespace in ('continuum/r04', 'continuum/team-a/pilot_1.run'):
            with self.subTest(namespace=namespace):
                registry = SharedRegistry('127.0.0.1:5000', namespace, (declaration,))
                reference = (registry.software_repository + '/metrics-server@'
                             + identity.manifest_digest)
                staged = StagedImage(declaration.local_name, reference, identity,
                                     ((declaration.owner, declaration.role),))
                context = SimpleNamespace(selection=SimpleNamespace(
                    id='kata', config={'resource_metrics': self.option}),
                    targets=tuple((None, SimpleNamespace(vm_id=vm)) for vm in (1, 2)),
                    images=(declaration,), staged_images=(staged,),
                    forwards=SimpleNamespace(registry=registry))
                bound, rendered = metrics.bind(context)
                self.assertEqual(bound, reference)
                deployment = next(row for row in yaml.safe_load_all(rendered)
                                  if row['kind'] == 'Deployment')
                self.assertEqual(deployment['spec']['template']['spec']['containers'][0]['image'],
                                 reference)
                calls = self.verify(self.native(reference=reference), reference=reference)
                self.assertIn(['sudo', '-n', 'crictl', 'inspecti', reference], calls)
                for wrong in (reference.replace(namespace, namespace + '/other'),
                              reference.replace('/software/', '/workloads/'),
                              reference.replace(registry.software_repository.rpartition('/')[2],
                                                'b' * 64),
                              reference.rpartition('@')[0] + '@sha256:' + 'b' * 64):
                    context.staged_images = (replace(staged, immutable_ref=wrong),)
                    with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                        metrics.bind(context)
                wrong_manifest = replace(identity.manifest, config=replace(
                    identity.manifest.config, digest='sha256:' + 'b' * 64))
                context.staged_images = (replace(staged, identity=replace(
                    identity, manifest=wrong_manifest)),)
                with self.assertRaisesRegex(ValueError, 'staged image identity'):
                    metrics.bind(context)

    def test_dual_capture_render_and_readiness_require_the_owned_role_order(self):
        """Require the two exact Node names, private leaf, config and mounted path."""
        option = {**self.option, 'r04_selection_capture': True}
        leaf = 'sha256:7daa25adc390934036bdd1edea65d5ff4736060cac364a15ec022c7fd710af84'
        reference = '127.0.0.1:5000/metrics-server@' + leaf
        capture = {'capture_node': 'controller', 'capture_second_node': 'worker'}
        native = self.native(reference=reference, option=option, **capture)
        container, = native['pod']['spec']['containers']
        self.assertEqual(container['env'], [
            {'name': 'CONTINUUM_METRICS_CAPTURE_NODE', 'value': 'controller'},
            {'name': 'CONTINUUM_METRICS_CAPTURE_SECOND_NODE', 'value': 'worker'},
            {'name': 'CONTINUUM_METRICS_CAPTURE_FILE',
             'value': '/tmp/continuum-r04-selection.jsonl'}])
        self.assertIn(['sudo', '-n', 'crictl', 'inspecti', reference],
                      self.verify(native, reference=reference, option=option, **capture))
        for primary, secondary in (('worker', 'controller'), ('controller', 'foreign')):
            with self.subTest(nodes=(primary, secondary)), self.assertRaisesRegex(
                    ValueError, 'capture targets'):
                self.verify(native, reference=reference, option=option,
                            capture_node=primary, capture_second_node=secondary)
        native['image']['status']['id'] = metrics.CAPTURE_CONFIG
        with self.assertRaises(ValueError):
            self.verify(native, reference=reference, option=option, **capture)
        for image, enabled, first, second in (
                (self.reference, option, 'controller', 'worker'),
                (reference, self.option, 'controller', 'worker'),
                (reference, option, 'controller', None),
                (reference, option, 'controller', 'controller'),
                (reference, option, 'controller', 'Worker'),
                (reference, {**option, 'r12_selection_capture': True}, 'controller', 'worker')):
            with self.subTest(nodes=(first, second), enabled=enabled), \
                    self.assertRaises(ValueError):
                metrics.render_manifest(metrics.MANIFEST.read_bytes(), image, enabled,
                                        capture_node=first, capture_second_node=second)

    def test_dense_capture_keeps_the_single_worker_and_separate_mounted_path(self):
        """Render only the exact private hundred-Pod image and its one worker input."""
        option = {**self.option, 'r12_dense_selection_capture': True}
        leaf = 'sha256:7e27510ee4cccf0fa53be99670cc592d9d9fc5adfc14666b1aecd350f784a9e7'
        reference = '127.0.0.1:5000/metrics-server@'+leaf
        profile = list(yaml.safe_load_all(metrics.render_manifest(
            metrics.MANIFEST.read_bytes(), reference, option, capture_node='worker')))
        deployment = next(row for row in profile if row['kind'] == 'Deployment')
        container, = deployment['spec']['template']['spec']['containers']
        self.assertEqual(container['env'], [
            {'name': 'CONTINUUM_METRICS_CAPTURE_NODE', 'value': 'worker'},
            {'name': 'CONTINUUM_METRICS_CAPTURE_FILE',
             'value': '/tmp/continuum-r12-dense-selection.jsonl'}])
        for extra in ('r04_selection_capture', 'r12_selection_capture'):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                metrics.resolve_option({**option, extra: True})

    def test_private_400_capture_pins_its_separate_image_and_path(self):
        option = {**self.option, 'r12_dense_400_selection_capture': True}
        leaf = 'sha256:284c7279942d66378a663a5bf9d91b51b41d5bc41c26f270cea305d96bbbf37b'
        config = 'sha256:83af8879f32831f14b2030eb0b66a9dfff5c7ba63e25fc2d8b32cfda7b334fd2'
        archive = 'oci-archive:/tmp/private-400.oci.tar@'+leaf
        metrics.validate_pin(archive, config, option)
        for bad_source, bad_config in ((metrics.SOURCE, config), (archive, metrics.CONFIG),
                                       (archive, metrics.R12_DENSE_CAPTURE_CONFIG)):
            with self.subTest(source=bad_source, config=bad_config), self.assertRaises(ValueError):
                metrics.validate_pin(bad_source, bad_config, option)
        reference = '127.0.0.1:5000/metrics-server@'+leaf
        native = self.native(reference=reference, option=option, capture_node='worker')
        native['image']['status']['id'] = config
        container, = native['pod']['spec']['containers']
        self.assertEqual(container['env'], [
            {'name': 'CONTINUUM_METRICS_CAPTURE_NODE', 'value': 'worker'},
            {'name': 'CONTINUUM_METRICS_CAPTURE_FILE',
             'value': '/tmp/continuum-r12-dense-400-selection.jsonl'}])
        self.assertIn(['sudo', '-n', 'crictl', 'inspecti', reference],
                      self.verify(native, reference=reference, option=option, capture_node='worker'))
        with self.assertRaises(ValueError):
            metrics.resolve_option({**option, 'r12_dense_selection_capture': True})

    def test_r04_transport_image_requires_the_explicit_dual_capture(self):
        """The new private immutable image keeps the same two native target checks."""
        option = {**self.option, 'r04_selection_capture': True}
        leaf, config = metrics.R04_TRANSPORT_LEAF, metrics.R04_TRANSPORT_CONFIG
        source = 'oci-archive:/private/r04-transport.oci.tar@'+leaf
        reference = '127.0.0.1:5000/metrics-server@'+leaf
        capture = {'capture_node': 'controller', 'capture_second_node': 'worker'}
        metrics.validate_pin(source, config, option)
        wrong_pairs = ((metrics.R04_CAPTURE_CONFIG, option), (config, self.option))
        for wrong_config, wrong_option in wrong_pairs:
            with self.assertRaises(ValueError):
                metrics.validate_pin(source, wrong_config, wrong_option)
        native = self.native(reference=reference, option=option, **capture)
        with self.assertRaises(ValueError):
            self.verify(native, reference=reference, option=option, **capture)
        native['image']['status']['id'] = config
        self.assertIn(['sudo', '-n', 'crictl', 'inspecti', reference],
                      self.verify(native, reference=reference, option=option, **capture))

    def test_render_rejects_nonsoftware_or_malformed_shared_references(self):
        """Shared transport admits only legal namespaces, software cohorts and the exact leaf."""
        prefix = '127.0.0.1:5000/'
        suffix = '/metrics-server@' + metrics.SOURCE.rpartition('@')[2]
        for repository in ('continuum/software/' + 'a' * 64,
                           'continuum/team/workloads/' + 'a' * 64,
                           'continuum/team/software/' + 'a' * 63,
                           'continuum/team/software/' + 'A' * 64,
                           'continuum/Team/software/' + 'a' * 64,
                           'continuum/team//software/' + 'a' * 64,
                           'continuum/../team/software/' + 'a' * 64,
                           'continuum/team-/software/' + 'a' * 64):
            with self.subTest(repository=repository), self.assertRaises(ValueError):
                metrics.render_manifest(metrics.MANIFEST.read_bytes(),
                                        prefix + repository + suffix, self.option)
        reference = prefix + 'continuum/team/software/' + 'a' * 64 + suffix
        for invalid in (reference.replace('127.0.0.1', '192.0.2.1'),
                        reference.replace('/metrics-server@', '/foreign@'),
                        reference.rpartition('@')[0] + '@sha256:' + 'b' * 64,
                        reference + '/extra', reference + '\n'):
            with self.subTest(reference=invalid), self.assertRaises(ValueError):
                metrics.render_manifest(metrics.MANIFEST.read_bytes(), invalid, self.option)

    def test_render_changes_only_one_image_and_explicit_kubelet_tls_flag(self):
        """Preserve all supplied resources, probes, RBAC, ports and aggregation TLS."""
        source = metrics.MANIFEST.read_bytes()
        original = list(yaml.safe_load_all(source))
        for insecure in (False, True):
            rendered = metrics.render_manifest(source, self.reference,
                                               {'kubelet_insecure_tls': insecure})
            actual = list(yaml.safe_load_all(rendered))
            expected = deepcopy(original)
            deployment = next(row for row in expected if row['kind'] == 'Deployment')
            container, = deployment['spec']['template']['spec']['containers']
            container['image'] = self.reference
            if insecure:
                container['args'].append('--kubelet-insecure-tls')
            self.assertEqual(actual, expected)
            self.assertEqual(container['resources'], {'requests': {'cpu': '100m',
                                                                  'memory': '200Mi'}})
        with self.assertRaises(ValueError):
            metrics.render_manifest(source + b'\n', self.reference, self.option)
        with self.assertRaises(ValueError):
            metrics.render_manifest(source, 'registry.k8s.io/metrics-server:latest', self.option)

    def native(self, *, reference=None, option=None, capture_node=None, capture_second_node=None):
        """A current Deployment/ReplicaSet/Pod/CRI chain plus real API-shaped samples."""
        reference = self.reference if reference is None else reference
        option = self.option if option is None else option
        config = (metrics.CONFIG if capture_node is None else
                  'sha256:8e936557fb2678b7c9c872a06bb3e492a9bf94137403eafab575e3913487598d')
        if capture_second_node is not None:
            config = 'sha256:3755fa3b849205ea9ed48da5f127874d3e0c42a80dce51e19e6d79617f856f3f'
        documents = list(yaml.safe_load_all(metrics.render_manifest(
            metrics.MANIFEST.read_bytes(), reference, option, capture_node=capture_node,
            capture_second_node=capture_second_node)))
        deployment = next(row for row in documents if row['kind'] == 'Deployment')
        deployment['metadata'].update(uid='deployment-uid', generation=1)
        deployment['status'] = {'observedGeneration': 1, 'updatedReplicas': 1,
                                'readyReplicas': 1, 'availableReplicas': 1}
        pod = {'metadata': {'name': 'metrics-server-owned', 'namespace': 'kube-system',
                           'uid': 'pod-uid', 'ownerReferences': [
                               {'uid': 'replicaset-uid', 'kind': 'ReplicaSet',
                                'controller': True}]},
               'spec': {**deepcopy(deployment['spec']['template']['spec']), 'nodeName': 'worker'},
               'status': {'phase': 'Running', 'containerStatuses': [{
                   'name': 'metrics-server', 'ready': True, 'restartCount': 0,
                   'containerID': 'containerd://' + 'a' * 64}]}}
        pod['spec']['volumes'].append({'name': 'kube-api-access-current', 'projected': {
            'sources': [{'serviceAccountToken': {'path': 'token', 'expirationSeconds': 3607}},
                        {'configMap': {'name': 'kube-root-ca.crt'}},
                        {'downwardAPI': {'items': []}}]}})
        pod['spec']['containers'][0]['volumeMounts'].append({
            'name': 'kube-api-access-current', 'readOnly': True,
            'mountPath': '/var/run/secrets/kubernetes.io/serviceaccount'})
        replica = {'metadata': {'uid': 'replicaset-uid', 'ownerReferences': [
            {'uid': 'deployment-uid', 'kind': 'Deployment', 'controller': True}]}}
        api = next(row for row in documents if row['kind'] == 'APIService')
        api['status'] = {'conditions': [{'type': 'Available', 'status': 'True'}]}
        core = [{'metadata': {'name': role, 'labels': {'component': role}}}
                for role in ('kube-apiserver', 'kube-controller-manager',
                             'kube-scheduler', 'etcd')]
        return {'deployment': deployment, 'pod': pod, 'replica': replica, 'api': api,
                'core': core, 'inspect': {'status': {'id': 'a' * 64,
                    'imageRef': reference,
                    'state': 'CONTAINER_RUNNING', 'metadata': {'name': 'metrics-server',
                                                              'attempt': 0},
                    'labels': {'io.kubernetes.pod.uid': 'pod-uid'}}},
                'image': {'status': {'id': config, 'repoDigests': [reference]}}}

    def verify(self, native, *, seconds=600, reference=None, option=None, capture_node=None,
               capture_second_node=None):
        """Run the actual checker through finite native-shaped query responses."""
        reference = self.reference if reference is None else reference
        calls = []
        guests = (type('Guest', (), {'name': 'controller', 'vm_id': 1})(),
                  type('Guest', (), {'name': 'worker', 'vm_id': 2})())

        def query(guest, arguments, *, timeout):
            self.assertIn(guest, guests)
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 120)
            calls.append(arguments)
            if arguments[:3] == ['sudo', '-n', 'crictl']:
                return [json.dumps(native['inspect' if arguments[3] == 'inspect' else 'image'])]
            self.assertEqual(arguments[0], '/usr/bin/kubectl')
            if 'deployment' in arguments:
                result = native['deployment']
            elif 'apiservice' in arguments:
                result = native['api']
            elif 'replicasets' in arguments:
                result = {'items': [native['replica']]}
            elif 'get' in arguments and 'pods' in arguments:
                result = {'items': [native['pod']] if '-l' in arguments else
                          native['core'] + [native['pod']]}
            elif 'top' in arguments:
                if 'nodes' in arguments:
                    return native.get('top_nodes', ['controller 1m 0% 20Mi 1%',
                                                    'worker 2m 0% 30Mi 1%'])
                return [row['metadata']['name'] + ' 1m 20Mi'
                        for row in native['core'] + [native['pod']]]
            elif any('/nodes' in item for item in arguments):
                result = {'items': [{'metadata': {'name': guest.name},
                                     'usage': {'cpu': '1m', 'memory': '20Mi'}} for guest in guests]}
            else:
                result = {'items': [{'metadata': {'name': row['metadata']['name']},
                    'containers': [{'usage': {'cpu': '1m', 'memory': '20Mi'}}]}
                    for row in native['core'] + [native['pod']]]}
            return [json.dumps(result)]

        metrics.verify(query, guests[0], guests, reference,
                       self.option if option is None else option, seconds=seconds,
                       capture_node=capture_node, capture_second_node=capture_second_node)
        return calls

    def test_actual_readback_joins_deployment_pod_cri_image_and_real_top(self):
        """Successful readiness requires native backing and both actual top commands."""
        calls = self.verify(self.native())
        self.assertTrue(any('inspect' in args for args in calls))
        self.assertTrue(any('inspecti' in args for args in calls))
        self.assertEqual(sum('top' in args for args in calls), 2)

    def test_wrong_workload_image_ownership_or_api_binding_is_refused(self):
        """Healthy-looking counts cannot hide changed inputs or current identity."""
        for fault in ('image', 'owner', 'cri', 'api', 'resources', 'projection'):
            native = self.native()
            if fault == 'image':
                native['pod']['spec']['containers'][0]['image'] = 'foreign/image:latest'
            elif fault == 'owner':
                native['replica']['metadata']['ownerReferences'][0]['uid'] = 'foreign'
            elif fault == 'cri':
                native['inspect']['status']['labels']['io.kubernetes.pod.uid'] = 'foreign'
            elif fault == 'api':
                native['api']['spec']['service']['namespace'] = 'foreign'
            elif fault == 'resources':
                native['pod']['spec']['containers'][0]['resources']['requests']['cpu'] = '1'
            else:
                native['pod']['spec']['containers'][0]['volumeMounts'][-1]['readOnly'] = False
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.verify(native)

    def test_missing_nodes_or_nonfinite_top_never_qualifies(self):
        """Every selected node and finite actual resource value remains mandatory."""
        for rows in (['controller 1m 0% 20Mi 1%'],
                     ['controller NaN 0% 20Mi 1%', 'worker 2m 0% 30Mi 1%']):
            native = self.native()
            native['top_nodes'] = rows
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.verify(native)

    def test_nondefault_aggregation_service_port_is_refused(self):
        """An available APIService cannot point at a different service port."""
        native = self.native()
        native['api']['spec']['service']['port'] = 444
        with self.assertRaises(ValueError):
            self.verify(native)
        native['api']['spec']['service']['port'] = 443
        self.verify(native)

    def test_four_pods_cannot_replace_the_four_required_control_plane_components(self):
        """Distinct pod names still require every selected control-plane component."""
        native = self.native()
        for row in native['core']:
            row['metadata']['labels']['component'] = 'kube-apiserver'
        with self.assertRaises(ValueError):
            self.verify(native)

    def test_rollout_wait_uses_one_remaining_budget(self):
        """A pending deployment cannot obtain a new deadline on each attempt."""
        native = self.native()
        native['deployment']['status']['availableReplicas'] = 0
        with patch.object(metrics.time, 'monotonic', side_effect=[0, 1, 700]), \
                patch.object(metrics.time, 'sleep'), self.assertRaisesRegex(ValueError, 'deadline'):
            self.verify(native)


if __name__ == '__main__':
    unittest.main()
