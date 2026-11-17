"""Pinned Kata metrics rendering and native-shaped readiness evidence, without guests."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import yaml

from modules.software.kube_kata import metrics


class KataMetricsTests(unittest.TestCase):
    """Keep the optional metrics workload bound to upstream bytes and actual identities."""

    reference = '127.0.0.1:5000/metrics-server@' + metrics.SOURCE.rpartition('@')[2]
    option = {'kubelet_insecure_tls': True}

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

    def native(self):
        """A current Deployment/ReplicaSet/Pod/CRI chain plus real API-shaped samples."""
        documents = list(yaml.safe_load_all(metrics.render_manifest(
            metrics.MANIFEST.read_bytes(), self.reference, self.option)))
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
                    'imageRef': self.reference,
                    'state': 'CONTAINER_RUNNING', 'metadata': {'name': 'metrics-server',
                                                              'attempt': 0},
                    'labels': {'io.kubernetes.pod.uid': 'pod-uid'}}},
                'image': {'status': {'id': metrics.CONFIG, 'repoDigests': [self.reference]}}}

    def verify(self, native, *, seconds=600):
        """Run the actual checker through finite native-shaped query responses."""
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

        metrics.verify(query, guests[0], guests, self.reference, self.option, seconds=seconds)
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
