"""Exercise ownership, placement, traffic and runtime requirements of a real function chain."""

from copy import deepcopy
import unittest

from modules.benchmarks.knative_image_classification import contract, observations
from modules.software.knative.observations import ReadinessPending
from tests.unit.test_knative_classification_contract import options


def snapshot():
    """Supply a minimal native API chain with two running worker containers."""
    namespace = "continuum-" + "a" * 32
    reference = "127.0.0.1:55023/function@sha256:" + "b" * 64
    manifest = contract.service_manifest(namespace, "a" * 32, ("worker",), reference, options())
    kinds = ("Service", "Configuration", "Revision", "Deployment", "ReplicaSet", "Pod")
    chain = []
    for index, kind in enumerate(kinds):
        name = contract.SERVICE if not index else kind.lower()
        obj = {"kind": kind, "metadata": {"name": name, "namespace": namespace,
            "uid": f"00000000-0000-0000-0000-{index:012d}", "generation": 1},
            "status": {"observedGeneration": 1,
                       "conditions": [{"type": "Ready", "status": "True"}]}}
        if chain:
            parent = chain[-1]
            obj["metadata"]["ownerReferences"] = [{"controller": True,
                "name": parent["metadata"]["name"], "uid": parent["metadata"]["uid"],
                "kind": parent["kind"]}]
        chain.append(obj)
    service, revision, deployment, pod = chain[0], chain[2], chain[3], chain[5]
    revision["spec"] = deepcopy(manifest["spec"]["template"]["spec"])
    service["status"].update(
        latestReadyRevisionName="revision", latestCreatedRevisionName="revision",
        traffic=[{"revisionName": "revision", "percent": 100}], url="http://classify.example.com")
    deployment["spec"] = {"replicas": 1}
    deployment["status"].update(readyReplicas=1, availableReplicas=1, updatedReplicas=1)
    function = manifest["spec"]["template"]["spec"]["containers"][0]
    pod["spec"] = {"nodeName": "worker", "affinity": revision["spec"]["affinity"],
                   "containers": [function,
        {"name": "queue-proxy", "image": "queue-ref", "resources": contract.QUEUE_RESOURCES}]}
    pod["status"].update(phase="Running", containerStatuses=[
        {"name": name, "ready": True, "containerID": "containerd://" + str(index + 1) * 64,
         "state": {"running": {}}} for index, name in enumerate(("user-container", "queue-proxy"))])
    return {"service": service, **{key: {"items": [obj]} for key, obj in zip(
        ("configurations", "revisions", "deployments", "replicasets", "pods"), chain[1:])}}


def verify(value):
    """Apply the same worker, service, image and resource obligations as runtime."""
    return observations.verify(value, namespace="continuum-" + "a" * 32,
        service_uid="00000000-0000-0000-0000-000000000000", worker="worker", options=options(),
        references={"function": "127.0.0.1:55023/function@sha256:" + "b" * 64,
                    "queue-proxy": "queue-ref"})


class KnativeClassificationObservationsTests(unittest.TestCase):
    """Foreign or misconfigured ready objects are failures, rather than readiness retries."""

    def test_complete_chain_binds_both_containers_and_ready_route(self):
        """Both exact native container IDs and the ready revision are retained."""
        proof = verify(snapshot())
        self.assertEqual(proof["host"], "classify.example.com")
        self.assertEqual(proof["revision"], "revision")
        self.assertEqual({row["role"] for row in proof["containers"]}, {"function", "queue-proxy"})

    def test_each_wrong_controller_uid_is_fatal(self):
        """Matching names never authorize a different controller incarnation."""
        for key in ("configurations", "revisions", "deployments", "replicasets", "pods"):
            value = snapshot()
            value[key]["items"][0]["metadata"]["ownerReferences"][0]["uid"] = "foreign"
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "owner UID"):
                verify(value)

    def test_missing_descendant_is_pending_but_extra_pod_is_fatal(self):
        """Only an incomplete correctly scoped deployment may be retried."""
        value = snapshot()
        value["pods"]["items"] = []
        with self.assertRaises(ReadinessPending):
            verify(value)
        value = snapshot()
        value["pods"]["items"].append(deepcopy(value["pods"]["items"][0]))
        with self.assertRaisesRegex(ValueError, "additional"):
            verify(value)

    def test_wrong_placement_image_resource_traffic_or_oom_is_fatal(self):
        """Readiness alone does not establish the selected workload or its resources."""
        for change in ("node", "image", "resource", "traffic", "oom", "container-id",
                       "command", "affinity", "concurrency"):
            value = snapshot()
            pod = value["pods"]["items"][0]
            if change == "node":
                pod["spec"]["nodeName"] = "controller"
            elif change == "image":
                pod["spec"]["containers"][0]["image"] = "foreign"
            elif change == "resource":
                pod["spec"]["containers"][0]["resources"]["limits"]["cpu"] = "2"
            elif change == "traffic":
                value["service"]["status"]["traffic"][0]["revisionName"] = "foreign"
            elif change == "oom":
                pod["status"]["containerStatuses"][0]["lastState"] = {
                    "terminated": {"reason": "OOMKilled"}}
            elif change == "command":
                pod["spec"]["containers"][0]["command"] = ["other-program"]
            elif change == "affinity":
                pod["spec"]["affinity"] = {}
            elif change == "concurrency":
                value["revisions"]["items"][0]["spec"]["containerConcurrency"] = 0
            else:
                pod["status"]["containerStatuses"][0]["containerID"] = "containerd://foreign"
            with self.subTest(change=change), self.assertRaises(ValueError) as caught:
                verify(value)
            self.assertNotIsInstance(caught.exception, ReadinessPending)
