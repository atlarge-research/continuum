"""Acquire hash-bound Knative release files and render their finite offline transforms."""

from collections import Counter
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import urllib.parse
import urllib.request

import yaml

from input.configuration.descriptor_discovery import resolve_image_pins
from input.configuration.image_requirements import ImageDeclaration

SOURCE = json.loads(Path(__file__).with_name("source_manifest.json").read_text(encoding="utf-8"))
ROUTE_DOMAIN = "continuum.test"
ROLES = ("activator", "autoscaler", "controller", "webhook", "queue-proxy",
         "kourier-controller", "envoy")
_WORKLOADS = {
    ("knative-serving", "activator"): ("activator", "activator"),
    ("knative-serving", "autoscaler"): ("autoscaler", "autoscaler"),
    ("knative-serving", "controller"): ("controller", "controller"),
    ("knative-serving", "webhook"): ("webhook", "webhook"),
    ("knative-serving", "net-kourier-controller"): ("controller", "kourier-controller"),
    ("kourier-system", "3scale-kourier-gateway"): ("kourier-gateway", "envoy"),
}


class ReleaseSourceRedirect(urllib.request.HTTPRedirectHandler):
    """Follow only TLS release downloads without exposing signed redirect queries."""

    @staticmethod
    def validate(url):
        """Reject downgrades, credentials and unrelated artifact origins before contact."""
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc not in {
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
        }:
            raise ValueError("Knative release download origin differs from its fixed HTTPS sources")

    # urllib defines the redirect callback's positional signature.
    # pylint: disable-next=too-many-positional-arguments
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.validate(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_sources():
    """Read only the exact finite pinned release members before any manifest parsing."""
    opener = urllib.request.build_opener(ReleaseSourceRedirect())
    files = {}
    for name, expected in sorted(SOURCE["files"].items()):
        ReleaseSourceRedirect.validate(expected["url"])
        request = urllib.request.Request(expected["url"], headers={"Accept-Encoding": "identity"})
        try:
            with opener.open(request, timeout=30) as response:
                ReleaseSourceRedirect.validate(response.geturl())
                raw = response.read(expected["bytes"] + 1)
        except OSError as error:
            # HTTPError may contain a signed artifact URL. Keep useful nonsecret diagnostics.
            raise ValueError(
                f"Knative release acquisition failed for {name}: "
                f"{type(error).__name__}, status={getattr(error, 'code', None)}"
            ) from None
        if len(raw) != expected["bytes"] or hashlib.sha256(raw).hexdigest() != expected["sha256"]:
            raise ValueError(f"Knative release source length or hash differs: {name}")
        files[name] = raw
    return files
_NODE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def resource_groups(selection, resources):
    """Require the complete explicit cloud assignment and its controller/worker partition."""
    if (len({vm.vm_id for vm in resources}) != len(resources)
        or {vm.vm_id for vm in resources} != set(selection.assigned_vm_ids)
        or any(vm.tier != "cloud" or vm.tags.get("role") not in {"controller", "worker"}
               for vm in resources)):
        raise ValueError("Knative resources differ from the complete selected cloud assignment")
    controllers = tuple(sorted(vm.vm_id for vm in resources if vm.tags["role"] == "controller"))
    workers = tuple(sorted(vm.vm_id for vm in resources if vm.tags["role"] == "worker"))
    if len(controllers) != 1 or not workers:
        raise ValueError("Knative requires exactly one controller and assigned workers")
    return controllers, workers


def _pins(value):
    if (not isinstance(value, Mapping)
        or any(not isinstance(pin, Mapping) for pin in value.values())):
        raise ValueError("Knative requires the complete immutable image pin table")
    return resolve_image_pins({role: dict(pin) for role, pin in value.items()},
                              Path("knative"), "image_pins", set(ROLES))


def reviewed_image_pins():
    """Return recorded metadata pins for explicit offline use, without runtime qualification."""
    return _pins(SOURCE["image_metadata"]["pins"])


def image_declarations(selection, owner, resources, _actions):
    """Cover prewarm pulls on every provider node; actual descendants need live proof."""
    controllers, workers = resource_groups(selection, resources)
    return group_image_declarations(selection, owner, controllers, workers)


def group_image_declarations(selection, owner, controllers, workers):
    """Share the finite image obligations with runtime's admitted guest partition."""
    ids = controllers + workers
    if (len(controllers) != 1 or not workers or len(set(ids)) != len(ids)
        or set(ids) != set(selection.assigned_vm_ids)
        or any(not isinstance(vm_id, int) or isinstance(vm_id, bool) or vm_id < 1
               for vm_id in ids)):
        raise ValueError("Knative image groups differ from the complete selected assignment")
    pins = _pins(selection.config.get("image_pins"))
    return tuple(ImageDeclaration(
        owner, role, pins[role]["source_ref"], "knative-" + role,
        tuple(sorted(controllers + workers)) if role == "queue-proxy" else controllers,
        "linux/amd64", pins[role]["config_digest"],
    ) for role in sorted(ROLES))


def _identity(document):
    try:
        api, kind, metadata = document["apiVersion"], document["kind"], document["metadata"]
        name, namespace = metadata["name"], metadata.get("namespace", "")
        if (not all(isinstance(value, str) and value for value in (api, kind, name))
            or not isinstance(namespace, str)):
            raise ValueError("invalid object identity")
        return api.partition("/")[0] if "/" in api else "", kind, namespace, name
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid Knative object metadata") from exc


def _documents(files):
    if not isinstance(files, Mapping) or set(files) != set(SOURCE["files"]):
        raise ValueError("Knative source member set differs")
    for name, expected in sorted(SOURCE["files"].items()):
        raw = files[name]
        if (not isinstance(raw, bytes) or len(raw) != expected["bytes"]
            or hashlib.sha256(raw).hexdigest() != expected["sha256"]):
            raise ValueError(f"Knative source content changed: {name}")
    objects, duplicates = {}, Counter()
    allowed_duplicates = {tuple(row) for row in SOURCE["duplicate_crds"]}
    for name in sorted(files):
        try:
            for document in yaml.safe_load_all(files[name]):
                if document is None:
                    continue
                identity = _identity(document)
                if identity in objects:
                    if (identity not in allowed_duplicates or document != objects[identity]
                        or duplicates[identity]):
                        raise ValueError("unexpected or conflicting duplicate Knative object")
                    duplicates[identity] += 1
                else:
                    objects[identity] = document
        except yaml.YAMLError as exc:
            raise ValueError("invalid Knative source YAML") from exc
    if (set(objects) != {tuple(row) for row in SOURCE["objects"]}
        or set(duplicates) != allowed_duplicates):
        raise ValueError("Knative source object inventory differs")
    return objects


def check_collisions(inventory, existing):
    """Reject adoption, including apparently matching labels or object specifications."""
    if set(inventory).intersection(existing):
        raise ValueError("Knative installation object collision; adoption is unsupported")


def _placement(value):
    if (not isinstance(value, Mapping)
        or set(value) != {"controllers", "workers", "platform_nodes"}):
        raise ValueError("Knative placement requires exact admitted controller and worker sets")
    for names in value.values():
        if (not isinstance(names, tuple) or not names or len(set(names)) != len(names)
            or any(not isinstance(name, str) or _NODE_NAME.fullmatch(name) is None
                   for name in names)):
            raise ValueError("invalid Knative node names")
    controllers, workers = set(value["controllers"]), set(value["workers"])
    if (len(controllers) != 1 or controllers.intersection(workers)
        or set(value["platform_nodes"]) != controllers):
        raise ValueError(
            "Knative platform nodes must equal the exact provider control-plane subset"
        )
    return sorted(controllers)


def _references(refs, pins):
    pins = _pins(pins)
    if not isinstance(refs, Mapping) or set(refs) != set(ROLES):
        raise ValueError("Knative requires exactly seven verified image references")
    authorities = set()
    for role, ref in refs.items():
        match = re.fullmatch(
            r"(127\.0\.0\.1:([0-9]+))/[a-z0-9_./:-]+@(sha256:[0-9a-f]{64})", ref,
        ) if isinstance(ref, str) else None
        if (match is None or not 1024 <= int(match[2]) <= 65535
            or match[3] != pins[role]["source_ref"].partition("@")[2]):
            raise ValueError("Knative reference differs from its declared immutable image")
        authorities.add(match[1])
    if len(authorities) != 1:
        raise ValueError("Knative references require one admitted registry authority")


def _image_fields(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"image", "queue-sidecar-image"} and isinstance(child, str):
                yield child
            else:
                yield from _image_fields(child)
    elif isinstance(value, list):
        for child in value:
            yield from _image_fields(child)


def _place_platform(pod, nodes):
    if "initContainers" in pod or "nodeSelector" in pod or "tolerations" in pod:
        raise ValueError("unexpected Knative platform placement or init containers")
    affinity = pod.setdefault("affinity", {})
    if "nodeAffinity" in affinity:
        raise ValueError("unexpected Knative source node affinity")
    affinity["nodeAffinity"] = {"requiredDuringSchedulingIgnoredDuringExecution": {
        "nodeSelectorTerms": [{"matchExpressions": [{
            "key": "kubernetes.io/hostname", "operator": "In", "values": nodes,
        }]}],
    }}
    pod["tolerations"] = [{"key": key, "operator": "Exists", "effect": "NoSchedule"}
                          for key in ("node-role.kubernetes.io/control-plane",
                                      "node-role.kubernetes.io/master")]


def _order(identity):
    kind = identity[1]
    rank = {"CustomResourceDefinition": 0, "Namespace": 1, "ServiceAccount": 2,
            "ClusterRole": 2, "Role": 2, "ClusterRoleBinding": 3, "RoleBinding": 3,
            "ConfigMap": 4, "Secret": 4, "Service": 5, "Deployment": 6}
    return rank.get(kind, 7), identity


def render_manifests(files, image_refs, placement, image_pins):
    """Return deterministic manifest bytes and identities; never install or assert readiness."""
    nodes = _placement(placement)
    _references(image_refs, image_pins)
    objects = deepcopy(_documents(files))
    original_images = Counter(image for doc in objects.values() for image in _image_fields(doc))
    replaced_images = Counter()
    workloads = set()
    required = set()
    for identity, document in objects.items():
        _api, kind, namespace, name = identity
        if kind == "Deployment":
            slot = (namespace, name)
            if slot not in _WORKLOADS:
                raise ValueError("unexpected Knative workload")
            container_name, role = _WORKLOADS[slot]
            pod = document["spec"]["template"]["spec"]
            if (len(pod["containers"]) != 1
                or pod["containers"][0]["name"] != container_name):
                raise ValueError("unexpected Knative platform containers")
            container = pod["containers"][0]
            replaced_images[container["image"]] += 1
            container["image"] = image_refs[role]
            _place_platform(pod, nodes)
            workloads.add(slot)
        elif kind == "Image" and (namespace, name) == ("knative-serving", "queue-proxy"):
            replaced_images[document["spec"]["image"]] += 1
            document["spec"]["image"] = image_refs["queue-proxy"]
            required.add("queue-image")
        elif kind == "ConfigMap" and (namespace, name) == ("knative-serving", "config-deployment"):
            replaced_images[document["data"]["queue-sidecar-image"]] += 1
            document["data"]["queue-sidecar-image"] = image_refs["queue-proxy"]
            required.add("queue-config")
        elif kind == "ConfigMap" and (namespace, name) == ("knative-serving", "config-network"):
            document.setdefault("data", {})["ingress-class"] = (
                "kourier.ingress.networking.knative.dev"
            )
            required.add("ingress")
        elif kind == "ConfigMap" and (namespace, name) == ("knative-serving", "config-features"):
            document.setdefault("data", {})["kubernetes.podspec-affinity"] = "enabled"
            required.add("worker-affinity")
        elif kind == "ConfigMap" and (namespace, name) == ("knative-serving", "config-domain"):
            document["data"] = {"_example": document.get("data", {}).get("_example", ""),
                                ROUTE_DOMAIN: ""}
            required.add("route-domain")
        elif kind == "Service" and (namespace, name) == ("kourier-system", "kourier"):
            spec = document["spec"]
            ports = {port["name"]: port for port in spec["ports"]}
            if (spec["type"] != "LoadBalancer" or set(ports) != {"http2", "https"}
                or len(spec["ports"]) != 2 or ports["http2"]["port"] != 80
                or ports["http2"]["targetPort"] != 8080):
                raise ValueError("unexpected Kourier external service")
            spec["type"] = "NodePort"
            ports["http2"]["nodePort"] = 31080
            spec["ports"] = [ports["http2"]]
            required.add("service")
    if (workloads != set(_WORKLOADS) or original_images != replaced_images
        or required != {"queue-image", "queue-config", "ingress", "service", "worker-affinity",
                        "route-domain"}):
        raise ValueError("Knative image or object transform closure differs")
    inventory = tuple(sorted(objects, key=_order))
    rendered = {f"{index:03d}.yaml": yaml.safe_dump(objects[identity], sort_keys=True).encode()
                for index, identity in enumerate(inventory)}
    return rendered, inventory
