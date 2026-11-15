"""Bind a ready single-revision service to its owned worker containers."""

import re

from modules.benchmarks.image_classification import resources
from modules.benchmarks.knative_image_classification import contract
from modules.software.knative.observations import ReadinessPending


def owner(obj, parent, kind):
    """Require one exact controller owner, including its native UID."""
    owners = [row for row in obj["metadata"].get("ownerReferences", ())
              if row.get("controller") is True]
    if (len(owners) != 1 or owners[0].get("kind") != kind
        or owners[0].get("name") != parent["metadata"]["name"]
        or not parent["metadata"].get("uid")
        or owners[0].get("uid") != parent["metadata"]["uid"]):
        raise ValueError("Knative workload controller owner UID differs")


def ready(obj):
    """Observe the current generation, rather than a previous ready revision."""
    return (obj.get("status", {}).get("observedGeneration", 0)
            >= obj["metadata"].get("generation", 1)
            and any(row.get("type") == "Ready" and row.get("status") == "True"
                    for row in obj.get("status", {}).get("conditions", [])))


def verify(snapshot, *, namespace, service_uid, worker, references, options):
    """Return exact native container bindings only for the complete fixed-replica chain."""
    # This fixed chain deliberately keeps each native ancestor visible to the checks.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    service = snapshot["service"]
    if (service["metadata"].get("uid") != service_uid
        or service["metadata"].get("name") != contract.SERVICE
        or service["metadata"].get("namespace") != namespace):
        raise ValueError("Knative Service identity differs")
    chain = [service]
    for key, kind in (("configurations", "Service"), ("revisions", "Configuration"),
                      ("deployments", "Revision"), ("replicasets", "Deployment"),
                      ("pods", "ReplicaSet")):
        objects = snapshot[key]["items"]
        if not objects:
            raise ReadinessPending("Knative workload descendants are not present")
        if len(objects) != 1:
            raise ValueError("Unexpected additional Knative workload descendant: " + key)
        obj, = objects
        if (obj["metadata"].get("namespace") != namespace
            or not obj["metadata"].get("uid") or obj["metadata"].get("deletionTimestamp")):
            raise ValueError("Knative workload descendant identity differs")
        owner(obj, chain[-1], kind)
        chain.append(obj)
    configuration, revision, deployment, pod = chain[1], chain[2], chain[3], chain[5]
    expected = contract.service_manifest(namespace, namespace.removeprefix("continuum-"),
                                         (worker,), references["function"], options)
    desired = expected["spec"]["template"]["spec"]
    for spec in (revision["spec"], pod["spec"]):
        if spec.get("affinity") != desired["affinity"]:
            raise ValueError("Knative function worker affinity differs")
    if (revision["spec"].get("containerConcurrency") != 1
        or revision["spec"].get("timeoutSeconds") != desired["timeoutSeconds"]):
        raise ValueError("Knative Revision concurrency or request timeout differs")
    declared, = revision["spec"]["containers"]
    for field in ("name", "image", "args", "command"):
        if declared.get(field) != desired["containers"][0].get(field):
            raise ValueError("Knative Revision function declaration differs: " + field)
    resources.check_pod_resources(
        declared["resources"], resources.allocations(options)["subscriber"])
    revision_name = revision["metadata"]["name"]
    status = service.get("status", {})
    if (not all(ready(obj) for obj in (service, configuration, revision))
        or status.get("latestReadyRevisionName") != revision_name
        or status.get("latestCreatedRevisionName") != revision_name):
        raise ReadinessPending("Knative Service has not made the selected revision ready")
    traffic = status.get("traffic", [])
    if (len(traffic) != 1 or traffic[0].get("revisionName") != revision_name
        or traffic[0].get("percent") != 100):
        raise ValueError("Knative ready traffic differs from the sole selected revision")
    host = contract.route_host(status.get("url"))
    if (deployment["spec"].get("replicas") != 1
        or deployment.get("status", {}).get("observedGeneration", 0)
        < deployment["metadata"].get("generation", 1)
        or any(deployment.get("status", {}).get(field, 0) != 1 for field in
               ("readyReplicas", "availableReplicas", "updatedReplicas"))):
        raise ReadinessPending("Knative function Deployment is not ready")
    if pod["spec"].get("nodeName") not in (None, "", worker):
        raise ValueError("Knative function is on an unassigned node")
    spec = pod["spec"]
    if spec.get("initContainers") or spec.get("ephemeralContainers"):
        raise ValueError("Unexpected Knative workload containers")
    containers = {row["name"]: row for row in spec["containers"]}
    if len(spec["containers"]) != 2 or set(containers) != {"user-container", "queue-proxy"}:
        raise ValueError("Knative function must have only its function and queue proxy")
    function = containers["user-container"]
    if function.get("command") or function.get("args") != ["--threads", str(options["threads"])]:
        raise ValueError("Knative function arguments differ")
    resources.check_pod_resources(
        function["resources"], resources.allocations(options)["subscriber"])
    queue = containers["queue-proxy"]
    # The queue proxy has intentionally different requests and limits.
    for category, cpu, memory in (("requests", 100, 100 * 2**20),
                                 ("limits", 1000, 256 * 2**20)):
        resources.check_pod_resources({key: queue["resources"][category]
                                       for key in ("requests", "limits")},
                                      {"cpu_millicores": cpu, "memory_bytes": memory})
    statuses = pod.get("status", {}).get("containerStatuses", [])
    for row in statuses:
        if any(row.get(key, {}).get("terminated", {}).get("reason") == "OOMKilled"
               for key in ("state", "lastState")):
            raise ValueError("Knative workload container was OOMKilled")
    if pod.get("status", {}).get("phase") in {"Failed", "Succeeded"}:
        raise ValueError("Knative workload Pod terminated")
    if (pod["spec"].get("nodeName") != worker or pod.get("status", {}).get("phase") != "Running"
        or not any(row.get("type") == "Ready" and row.get("status") == "True"
                   for row in pod.get("status", {}).get("conditions", []))
        or len(statuses) != 2 or {row["name"] for row in statuses} != set(containers)
        or any(not row.get("ready") or "running" not in row.get("state", {}) for row in statuses)):
        raise ReadinessPending("Knative function Pod is not ready")
    observed = []
    for row in statuses:
        container = containers[row["name"]]
        role = "function" if row["name"] == "user-container" else "queue-proxy"
        if container["image"] != references[role]:
            raise ValueError("Knative workload image differs")
        if re.fullmatch(r"containerd://[0-9a-f]{64}", row.get("containerID", "")) is None:
            raise ValueError("Invalid Knative workload native container ID")
        observed.append({"role": role, "pod_uid": pod["metadata"]["uid"], "namespace": namespace,
                         "pod": pod["metadata"]["name"], "container": container,
                         "container_id": row["containerID"].split("://")[1]})
    return {"host": host, "revision": revision_name, "pod_uid": pod["metadata"]["uid"],
            "containers": observed}
