"""Bind stock Kubernetes to the verified per-guest image and Flannel inputs."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

import yaml

from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage, PreparedImageBatch
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.image_requirements import verified_image_ref

FLANNEL_MANIFEST_SHA256 = "8ed2000245afcb87a85419059bace600f184a89acf48700fb7efb460bf58193c"
FLANNEL_PINS = (
    (
        "flannel", "ghcr.io/flannel-io/flannel:v0.28.0",
        "sha256:236e6e75882b57b2887e352d35ac2a19e3cdf45baeeccfb0742f5be31f89ff2d",
        "sha256:ec06883d6281264e38dabec21f0136a113a27b8f0e1393160fb42f1b5dd82b0c",
    ),
    (
        "flannel-cni-plugin", "ghcr.io/flannel-io/flannel-cni-plugin:v1.8.0-flannel1",
        "sha256:ca893e9cd54e800818ba3b181dfc380d776a831a8e51e0866dd56f50b4e61653",
        "sha256:bb28ded63816ef094b17e6d91e875e41e239c6b1eedfbdbbf07048b799af63e0",
    ),
)
KUBE_IMAGE_SLOTS = (
    ("kube-apiserver", "kube-apiserver", None, True),
    ("kube-controller-manager", "kube-controller-manager", None, True),
    ("kube-scheduler", "kube-scheduler", None, True),
    ("etcd", "etcd", "3.5.7-0", True),
    ("kube-proxy", "kube-proxy", None, False),
    ("coredns", "coredns/coredns", "v1.10.1", False),
    ("pause", "pause", "3.9", False),
)
FLANNEL_CONTAINERS = {
    "containers": {"kube-flannel": "flannel"},
    "initContainers": {"install-cni": "flannel", "install-cni-plugin": "flannel-cni-plugin"},
}


@dataclass(frozen=True)
class RuntimeImage:
    """Staged image identity and the guests authorized to pull it."""

    role: str
    alias: str
    immutable_ref: str
    config_digest: str
    vm_ids: tuple[int, ...]


@dataclass(frozen=True)
class KubernetesAssets:
    """Verified inputs carried into the stock software phase."""

    authority: str
    images: tuple[RuntimeImage, ...]
    flannel_manifest: str

    @property
    def kubeadm_aliases(self):
        """Return the exact seven aliases rendered by the pinned kubeadm."""
        roles = {slot[0] for slot in KUBE_IMAGE_SLOTS}
        return tuple(image.alias for image in self.images if image.role in roles)

    def image(self, role):
        """Look up a required image by its unique planned role."""
        return next(image for image in self.images if image.role == role)


def _image_fields(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "image":
                yield item
            else:
                yield from _image_fields(item)
    elif isinstance(value, list):
        for item in value:
            yield from _image_fields(item)


def render_flannel(source: bytes, refs: dict[str, str]) -> str:
    """Check upstream bytes before rewriting only the three expected image fields."""
    if (
        not isinstance(source, bytes)
        or hashlib.sha256(source).hexdigest() != FLANNEL_MANIFEST_SHA256
    ):
        raise ValueError("Flannel manifest checksum does not match the pinned release")
    source_refs = {role: tag for role, tag, _leaf, _config in FLANNEL_PINS}
    authority = re.compile(r"127\.0\.0\.1:[0-9]+/[^@]+@sha256:[0-9a-f]{64}")
    if set(refs) != set(source_refs) or not all(authority.fullmatch(ref) for ref in refs.values()):
        raise ValueError("Flannel requires exact loopback digest references")
    try:
        documents = list(yaml.safe_load_all(source))
        daemonsets = [document for document in documents if document["kind"] == "DaemonSet"]
        daemon, = daemonsets
        if (
            daemon["metadata"]["name"] != "kube-flannel-ds"
            or daemon["metadata"]["namespace"] != "kube-flannel"
        ):
            raise ValueError("unexpected Flannel DaemonSet")
        pod = daemon["spec"]["template"]["spec"]
        for section, expected in FLANNEL_CONTAINERS.items():
            containers = pod[section]
            if (
                len(containers) != len(expected)
                or {row["name"] for row in containers} != set(expected)
            ):
                raise ValueError("unexpected Flannel containers")
            for row in containers:
                if row["image"] != source_refs[expected[row["name"]]]:
                    raise ValueError("unexpected Flannel image")
        expected_images = [
            source_refs[role]
            for section in FLANNEL_CONTAINERS.values()
            for role in section.values()
        ]
        if sorted(_image_fields(documents)) != sorted(expected_images):
            raise ValueError("unexpected image fields in the Flannel release")
        rendered = source.decode("utf-8")
        for role, tag in source_refs.items():
            count = 2 if role == "flannel" else 1
            if rendered.count("image: " + tag) != count or rendered.count(tag) != count:
                raise ValueError("unexpected Flannel image field count")
            rendered = rendered.replace("image: " + tag, "image: " + refs[role])
        return rendered
    except (KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"unexpected pinned Flannel manifest structure: {exc}") from exc


def _expected_images(module, targets, declarations):
    """Share the module's one finite stock image table across install and verification."""
    owner = f"software.module:{module.id}"
    selected = {decl.role: decl for decl in declarations if decl.owner == owner}
    nodes = tuple(sorted(guest.vm_id for _resource, guest in targets))
    controllers = tuple(
        guest.vm_id for resource, guest in targets if resource.tags.get("role") == "controller"
    )
    pins = module.config["image_pins"]
    expected = {
        role: (
            f"{role}:{tag or module.config['kube_version']}", controllers if control else nodes,
            pins[role]["source_ref"], pins[role]["config_digest"],
        )
        for role, _source, tag, control in KUBE_IMAGE_SLOTS
    }
    expected.update({
        role: (role, nodes, f"{tag.rsplit(':', 1)[0]}@{leaf}", config)
        for role, tag, leaf, config in FLANNEL_PINS
    })
    if set(selected) != set(expected) or len(controllers) != 1:
        raise ValueError("Kubernetes requires every planned stock and Flannel image")
    return owner, selected, expected


def retained_kubernetes_assets(module, targets, declarations, batch, authority, flannel_source):
    """Bind expected installed identities from authenticated metadata, without staging authority."""
    if (not isinstance(batch, PreparedImageBatch) or batch.declarations != tuple(declarations)
        or re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", authority) is None
        or not 1024 <= int(authority.rpartition(":")[2]) <= 65535):
        raise ValueError("Kubernetes requires exact retained image metadata and authority")
    owner, selected, expected = _expected_images(module, targets, declarations)
    images = []
    for role, (alias, ids, source, config) in sorted(expected.items()):
        declaration = selected[role]
        identity = batch.sources.get((source, "linux/amd64", config))
        if (declaration.owner != owner or declaration.local_name != alias
            or declaration.target_vm_ids != ids or declaration.source_ref != source
            or declaration.platform != "linux/amd64"
            or declaration.expected_config_digest != config or identity is None
            or identity.manifest_digest != declaration.source_manifest_digest
            or identity.config_digest != config or identity.platform != "linux/amd64"):
            raise ValueError(f"unverified retained Kubernetes image binding for {role}")
        images.append(RuntimeImage(role, f"{authority}/{alias}",
                                   f"{authority}/{alias.partition(':')[0]}@{identity.manifest_digest}",
                                   config, ids))
    flannel = render_flannel(flannel_source, {image.role: image.immutable_ref for image in images
                                             if image.role in {"flannel", "flannel-cni-plugin"}})
    return KubernetesAssets(authority, tuple(images), flannel)


def prepare_kubernetes_assets(
    module, targets, declarations, staged, forwards: RegistryForwards, flannel_source,
) -> KubernetesAssets:
    """Bind exact live forwarded guests to the Kubernetes owner's staged image identities."""
    if not isinstance(forwards, RegistryForwards):
        raise ValueError("Kubernetes requires verified registry forward handles")
    registry = forwards.registry
    if (
        not isinstance(registry, OwnedRegistry)
        or registry.guest_authority != registry.loopback
        or registry.listener_nonce is None
    ):
        raise ValueError("Kubernetes requires the owned forwarded loopback registry")
    bound = {guest.vm_id: guest for guest in forwards.guests}
    if len(bound) != len(forwards.guests) or any(
        bound.get(guest.vm_id) != guest for _resource, guest in targets
    ):
        raise ValueError("Kubernetes images must be forwarded to every exact assigned guest")
    owner, selected, expected = _expected_images(module, targets, declarations)
    staged_by_alias = {
        image.local_name: image for image in staged if isinstance(image, StagedImage)
    }
    if len(staged_by_alias) != len(staged):
        raise ValueError("invalid or duplicate staged image records")
    verified = {alias: image.immutable_ref for alias, image in staged_by_alias.items()}
    images = []
    for role, (alias, vm_ids, source_ref, config_digest) in sorted(expected.items()):
        declaration = selected[role]
        staged_image = staged_by_alias.get(alias)
        if (
            declaration.local_name != alias or declaration.target_vm_ids != vm_ids
            or declaration.source_ref != source_ref
            or declaration.expected_config_digest != config_digest
            or declaration.platform != "linux/amd64" or staged_image is None
            or (owner, role) not in staged_image.bindings
            or staged_image.identity.platform != declaration.platform
            or staged_image.identity.manifest_digest != declaration.source_manifest_digest
            or staged_image.identity.config_digest != declaration.expected_config_digest
        ):
            raise ValueError(f"unverified Kubernetes image binding for {role}")
        reference = verified_image_ref(declarations, verified, registry.loopback, owner, role)
        images.append(RuntimeImage(
            role, f"{registry.loopback}/{alias}", reference,
            staged_image.identity.config_digest, vm_ids,
        ))
    flannel = render_flannel(flannel_source, {
        image.role: image.immutable_ref for image in images
        if image.role in {"flannel", "flannel-cni-plugin"}
    })
    forwards.assert_live()
    return KubernetesAssets(registry.loopback, tuple(images), flannel)


def check_kubeadm_aliases(output, expected):
    """Require kubeadm to render the exact local aliases and no duplicates."""
    if sorted(output) != sorted(expected):
        raise ValueError("rendered kubeadm aliases differ from verified registry aliases")


def check_containerd_config(payload, authority, pause):
    """Check the running CRI's actual sandbox and registry configuration."""
    try:
        config = payload["config"]
        registry = config["registry"]
        if (
            config["sandboxImage"] == pause
            and not registry.get("configPath")
            and registry["mirrors"] == {authority: {"endpoint": ["http://" + authority]}}
        ):
            return
    except (KeyError, TypeError, AttributeError):
        pass
    raise ValueError("effective containerd config lacks the exact loopback mirror and pinned pause")


def check_cri_image(payload, reference, config_digest):
    """Require both verified leaf repository identity and config image ID."""
    try:
        status = payload["status"]
        digests = status["repoDigests"]
        if status["id"] == config_digest and isinstance(digests, list) and reference in digests:
            return
    except (KeyError, TypeError):
        pass
    raise ValueError(f"CRI image differs from the verified identity for {reference}")


def check_pause_container(payload, sandbox_id, reference, alias):
    """Bind CRI sandbox metadata to its selected ID and an admitted pause reference."""
    try:
        actual = payload["info"]["image"]
        if payload["status"]["id"] == sandbox_id and actual in (reference, alias):
            return actual
    except (KeyError, TypeError):
        pass
    raise ValueError("runtime sandbox does not use the selected ID and pinned pause image")


def _check_container_status(pod, section, expected, assets, *, flannel=False):
    status_key = "initContainerStatuses" if section == "initContainers" else "containerStatuses"
    declared = {row["name"]: row["image"] for row in pod["spec"][section]}
    rows = pod["status"][status_key]
    observed = {row["name"]: row for row in rows}
    if (
        set(declared) != set(expected)
        or set(observed) != set(expected)
        or len(rows) != len(expected)
    ):
        raise ValueError("Kubernetes pod containers differ from the expected component")
    for name, role in expected.items():
        image = assets.image(role)
        status = observed[name]
        reference = image.immutable_ref if flannel else image.alias
        identity = status["imageID"]
        if identity.startswith(("containerd://", "docker-pullable://")):
            identity = identity.split("://", 1)[1]
        complete = (
            status["state"]["terminated"]["exitCode"] == 0 if section == "initContainers"
            else status["ready"] is True
        )
        if (
            declared[name] != reference
            or identity not in {image.immutable_ref, image.config_digest}
            or not complete
        ):
            raise ValueError(f"Kubernetes pod image or readiness mismatch for {role}")


def check_system_pods(payload, nodes, controller, assets):
    """Verify the fresh cluster's exact active Pod set and sandbox expectations."""
    all_nodes = set(nodes)
    coverage = {}
    active = set()
    coredns_replicas = 0
    expected_sandboxes = {name: set() for name in nodes}
    static = {slot[0] for slot in KUBE_IMAGE_SLOTS if slot[3]}
    try:
        for pod in payload["items"]:
            metadata = pod["metadata"]
            name, namespace = metadata["name"], metadata["namespace"]
            phase = pod["status"]["phase"]
            if phase in {"Succeeded", "Failed"}:
                continue
            identity = namespace, name
            if identity in active:
                raise ValueError(f"duplicate active Kubernetes pod {namespace}/{name}")
            active.add(identity)
            if namespace == "kube-flannel" and name.startswith("kube-flannel-ds-"):
                role = "flannel"
                for section, expected in FLANNEL_CONTAINERS.items():
                    _check_container_status(pod, section, expected, assets, flannel=True)
            elif namespace == "kube-system":
                role = next((item for item in (*sorted(static), "kube-proxy", "coredns")
                             if name.startswith(item + "-")), None)
                if role is None:
                    raise ValueError(f"unexpected active Kubernetes pod {namespace}/{name}")
                _check_container_status(pod, "containers", {role: role}, assets)
            else:
                raise ValueError(f"unexpected active Kubernetes pod {namespace}/{name}")
            if phase != "Running":
                raise ValueError(f"assigned Kubernetes pod {namespace}/{name} is not Running")
            node = pod["spec"]["nodeName"]
            if node not in all_nodes:
                raise ValueError("Kubernetes pod is not placed on an assigned node")
            expected_sandboxes[node].add(identity)
            placed = coverage.setdefault(role, set())
            if node in placed and role != "coredns":
                raise ValueError(f"duplicate Kubernetes component {role} on {node}")
            placed.add(node)
            if role == "coredns":
                coredns_replicas += 1
        if coredns_replicas != 2:
            raise ValueError("stock Kubernetes requires exactly two active CoreDNS replicas")
        if (
            any(coverage.get(role) != {controller} for role in static)
            or any(coverage.get(role) != all_nodes for role in ("kube-proxy", "flannel"))
        ):
            raise ValueError("Kubernetes system pod placement is incomplete")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid Kubernetes system pod identity payload") from exc
    return expected_sandboxes


def ready_sandbox_ids(payload, expected):
    """Match each expected Kubernetes Pod to a unique active CRI sandbox."""
    selected = {}
    try:
        for row in payload["items"]:
            metadata = row["metadata"]
            identity = metadata["namespace"], metadata["name"]
            if row["state"] != "SANDBOX_READY":
                continue
            if identity not in expected:
                raise ValueError(f"unexpected READY CRI sandbox {identity[0]}/{identity[1]}")
            sandbox = row["id"]
            if identity in selected or not re.fullmatch(r"[0-9a-f]{64}", sandbox):
                raise ValueError("duplicate or invalid Kubernetes sandbox identity")
            selected[identity] = sandbox
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid CRI sandbox list") from exc
    if set(selected) != expected or len(set(selected.values())) != len(selected):
        raise ValueError("CRI sandboxes do not match running Kubernetes pods")
    return tuple(selected[key] for key in sorted(selected))
