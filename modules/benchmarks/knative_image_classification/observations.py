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


def verify(snapshot, *, namespace, service_uid, workers, references, options,
           require_ready=True, procedure=contract.PROCEDURE):
    """Validate every replica while keeping desired, ready and terminating counts distinct."""
    # Keep each native ancestor visible rather than inferring ownership from a selector.
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    service = snapshot["service"]
    if (service["metadata"].get("uid") != service_uid
        or service["metadata"].get("name") != contract.service_name(procedure)
        or service["metadata"].get("namespace") != namespace):
        raise ValueError("Knative Service identity differs")
    chain = [service]
    for key, kind in (("configurations", "Service"), ("revisions", "Configuration"),
                      ("deployments", "Revision"), ("replicasets", "Deployment")):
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
    configuration, revision, deployment, replica_set = chain[1], chain[2], chain[3], chain[4]
    expected = contract.service_manifest(namespace, namespace.removeprefix("continuum-"),
        workers, references["function"], options, procedure=procedure)
    desired = expected["spec"]["template"]["spec"]
    annotations = expected["spec"]["template"]["metadata"]["annotations"]
    for observed in (service.get("spec", {}).get("template", {}).get("metadata", {}).get(
            "annotations", {}), revision["metadata"].get("annotations", {})):
        if any(observed.get(key) != value for key, value in annotations.items()):
            raise ValueError("Knative function scaling or queue annotations differ")
    if revision["spec"].get("affinity") != desired["affinity"]:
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
    if (status.get("latestReadyRevisionName") != revision_name
        or status.get("latestCreatedRevisionName") != revision_name):
        raise ReadinessPending("Knative Service has not made the selected revision ready")
    if require_ready and not all(ready(obj) for obj in (service, configuration, revision)):
        raise ReadinessPending("Knative workload ancestors are not ready")
    traffic = status.get("traffic", [])
    if (len(traffic) != 1 or traffic[0].get("revisionName") != revision_name
        or traffic[0].get("percent") != 100):
        raise ValueError("Knative ready traffic differs from the sole selected revision")
    host = contract.route_host(status.get("url"))
    replicas = deployment["spec"].get("replicas")
    if (not isinstance(replicas, int) or isinstance(replicas, bool)
        or not 0 <= replicas <= options["max_scale"]):
        raise ValueError("Knative Deployment desired scale exceeds the configured bound")
    pods = []
    identities = set()
    container_ids = set()
    for pod in snapshot["pods"]["items"]:
        metadata = pod["metadata"]
        if (metadata.get("namespace") != namespace or not metadata.get("uid")
            or not metadata.get("name") or metadata["uid"] in identities
            or metadata["name"] in identities):
            raise ValueError("Unexpected additional or duplicate Knative workload Pod")
        identities.update((metadata["uid"], metadata["name"]))
        owner(pod, replica_set, "ReplicaSet")
        binding = _pod(pod, workers, references, options, desired)
        for row in binding["containers"]:
            if row["container_id"] in container_ids:
                raise ValueError("Duplicate Knative native container identity")
            container_ids.add(row["container_id"])
        pods.append(binding)
    terminating = sum(pod["terminating"] for pod in pods)
    active = len(pods) - terminating
    ready_count = sum(pod["ready"] for pod in pods)
    if active > options["max_scale"]:
        raise ValueError("Knative active scale exceeds the configured bound")
    if require_ready and (not ready_count or not replicas
        or deployment.get("status", {}).get("observedGeneration", 0)
        < deployment["metadata"].get("generation", 1)):
        raise ReadinessPending("Knative function Deployment has no current ready replica")
    if options["max_scale"] == 1 and (len(pods) != 1 or ready_count != 1):
        raise ReadinessPending("Fixed single Knative function Pod is not ready")
    return {"host": host, "revision": revision_name,
        "ancestry": {obj["kind"]: {key: obj["metadata"][key] for key in ("name", "uid")}
                     for obj in chain},
        "desired_replicas": replicas, "active_replicas": active,
        "ready_replicas": ready_count,
        "pending_replicas": sum(not pod["ready"] and not pod["terminating"] for pod in pods),
        "terminating_replicas": terminating, "pods": pods}


def _pod(pod, workers, references, options, desired):
    """Check immutable policy even on an unscheduled or terminating owned replica."""
    # pylint: disable=too-many-locals,too-many-boolean-expressions
    if pod["spec"].get("nodeName") not in (None, "", *workers):
        raise ValueError("Knative function is on an unassigned node")
    spec = pod["spec"]
    if spec.get("affinity") != desired["affinity"]:
        raise ValueError("Knative function worker affinity differs")
    if spec.get("initContainers") or spec.get("ephemeralContainers"):
        raise ValueError("Unexpected Knative workload containers")
    containers = {row["name"]: row for row in spec["containers"]}
    if len(spec["containers"]) != 2 or set(containers) != {"user-container", "queue-proxy"}:
        raise ValueError("Knative function must have only its function and queue proxy")
    function = containers["user-container"]
    if (function.get("command") != desired["containers"][0].get("command")
        or function.get("args") != desired["containers"][0].get("args")):
        raise ValueError("Knative function arguments differ")
    resources.check_pod_resources(
        function["resources"], resources.allocations(options)["subscriber"])
    queue = containers["queue-proxy"]
    for name, role in (("user-container", "function"), ("queue-proxy", "queue-proxy")):
        if containers[name].get("image") != references[role]:
            raise ValueError("Knative workload image differs")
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
    if (len({row["name"] for row in statuses}) != len(statuses)
        or any(row["name"] not in containers for row in statuses)):
        raise ValueError("Unexpected Knative workload container status")
    terminating = bool(pod["metadata"].get("deletionTimestamp"))
    is_ready = (not terminating and spec.get("nodeName") in workers
        and pod.get("status", {}).get("phase") == "Running"
        and any(row.get("type") == "Ready" and row.get("status") == "True"
                for row in pod.get("status", {}).get("conditions", []))
        and len(statuses) == 2
        and all(row.get("ready") and "running" in row.get("state", {}) for row in statuses))
    observed = []
    for row in statuses:
        container = containers[row["name"]]
        role = "function" if row["name"] == "user-container" else "queue-proxy"
        native_id = row.get("containerID", "")
        if not native_id and not is_ready:
            continue
        if re.fullmatch(r"containerd://[0-9a-f]{64}", native_id) is None:
            raise ValueError("Invalid Knative workload native container ID")
        observed.append({"role": role, "pod_uid": pod["metadata"]["uid"],
                         "namespace": pod["metadata"]["namespace"],
                         "pod": pod["metadata"]["name"], "container": container,
                         "container_id": row["containerID"].split("://")[1]})
    return {"pod_uid": pod["metadata"]["uid"], "pod": pod["metadata"]["name"],
            "node": spec.get("nodeName"), "phase": pod.get("status", {}).get("phase"),
            "ready": is_ready, "terminating": terminating, "containers": observed}
