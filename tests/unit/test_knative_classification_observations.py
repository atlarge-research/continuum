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
    service["spec"] = deepcopy(manifest["spec"])
    revision["metadata"]["annotations"] = deepcopy(
        manifest["spec"]["template"]["metadata"]["annotations"])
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
        service_uid="00000000-0000-0000-0000-000000000000", workers=("worker",), options=options(),
        references={"function": "127.0.0.1:55023/function@sha256:" + "b" * 64,
                    "queue-proxy": "queue-ref"})


def scaling_snapshot():
    """Two Ready Pods, a resource-pending peer and a separately terminating old Pod."""
    value = snapshot()
    selected = {**options(), "max_scale": 5}
    manifest = contract.service_manifest("continuum-" + "a" * 32, "a" * 32,
        ("worker", "other-worker"), "127.0.0.1:55023/function@sha256:" + "b" * 64, selected)
    value["service"]["spec"] = deepcopy(manifest["spec"])
    revision = value["revisions"]["items"][0]
    revision["spec"]["affinity"] = deepcopy(manifest["spec"]["template"]["spec"]["affinity"])
    revision["metadata"]["annotations"] = deepcopy(
        manifest["spec"]["template"]["metadata"]["annotations"])
    first = value["pods"]["items"][0]
    first["spec"]["affinity"] = deepcopy(revision["spec"]["affinity"])
    for index in range(1, 4):
        pod = deepcopy(first)
        pod["metadata"].update(name=f"pod-{index}",
            uid=f"00000000-0000-0000-0000-{index + 5:012d}")
        for ordinal, row in enumerate(pod["status"]["containerStatuses"]):
            row["containerID"] = "containerd://" + f"{100 + index * 2 + ordinal:064x}"
        value["pods"]["items"].append(pod)
    value["pods"]["items"][1]["spec"]["nodeName"] = "other-worker"
    pending = value["pods"]["items"][2]
    pending["spec"].pop("nodeName")
    pending["status"].update(phase="Pending", containerStatuses=[], conditions=[])
    terminating = value["pods"]["items"][3]
    terminating["metadata"]["deletionTimestamp"] = "2026-11-15T11:00:00Z"
    terminating["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
    deployment = value["deployments"]["items"][0]
    deployment["spec"]["replicas"] = 3
    deployment["status"].update(readyReplicas=2, availableReplicas=2, updatedReplicas=3)
    return value


def verify_scaling(value, *, require_ready=True):
    """Use the exact two-worker assignment and requested min-one/max-five settings."""
    return observations.verify(value, namespace="continuum-" + "a" * 32,
        service_uid="00000000-0000-0000-0000-000000000000",
        workers=("worker", "other-worker"), options={**options(), "max_scale": 5},
        references={"function": "127.0.0.1:55023/function@sha256:" + "b" * 64,
                    "queue-proxy": "queue-ref"}, require_ready=require_ready)


class KnativeClassificationObservationsTests(unittest.TestCase):
    """Foreign or misconfigured ready objects are failures, rather than readiness retries."""

    def test_scaling_distinguishes_ready_pending_and_terminating_owned_pods(self):
        """Configured maximum is distinct from the replicas actually running on each worker."""
        proof = verify_scaling(scaling_snapshot())
        self.assertEqual(proof["desired_replicas"], 3)
        self.assertEqual(proof["ready_replicas"], 2)
        self.assertEqual(proof["pending_replicas"], 1)
        self.assertEqual(proof["terminating_replicas"], 1)
        self.assertEqual({pod["node"] for pod in proof["pods"] if pod["ready"]},
                         {"worker", "other-worker"})

    def test_temporarily_pending_scale_is_recorded_but_cannot_qualify_readiness(self):
        """No Ready replica is a valid in-run observation, never initial/final acceptance."""
        value = scaling_snapshot()
        value["pods"]["items"] = [value["pods"]["items"][2]]
        value["service"]["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        with self.assertRaises(ReadinessPending):
            verify_scaling(value)
        proof = verify_scaling(value, require_ready=False)
        self.assertEqual(proof["ready_replicas"], 0)
        self.assertEqual(proof["pending_replicas"], 1)

    def test_foreign_terminating_pod_and_active_overflow_are_not_ignored(self):
        """Terminating peers retain identity obligations; only they are outside active count."""
        value = scaling_snapshot()
        value["pods"]["items"][-1]["metadata"]["ownerReferences"][0]["uid"] = "foreign"
        with self.assertRaisesRegex(ValueError, "owner UID"):
            verify_scaling(value)
        value = scaling_snapshot()
        for index in range(3):
            pod = deepcopy(value["pods"]["items"][2])
            pod["metadata"].update(name=f"extra-{index}", uid=f"extra-uid-{index}")
            value["pods"]["items"].append(pod)
        with self.assertRaisesRegex(ValueError, "active scale"):
            verify_scaling(value)

    def test_pending_or_terminating_peers_still_require_exact_owner_image_and_resources(self):
        """A non-ready replica cannot evade placement or immutable workload obligations."""
        for change in ("owner", "image", "node", "resources", "oom", "scale", "annotations"):
            value = scaling_snapshot()
            pod = value["pods"]["items"][2]
            if change == "owner":
                pod["metadata"]["ownerReferences"][0]["uid"] = "foreign"
            elif change == "image":
                pod["spec"]["containers"][0]["image"] = "foreign"
            elif change == "node":
                pod["spec"]["nodeName"] = "controller"
            elif change == "resources":
                pod["spec"]["containers"][0]["resources"]["limits"]["memory"] = "2Gi"
            elif change == "oom":
                pod["status"]["containerStatuses"] = [{"name": "user-container",
                    "lastState": {"terminated": {"reason": "OOMKilled"}}}]
            elif change == "scale":
                value["deployments"]["items"][0]["spec"]["replicas"] = 6
            else:
                value["revisions"]["items"][0]["metadata"]["annotations"][
                    "autoscaling.knative.dev/max-scale"] = "20"
            with self.subTest(change=change), self.assertRaises(ValueError) as caught:
                verify_scaling(value)
            self.assertNotIsInstance(caught.exception, ReadinessPending)

    def test_complete_chain_binds_both_containers_and_ready_route(self):
        """Both exact native container IDs and the ready revision are retained."""
        proof = verify(snapshot())
        self.assertEqual(proof["host"], "classify.example.com")
        self.assertEqual(proof["revision"], "revision")
        self.assertEqual({row["role"] for row in proof["pods"][0]["containers"]},
                         {"function", "queue-proxy"})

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
