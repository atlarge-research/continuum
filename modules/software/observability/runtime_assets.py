"""Admit one immutable kube-prometheus release and its finite image/placement transforms."""

from collections import Counter
from copy import deepcopy
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
import tarfile
import urllib.request

import yaml

from input.configuration.image_requirements import ImageDeclaration
from input.configuration.runtime_receipt import read_json_object

SOURCE_COMMIT = "1155c2e69edc68938e6a6ad7a89355c7ddbba551"
ARCHIVE_ROOT = "kube-prometheus-" + SOURCE_COMMIT
ARCHIVE_URL = (
    "https://codeload.github.com/prometheus-operator/kube-prometheus/tar.gz/" + SOURCE_COMMIT
)
ARCHIVE_SIZE = 538688
ARCHIVE_SHA256 = "8bcfbea2ea461665ecb7ed1534cfbd84ac98b5bc33ab1d67e67d492a2481d3ed"
_SOURCE = read_json_object(Path(__file__).with_name("source_manifest.json"), "monitoring source")
SOURCE_FILES = _SOURCE["files"]
SOURCE_OBJECTS = tuple(_SOURCE["objects"])
IMAGE_PINS = {row["role"]: row for row in _SOURCE["images"]}

# Filename, Kubernetes kind/name, and exact named containers (or CR operand).
WORKLOADS: dict[str, tuple[str, str, dict[str, str]]] = {
    "grafana-deployment.yaml": ("Deployment", "grafana", {"grafana": "grafana"}),
    "blackboxExporter-deployment.yaml": (
        "Deployment",
        "blackbox-exporter",
        {
            "blackbox-exporter": "blackbox-exporter",
            "module-configmap-reloader": "configmap-reload",
            "kube-rbac-proxy": "kube-rbac-proxy",
        },
    ),
    "kubeStateMetrics-deployment.yaml": (
        "Deployment",
        "kube-state-metrics",
        {
            "kube-state-metrics": "kube-state-metrics",
            "kube-rbac-proxy-main": "kube-rbac-proxy",
            "kube-rbac-proxy-self": "kube-rbac-proxy",
        },
    ),
    "nodeExporter-daemonset.yaml": (
        "DaemonSet",
        "node-exporter",
        {"node-exporter": "node-exporter", "kube-rbac-proxy": "kube-rbac-proxy"},
    ),
    "prometheusOperator-deployment.yaml": (
        "Deployment",
        "prometheus-operator",
        {"prometheus-operator": "prometheus-operator", "kube-rbac-proxy": "kube-rbac-proxy"},
    ),
    "prometheusAdapter-deployment.yaml": (
        "Deployment",
        "prometheus-adapter",
        {"prometheus-adapter": "prometheus-adapter"},
    ),
    "prometheus-prometheus.yaml": ("Prometheus", "k8s", {"prometheus": "prometheus"}),
    "alertmanager-alertmanager.yaml": ("Alertmanager", "main", {"alertmanager": "alertmanager"}),
}


def image_declarations(selection, owner, resources, _actions):
    """Declare the complete release, separately from its controller playbook action."""
    nodes = tuple(vm.vm_id for vm in resources)
    workers = tuple(vm.vm_id for vm in resources if vm.tags.get("role") == "worker")
    if not nodes or not workers:
        raise ValueError(f"{selection.id}: observability requires assigned cloud workers")
    return tuple(
        ImageDeclaration(
            owner,
            role,
            pin["source_ref"],
            "observability-" + role,
            nodes if role in {"node-exporter", "kube-rbac-proxy"} else workers,
            "linux/amd64",
            pin["config_digest"],
        )
        for role, pin in sorted(IMAGE_PINS.items())
    )


class _SameOrigin(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if newurl != ARCHIVE_URL:
            raise ValueError("monitoring archive redirect differs from its fixed HTTPS source")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_source():
    """Read bounded TLS-verified bytes from the fixed release source, without a cache."""
    # Reject a changed origin before making the redirected request, including HTTP downgrades.
    request = urllib.request.Request(ARCHIVE_URL, headers={"Accept-Encoding": "identity"})
    with urllib.request.build_opener(_SameOrigin()).open(request, timeout=30) as response:
        if response.geturl() != ARCHIVE_URL:
            raise ValueError("monitoring archive source URL changed")
        contents = response.read(ARCHIVE_SIZE + 1)
    if len(contents) != ARCHIVE_SIZE or hashlib.sha256(contents).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("monitoring archive length or digest mismatch")
    return contents


def verify_sources(files):
    """Require the exact release-member set and bytes before parsing or mutation."""
    if set(files) != set(SOURCE_FILES):
        raise ValueError("monitoring source member set differs from the pinned release")
    for name, expected in SOURCE_FILES.items():
        raw = files[name]
        if len(raw) != expected["size"] or hashlib.sha256(raw).hexdigest() != expected["sha256"]:
            raise ValueError(f"monitoring source member changed: {name}")


def read_archive(contents):
    """Manually read allowlisted regular members; never extract archive paths."""
    files, seen, total = {}, set(), 0
    try:
        with tarfile.open(fileobj=io.BytesIO(contents), mode="r:gz") as archive:
            for index, member in enumerate(archive):
                path = PurePosixPath(member.name)
                if (
                    index >= 400
                    or path.as_posix() in seen
                    or path.is_absolute()
                    or ".." in path.parts
                    or not path.parts
                    or path.parts[0] != ARCHIVE_ROOT
                    or path.as_posix() != member.name.rstrip("/")
                    or not (member.isfile() or member.isdir())
                    or member.size > 2 * 1024 * 1024
                ):
                    raise ValueError("invalid monitoring source archive member")
                seen.add(path.as_posix())
                total += member.size
                if total > 8 * 1024 * 1024:
                    raise ValueError("monitoring source archive exceeds its expansion bound")
                name = path.relative_to(ARCHIVE_ROOT).as_posix()
                if name in SOURCE_FILES:
                    if not member.isfile():
                        raise ValueError("monitoring source file is not regular")
                    files[name] = archive.extractfile(member).read(SOURCE_FILES[name]["size"] + 1)
    except (tarfile.TarError, OSError) as exc:
        raise ValueError(f"invalid monitoring source archive: {exc}") from exc
    verify_sources(files)
    return files


def manifest_inventory(files):
    """Flatten only the three release List types; parse setup identities without re-emission."""
    result, seen = [], set()
    lists = {"RoleList": "Role", "RoleBindingList": "RoleBinding", "ConfigMapList": "ConfigMap"}
    for name, raw in sorted(files.items()):
        if not name.startswith("manifests/"):
            continue
        (document,) = yaml.load_all(raw, Loader=yaml.BaseLoader)
        kind = document["kind"]
        if kind.endswith("List"):
            if kind not in lists or not isinstance(document.get("items"), list):
                raise ValueError("unexpected monitoring List kind or shape")
            children = document["items"]
            if any(child.get("kind") != lists[kind] for child in children):
                raise ValueError("unexpected monitoring List child kind")
        else:
            children = [document]
        for child in children:
            try:
                row = {
                    "api_version": child["apiVersion"],
                    "kind": child["kind"],
                    "name": child["metadata"]["name"],
                    "namespace": child["metadata"].get("namespace"),
                }
                identity = tuple(row.values())
                if (
                    any(
                        not isinstance(row[key], str) or not row[key]
                        for key in ("api_version", "kind", "name")
                    )
                    or identity in seen
                ):
                    raise ValueError("duplicate or invalid monitoring object identity")
                seen.add(identity)
                result.append(row)
            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError("invalid monitoring object metadata") from exc
    return tuple(
        sorted(
            result,
            key=lambda row: (
                row["api_version"],
                row["kind"],
                row["namespace"] or "",
                row["name"],
            ),
        )
    )


def image_fields(value):
    """Enumerate explicit images and the one image-bearing operator argument."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "image" and isinstance(child, str):
                yield child
            else:
                yield from image_fields(child)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, str) and child.startswith("--prometheus-config-reloader="):
                yield child.partition("=")[2]
            else:
                yield from image_fields(child)


def node_affinity(names):
    """Build the sole permitted hostname placement constraint."""
    if (
        not names
        or len(set(names)) != len(names)
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name)
            for name in names
        )
    ):
        raise ValueError("invalid monitoring node names")
    return {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {
                    "matchExpressions": [
                        {"key": "kubernetes.io/hostname", "operator": "In", "values": sorted(names)}
                    ],
                }
            ]
        }
    }


def render_manifests(files, refs, nodes, workers):
    """Keep setup/other bytes exact and rewrite only eight known workload documents."""
    verify_sources(files)
    node_affinity(nodes)
    node_affinity(workers)
    if not set(workers) < set(nodes) or len(nodes) != len(workers) + 1:
        raise ValueError("monitoring workers must be the assigned nodes except their controller")
    if set(refs) != set(IMAGE_PINS) or any(
        not re.fullmatch(r"127\.0\.0\.1:[0-9]+/[^@]+@sha256:[0-9a-f]{64}", ref)
        for ref in refs.values()
    ):
        raise ValueError("monitoring requires exact verified loopback image references")
    expected = Counter(
        pin["tag"]
        for workload in WORKLOADS.values()
        for role in workload[2].values()
        for pin in [IMAGE_PINS[role]]
    )
    expected[IMAGE_PINS["prometheus-config-reloader"]["tag"]] += 1
    originals = {
        name: yaml.safe_load(raw)
        for name, raw in files.items()
        if name.startswith("manifests/") and "/setup/" not in name
    }
    if (
        Counter(image for document in originals.values() for image in image_fields(document))
        != expected
    ):
        raise ValueError("unexpected monitoring image or generated operand")
    result = dict(files)
    for file, workload in WORKLOADS.items():
        kind, name = workload[:2]
        containers = workload[2]
        key = "manifests/" + file
        document = deepcopy(originals[key])
        if (
            document["kind"] != kind
            or document["metadata"]["name"] != name
            or document["metadata"]["namespace"] != "monitoring"
        ):
            raise ValueError("unexpected monitoring workload identity")
        if kind in {"Prometheus", "Alertmanager"}:
            pod = document["spec"]
            if any(field in pod for field in ("thanos", "containers", "initContainers")):
                raise ValueError("unexpected monitoring generated operand")
            pod["image"] = refs[next(iter(containers.values()))]
        else:
            pod = document["spec"]["template"]["spec"]
            if "initContainers" in pod or {c["name"] for c in pod["containers"]} != set(containers):
                raise ValueError("unexpected monitoring containers")
            for container in pod["containers"]:
                role = containers[container["name"]]
                if container["image"] != IMAGE_PINS[role]["tag"]:
                    raise ValueError("unexpected monitoring image binding")
                container["image"] = refs[role]
                if name == "prometheus-operator" and container["name"] == "prometheus-operator":
                    old = (
                        "--prometheus-config-reloader="
                        + IMAGE_PINS["prometheus-config-reloader"]["tag"]
                    )
                    if container["args"].count(old) != 1:
                        raise ValueError("unexpected monitoring reloader argument")
                    container["args"] = [
                        (
                            "--prometheus-config-reloader=" + refs["prometheus-config-reloader"]
                            if arg == old
                            else arg
                        )
                        for arg in container["args"]
                    ]
        affinity = pod.setdefault("affinity", {})
        if "nodeAffinity" in affinity:
            raise ValueError("unexpected source node affinity")
        affinity["nodeAffinity"] = node_affinity(nodes if kind == "DaemonSet" else workers)
        result[key] = yaml.safe_dump(document, sort_keys=False).encode()
    expected_rendered = Counter()
    for role, pin in IMAGE_PINS.items():
        expected_rendered[refs[role]] += expected[pin["tag"]]
    actual = Counter(
        image
        for name, raw in result.items()
        if name.startswith("manifests/") and "/setup/" not in name
        for image in image_fields(yaml.safe_load(raw))
    )
    if actual != expected_rendered:
        raise ValueError("rendered monitoring images differ from the admitted roles")
    return result
