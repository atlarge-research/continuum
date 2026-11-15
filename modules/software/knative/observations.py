"""Check native platform identities and readiness without performing cluster operations."""

from decimal import Decimal, InvalidOperation
import re


class ReadinessPending(ValueError):
    """Correctly owned platform objects have not become ready yet."""


def _key(obj):
    metadata = obj["metadata"]
    return metadata.get("namespace", ""), metadata["name"]


def _index(objects):
    indexed = {_key(obj): obj for obj in objects}
    if len(indexed) != len(objects):
        raise ValueError("Duplicate native Knative object identity")
    return indexed


def _owner(obj, kind, parent):
    owners = [owner for owner in obj["metadata"].get("ownerReferences", ())
              if owner.get("controller") is True]
    if (len(owners) != 1 or owners[0].get("kind") != kind
        or owners[0].get("name") != parent["metadata"]["name"]
        or not parent["metadata"].get("uid")
        or owners[0].get("uid") != parent["metadata"]["uid"]):
        raise ValueError("Knative controller owner UID differs")


def _quantity(value):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(m|Ki|Mi|Gi|Ti)?", str(value))
    if match is None:
        raise ValueError("Unsupported native resource quantity")
    factors = {None: 1, "m": Decimal("0.001"), "Ki": 1024, "Mi": 1024**2,
               "Gi": 1024**3, "Ti": 1024**4}
    try:
        return Decimal(match[1]) * factors[match[2]]
    except InvalidOperation as error:
        raise ValueError("Invalid native resource quantity") from error


def _resources(value):
    return {kind: {name: _quantity(quantity) for name, quantity in fields.items()}
            for kind, fields in value.items()}


def verify_nodes(payload, guests):
    """Match the entire selected provider to admitted guest addresses and system UUIDs."""
    expected = {guest.name.replace("_", ""): guest for guest in guests}
    actual = payload["items"]
    if (len(actual) != len(expected)
        or {node["metadata"]["name"] for node in actual} != set(expected)):
        raise ValueError("Knative provider node set differs")
    for node in actual:
        guest = expected[node["metadata"]["name"]]
        status = node["status"]
        addresses = [item["address"] for item in status["addresses"]
                     if item["type"] == "InternalIP"]
        if (addresses != [guest.ip] or status["nodeInfo"].get("systemUUID") != guest.uuid
            or status["nodeInfo"].get("kubeletVersion") != "v1.35.0"
            or status["nodeInfo"].get("containerRuntimeVersion") != "containerd://2.3.6"):
            raise ValueError("Knative provider guest identity or runtime version differs")
        if not any(c.get("type") == "Ready" and c.get("status") == "True"
                   for c in status.get("conditions", [])):
            raise ReadinessPending("Knative provider node is not ready")


def verify_container(payload, observed, config_digest):
    """Bind Kubernetes Pod/container IDs to native CRI image and configured resources."""
    status, info = payload["status"], payload["info"]
    container = observed["container"]
    labels = {"io.kubernetes.pod.uid": observed["pod_uid"],
              "io.kubernetes.pod.name": observed["pod"],
              "io.kubernetes.pod.namespace": observed["namespace"],
              "io.kubernetes.container.name": container["name"]}
    if (status.get("id") != observed["container_id"]
        or status.get("state") != "CONTAINER_RUNNING"
        or status.get("imageRef") != container["image"] or status.get("imageId") != config_digest
        or any(status.get("labels", {}).get(key) != value for key, value in labels.items())):
        raise ValueError("Knative native container identity or image differs")
    limits = container.get("resources", {}).get("limits", {})
    resources = info["runtimeSpec"]["linux"]["resources"]
    if "cpu" in limits:
        cpu = resources["cpu"]
        if (cpu.get("period", 0) <= 0
            or Decimal(cpu.get("quota", -1)) / Decimal(cpu["period"]) != _quantity(limits["cpu"])):
            raise ValueError("Knative native configured CPU limit differs")
    if "memory" in limits and resources["memory"].get("limit") != _quantity(limits["memory"]):
        raise ValueError("Knative native configured memory limit differs")


def _pod_spec(actual, expected, *, admitted_pod=False):
    if (actual.get("initContainers") or actual.get("ephemeralContainers")
        or len(actual.get("containers", ())) != len(expected["containers"])):
        raise ValueError("Unexpected Knative platform containers")
    for observed, desired in zip(actual["containers"], expected["containers"]):
        for field in ("name", "image", "command", "args"):
            if observed.get(field) != desired.get(field):
                raise ValueError("Knative platform container declaration differs: " + field)
        if _resources(observed.get("resources", {})) != _resources(desired.get("resources", {})):
            raise ValueError("Knative platform resource declarations differ")
    for field in ("affinity",):
        if actual.get(field) != expected.get(field):
            raise ValueError("Knative platform placement declaration differs")
    tolerations = list(actual.get("tolerations", ()))
    for required in expected.get("tolerations", ()):
        if required not in tolerations:
            raise ValueError("Knative platform toleration differs")
        tolerations.remove(required)
    allowed = [{"key": key, "operator": "Exists", "effect": "NoExecute",
                "tolerationSeconds": 300} for key in
               ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable")]
    if tolerations and (not admitted_pod or any(item not in allowed for item in tolerations)):
        raise ValueError("Unexpected Knative platform toleration")


def verify_workloads(documents, snapshot, controller):
    """Bind six rendered Deployments to native ready descendants and the ingress route.

    The smaller synthetic test closure uses the same rules. No CRI or kernel claim
    follows from these Kubernetes API observations alone.
    """
    desired = _index([obj for obj in documents.values() if obj["kind"] == "Deployment"])
    deployments = _index(snapshot["deployments"])
    replicas = _index(snapshot["replicasets"])
    pods = _index(snapshot["pods"])
    if not set(deployments) <= set(desired):
        raise ValueError("Undeclared Knative Deployment")
    pending = set(desired) - set(deployments)
    for key, deployment in deployments.items():
        if not deployment["metadata"].get("uid"):
            raise ValueError("Missing Knative Deployment UID")
        _pod_spec(deployment["spec"]["template"]["spec"],
                  desired[key]["spec"]["template"]["spec"])
        if deployment["spec"].get("replicas", 1) != desired[key]["spec"].get("replicas", 1):
            raise ValueError("Knative platform replica declaration differs")
        status = deployment.get("status", {})
        if (status.get("observedGeneration", 0) < deployment["metadata"].get("generation", 1)
            or any(status.get(field, 0) != 1 for field in
                   ("readyReplicas", "availableReplicas", "updatedReplicas"))):
            pending.add(key)
    parents = {}
    for key, replica in replicas.items():
        owners = replica["metadata"].get("ownerReferences", ())
        parent = next((deployments.get((key[0], owner.get("name"))) for owner in owners
                       if owner.get("controller") is True), None)
        if parent is None:
            raise ValueError("Foreign Knative ReplicaSet")
        _owner(replica, "Deployment", parent)
        parents[key] = parent
    containers, by_deployment, ready_pods = [], {}, {}
    for key, pod in pods.items():
        owners = pod["metadata"].get("ownerReferences", ())
        replica = next((replicas.get((key[0], owner.get("name"))) for owner in owners
                        if owner.get("controller") is True), None)
        if replica is None:
            raise ValueError("Foreign Knative Pod")
        _owner(pod, "ReplicaSet", replica)
        parent = parents[_key(replica)]
        parent_key = _key(parent)
        by_deployment.setdefault(parent_key, []).append(pod)
        _pod_spec(pod["spec"], desired[parent_key]["spec"]["template"]["spec"], admitted_pod=True)
        if pod["spec"].get("nodeName") not in (None, "", controller):
            raise ValueError("Knative platform Pod is on the wrong node")
        statuses = pod.get("status", {}).get("containerStatuses", [])
        for status in statuses:
            reasons = [status.get(field, {}).get("terminated", {}).get("reason")
                       for field in ("state", "lastState")]
            if "OOMKilled" in reasons:
                raise ValueError("Knative platform container was OOMKilled")
        if (pod.get("status", {}).get("phase") in {"Failed", "Succeeded"}
            or pod["metadata"].get("deletionTimestamp")):
            raise ValueError("Knative platform Pod is terminated or being deleted")
        ready = (pod["spec"].get("nodeName") == controller
                 and pod.get("status", {}).get("phase") == "Running"
                 and any(c.get("type") == "Ready" and c.get("status") == "True"
                         for c in pod["status"].get("conditions", [])))
        expected_names = {c["name"] for c in pod["spec"]["containers"]}
        if len(statuses) != len(expected_names) or {s["name"] for s in statuses} != expected_names:
            ready = False
        for status in statuses:
            if not status.get("ready") or "running" not in status.get("state", {}):
                ready = False
            if ready:
                container_id = status.get("containerID", "")
                if re.fullmatch(r"containerd://[0-9a-f]{64}", container_id) is None:
                    raise ValueError("Invalid Knative native container identity")
                container = next(c for c in pod["spec"]["containers"]
                                 if c["name"] == status["name"])
                containers.append({"pod_uid": pod["metadata"]["uid"], "namespace": key[0],
                                   "pod": key[1], "container_id": container_id.split("://")[1],
                                   "container": container})
        if not ready:
            pending.add(parent_key)
        else:
            ready_pods[key] = pod
    for key in desired:
        if len(by_deployment.get(key, [])) > 1:
            raise ValueError("Unexpected additional Knative platform Pod")
        if not by_deployment.get(key):
            pending.add(key)
    _ingress(documents, snapshot, pods, ready_pods, pending)
    if pending:
        raise ReadinessPending("Knative platform is not ready: " + str(sorted(pending)))
    return {"deployments": {"/".join(key): obj["metadata"]["uid"]
                            for key, obj in deployments.items()}, "containers": containers}


def _ingress(documents, snapshot, pods, ready_pods, pending):
    expected = next(obj for obj in documents.values()
                    if obj["kind"] == "Service" and _key(obj) == ("kourier-system", "kourier"))
    service = _index(snapshot["services"]).get(_key(expected))
    if service is None:
        pending.add(_key(expected))
        return
    actual, desired = service["spec"], expected["spec"]
    if (not service["metadata"].get("uid") or actual.get("type") != "NodePort"
        or len(actual.get("ports", ())) != 1
        or any(actual["ports"][0].get(field) != desired["ports"][0].get(field)
               for field in ("name", "port", "targetPort", "nodePort"))):
        raise ValueError("Knative ingress Service differs")
    found = False
    for endpoint_slice in snapshot["endpointslices"]:
        metadata = endpoint_slice["metadata"]
        if (metadata.get("namespace"), metadata.get("labels", {}).get(
                "kubernetes.io/service-name")) != _key(service):
            continue
        _owner(endpoint_slice, "Service", service)
        if endpoint_slice.get("ports") != [{"name": "http2", "port": 8080, "protocol": "TCP"}]:
            raise ValueError("Knative ingress EndpointSlice port differs")
        for endpoint in endpoint_slice.get("endpoints", []):
            ref = endpoint.get("targetRef", {})
            pod = pods.get((ref.get("namespace"), ref.get("name")))
            if pod is None:
                if endpoint.get("conditions", {}).get("ready") is True:
                    raise ValueError("Knative ingress points to an unknown ready Pod")
                continue
            if (ref.get("kind") != "Pod" or ref.get("uid") != pod["metadata"].get("uid")
                or endpoint.get("addresses") != [pod["status"].get("podIP")]
                or _key(pod)[0] != "kourier-system"):
                raise ValueError("Knative ingress EndpointSlice Pod identity differs")
            if (endpoint.get("conditions", {}).get("ready") is True
                and _key(pod) in ready_pods):
                found = True
    if not found:
        pending.add(_key(service))
