"""Reject foreign or misleading readiness using native Kubernetes snapshots."""

from copy import deepcopy
from types import SimpleNamespace
import unittest

from modules.software.knative import observations


def fixture():
    """One representative platform Deployment and its exact native descendants."""
    container = {"name": "gateway", "image": "registry/gateway@sha256:" + "a" * 64,
                 "resources": {"requests": {"cpu": "100m", "memory": "64Mi"},
                               "limits": {"cpu": "1", "memory": "128Mi"}}}
    podspec = {"containers": [container], "affinity": {"nodeAffinity": {}},
               "tolerations": []}
    deployment = {"kind": "Deployment", "metadata": {"namespace": "kourier-system",
                  "name": "gateway", "uid": "deployment-uid", "generation": 1},
                  "spec": {"replicas": 1, "template": {"spec": podspec}},
                  "status": {"observedGeneration": 1, "readyReplicas": 1,
                             "availableReplicas": 1, "updatedReplicas": 1}}

    def owner(kind, name, uid):
        return [{"kind": kind, "name": name, "uid": uid, "controller": True}]

    replica = {"metadata": {"namespace": "kourier-system", "name": "gateway-rs",
               "uid": "replica-uid", "ownerReferences": owner("Deployment", "gateway",
                                                          "deployment-uid")}}
    pod = {"metadata": {"namespace": "kourier-system", "name": "gateway-pod",
           "uid": "pod-uid", "ownerReferences": owner("ReplicaSet", "gateway-rs", "replica-uid")},
           "spec": dict(deepcopy(podspec), nodeName="controller"),
           "status": {"phase": "Running", "podIP": "10.244.0.2", "conditions": [
               {"type": "Ready", "status": "True"}], "containerStatuses": [{
                   "name": "gateway", "ready": True, "restartCount": 0,
                   "containerID": "containerd://" + "b" * 64, "state": {"running": {}}}]}}
    service = {"kind": "Service", "metadata": {"namespace": "kourier-system",
               "name": "kourier", "uid": "service-uid"},
               "spec": {"type": "NodePort", "ports": [{"name": "http2", "port": 80,
                         "targetPort": 8080, "nodePort": 31080}]}}
    endpoint = {"metadata": {"namespace": "kourier-system", "name": "gateway-slice",
                "labels": {"kubernetes.io/service-name": "kourier"},
                "ownerReferences": owner("Service", "kourier", "service-uid")},
                "ports": [{"name": "http2", "port": 8080, "protocol": "TCP"}],
                "endpoints": [{"addresses": ["10.244.0.2"], "conditions": {"ready": True},
                   "targetRef": {"kind": "Pod", "namespace": "kourier-system",
                                 "name": "gateway-pod", "uid": "pod-uid"}}]}
    documents = {"deployment": deepcopy(deployment), "service": deepcopy(service)}
    snapshot = {"deployments": [deployment], "replicasets": [replica], "pods": [pod],
                "services": [service], "endpointslices": [endpoint]}
    return documents, snapshot


class KnativeObservationTests(unittest.TestCase):
    """A ready flag alone cannot establish identity, images, resources or routing."""

    def test_valid_owner_chain_and_equivalent_resource_quantities(self):
        """Equivalent API quantity spellings preserve the same resource limits."""
        documents, snapshot = fixture()
        snapshot["pods"][0]["spec"]["containers"][0]["resources"]["limits"]["cpu"] = "1000m"
        result = observations.verify_workloads(documents, snapshot, "controller")
        self.assertEqual(result["deployments"], {"kourier-system/gateway": "deployment-uid"})
        self.assertEqual(result["containers"][0]["container_id"], "b" * 64)

    def test_foreign_owner_image_placement_resources_and_extra_pods_fail(self):
        """Ready flags cannot hide substituted or additional workloads."""
        documents, original = fixture()
        for mutation in (
            lambda s: s["replicasets"][0]["metadata"]["ownerReferences"][0].update(uid="foreign"),
            lambda s: s["pods"][0]["metadata"]["ownerReferences"][0].update(uid="foreign"),
            lambda s: s["pods"][0]["spec"].update(nodeName="worker"),
            lambda s: s["pods"][0]["spec"]["containers"][0].update(image="foreign"),
            lambda s: s["pods"][0]["spec"]["containers"][0]["resources"]["limits"].update(cpu="2"),
            lambda s: s["pods"].append(deepcopy(s["pods"][0])),
            lambda s: s["pods"][0]["status"]["containerStatuses"][0].update(
                lastState={"terminated": {"reason": "OOMKilled"}}),
        ):
            snapshot = deepcopy(original)
            mutation(snapshot)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                observations.verify_workloads(documents, snapshot, "controller")

    def test_only_correctly_owned_unready_resources_are_pending(self):
        """Readiness delay cannot waive image identity checks."""
        documents, snapshot = fixture()
        snapshot["pods"][0]["status"]["conditions"][0]["status"] = "False"
        with self.assertRaises(observations.ReadinessPending):
            observations.verify_workloads(documents, snapshot, "controller")
        snapshot["pods"][0]["spec"]["containers"][0]["image"] = "foreign"
        with self.assertRaises(ValueError) as raised:
            observations.verify_workloads(documents, snapshot, "controller")
        self.assertNotIsInstance(raised.exception, observations.ReadinessPending)

    def test_endpoint_requires_service_uid_ready_pod_uid_address_and_port(self):
        """The external port must reach the exact ready platform Pod."""
        documents, original = fixture()
        for mutation in (
            lambda s: s["endpointslices"][0]["metadata"]["ownerReferences"][0].update(
                uid="foreign"),
            lambda s: s["endpointslices"][0]["endpoints"][0]["targetRef"].update(uid="foreign"),
            lambda s: s["endpointslices"][0]["endpoints"][0].update(addresses=["10.244.9.9"]),
            lambda s: s["endpointslices"][0]["ports"][0].update(port=80),
            lambda s: s["services"][0]["spec"]["ports"][0].update(nodePort=32080),
        ):
            snapshot = deepcopy(original)
            mutation(snapshot)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                observations.verify_workloads(documents, snapshot, "controller")

    def test_node_identity_version_and_readiness_are_independent_checks(self):
        """A matching node name cannot substitute a guest or its runtime."""
        guest = SimpleNamespace(name="cloud_controller", ip="192.0.2.2", uuid="guest-uuid")
        payload = {"items": [{"metadata": {"name": "cloudcontroller"}, "status": {
            "addresses": [{"type": "InternalIP", "address": guest.ip}],
            "nodeInfo": {"systemUUID": guest.uuid, "kubeletVersion": "v1.35.0",
                         "containerRuntimeVersion": "containerd://2.3.6"},
            "conditions": [{"type": "Ready", "status": "True"}]}}]}
        observations.verify_nodes(payload, (guest,))
        for field, value in (("systemUUID", "foreign"), ("kubeletVersion", "v1.27.0"),
                             ("containerRuntimeVersion", "containerd://1.7.27")):
            wrong = deepcopy(payload)
            wrong["items"][0]["status"]["nodeInfo"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                observations.verify_nodes(wrong, (guest,))
        payload["items"][0]["status"]["conditions"][0]["status"] = "False"
        with self.assertRaises(observations.ReadinessPending):
            observations.verify_nodes(payload, (guest,))

    def test_native_container_binds_pod_image_and_configured_limits(self):
        """Native CRI identity and configured resources must match the API observation."""
        documents, snapshot = fixture()
        observed = observations.verify_workloads(documents, snapshot, "controller")["containers"][0]
        config = "sha256:" + "c" * 64
        payload = {"status": {"id": observed["container_id"], "state": "CONTAINER_RUNNING",
            "imageRef": observed["container"]["image"], "imageId": config,
            "labels": {"io.kubernetes.pod.uid": "pod-uid",
                       "io.kubernetes.pod.name": "gateway-pod",
                       "io.kubernetes.pod.namespace": "kourier-system",
                       "io.kubernetes.container.name": "gateway"}},
            "info": {"runtimeSpec": {"linux": {"resources": {
                "cpu": {"period": 100000, "quota": 100000}, "memory": {"limit": 134217728}}}}}}
        observations.verify_container(payload, observed, config)
        for mutation in (
            lambda p: p["status"].update(imageId="foreign"),
            lambda p: p["status"]["labels"].update({"io.kubernetes.pod.uid": "foreign"}),
            lambda p: p["status"].update(state="CONTAINER_EXITED"),
            lambda p: p["info"]["runtimeSpec"]["linux"]["resources"]["cpu"].update(quota=200000),
            lambda p: p["info"]["runtimeSpec"]["linux"]["resources"]["memory"].update(
                limit=67108864),
        ):
            wrong = deepcopy(payload)
            mutation(wrong)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                observations.verify_container(wrong, observed, config)
