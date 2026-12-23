"""Legacy QEMU base preload selection, identity checks and guest pulls."""

from __future__ import annotations

import json
import logging
import os
import sys
from urllib.parse import quote

from input.configuration import config_access, image_requirements

from . import orchestration_schema

_LOCAL_MANIFEST_MEDIA_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
_LOCAL_MANIFEST_ACCEPT = "Accept: %s" % (", ".join(sorted(_LOCAL_MANIFEST_MEDIA_TYPES)),)
_MANIFEST_DESCRIPTOR_MEDIA_TYPES = {
    "application/vnd.oci.image.manifest.v1+json": {
        "config": {"application/vnd.oci.image.config.v1+json"},
        "layers": {
            "application/vnd.oci.image.layer.v1.tar",
            "application/vnd.oci.image.layer.v1.tar+gzip",
            "application/vnd.oci.image.layer.v1.tar+zstd",
            "application/vnd.oci.image.layer.nondistributable.v1.tar",
            "application/vnd.oci.image.layer.nondistributable.v1.tar+gzip",
            "application/vnd.oci.image.layer.nondistributable.v1.tar+zstd",
        },
    },
    "application/vnd.docker.distribution.manifest.v2+json": {
        "config": {"application/vnd.docker.container.image.v1+json"},
        "layers": {
            "application/vnd.docker.image.rootfs.diff.tar.gzip",
            "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip",
        },
    },
}


def _fail_prefetch_requirements(message):
    logging.error("Invalid prefetch image requirements: %s", message)
    sys.exit(1)


def _serialize_prefetch_requirements(requirements):
    return [
        {
            "source_ref": requirement.source_ref,
            "local_name": requirement.local_name,
            "owners": list(requirement.owners),
            "tier_targets": list(requirement.tier_targets),
        }
        for requirement in requirements
    ]


def get_prefetch_requirements(config):
    if "prefetch_image_requirements" not in config:
        _fail_prefetch_requirements("missing required config key 'prefetch_image_requirements'")

    requirements = config["prefetch_image_requirements"]
    if not isinstance(requirements, list):
        _fail_prefetch_requirements("prefetch_image_requirements must be a list")

    normalized = []
    for index, requirement in enumerate(requirements):
        requirement_prefix = "prefetch_image_requirements[%s]" % (index,)
        if not isinstance(requirement, dict):
            _fail_prefetch_requirements("%s must be a mapping" % (requirement_prefix,))

        source_ref = requirement.get("source_ref")
        local_name = requirement.get("local_name")
        if isinstance(source_ref, str):
            source_ref = source_ref.strip()
        if isinstance(local_name, str):
            local_name = local_name.strip()
        if not isinstance(source_ref, str) or not source_ref:
            _fail_prefetch_requirements("%s.source_ref must be a non-empty string" % (requirement_prefix,))
        if not isinstance(local_name, str) or not local_name:
            _fail_prefetch_requirements("%s.local_name must be a non-empty string" % (requirement_prefix,))

        owners = requirement.get("owners")
        if not isinstance(owners, list):
            _fail_prefetch_requirements("%s.owners must be a list" % (requirement_prefix,))
        owner_values = set()
        for owner in owners:
            if not isinstance(owner, str) or not owner.strip():
                _fail_prefetch_requirements(
                    "%s.owners must contain non-empty strings" % (requirement_prefix,)
                )
            owner_values.add(owner.strip())
        if not owner_values:
            _fail_prefetch_requirements("%s.owners must not be empty" % (requirement_prefix,))

        tier_targets = requirement.get("tier_targets")
        if not isinstance(tier_targets, list):
            _fail_prefetch_requirements("%s.tier_targets must be a list" % (requirement_prefix,))
        tier_values = set()
        for tier in tier_targets:
            if not isinstance(tier, str) or not tier.strip():
                _fail_prefetch_requirements(
                    "%s.tier_targets must contain non-empty strings" % (requirement_prefix,)
                )
            tier_values.add(tier.strip())

        normalized.append(
            {
                "source_ref": source_ref,
                "local_name": local_name,
                "owners": sorted(owner_values),
                "tier_targets": sorted(tier_values),
            }
        )
    return normalized


def has_prefetch_requirements(config):
    return bool(get_prefetch_requirements(config))


def resolve_prefetch_requirements(config):
    """Resolve and cache deterministic image requirements for this run."""
    try:
        requirements = image_requirements.discover_required_images(config)
    except ValueError as exc:
        logging.error("Failed to resolve image requirements: %s", exc)
        sys.exit(1)
    serialized = _serialize_prefetch_requirements(requirements)
    config["prefetch_image_requirements"] = serialized
    return serialized


def _registry_repo_name(local_name):
    local_name = str(local_name or "").strip()
    if not local_name:
        return ""
    if "@" in local_name:
        return local_name.split("@", 1)[0]
    last_slash = local_name.rfind("/")
    last_colon = local_name.rfind(":")
    if last_colon > last_slash:
        return local_name[:last_colon]
    return local_name


def _registry_tag_name(local_name):
    local_name = str(local_name or "").strip()
    if not local_name or "@" in local_name:
        return None
    last_slash = local_name.rfind("/")
    last_colon = local_name.rfind(":")
    if last_colon > last_slash:
        return local_name[last_colon + 1 :]
    return None


def _registry_has_digest(local_name):
    local_name = str(local_name or "").strip()
    return "@" in local_name


def _registry_descriptor_is_valid(descriptor, allowed_media_types):
    """Validate the required descriptor fields and the expected media-type family."""
    if not isinstance(descriptor, dict):
        return False
    if descriptor.get("mediaType") not in allowed_media_types:
        return False
    if not image_requirements.is_valid_sha256_digest(descriptor.get("digest")):
        return False
    size = descriptor.get("size")
    return isinstance(size, int) and not isinstance(size, bool) and size >= 0


def _registry_manifest_digest(config, machines, repo_name, tag_name):
    """Resolve exactly one canonical registry manifest digest for a tag."""
    encoded_repo = quote(repo_name, safe="/")
    encoded_tag = quote(tag_name, safe="")
    command = [
        "curl",
        "-fsS",
        "-I",
        "-H",
        _LOCAL_MANIFEST_ACCEPT,
        "%s/v2/%s/manifests/%s" % (config["registry"], encoded_repo, encoded_tag),
    ]
    output, error = machines[0].process(config, command)[0]
    if error or not output:
        return None
    digests = []
    for line in output:
        if not isinstance(line, str) or ":" not in line:
            continue
        name, value = line.split(":", 1)
        if name.strip().lower() == "docker-content-digest":
            digests.append(value.strip())
    if len(digests) != 1 or not image_requirements.is_valid_sha256_digest(digests[0]):
        return None
    return digests[0]


def _registry_manifest_identity(config, machines, repo_name, tag_name):
    """Return the immutable manifest/config identity for a strict runnable manifest."""
    manifest_digest = _registry_manifest_digest(config, machines, repo_name, tag_name)
    if manifest_digest is None:
        return None

    encoded_repo = quote(repo_name, safe="/")
    encoded_digest = quote(manifest_digest, safe=":")
    command = [
        "curl",
        "-fsS",
        "-H",
        _LOCAL_MANIFEST_ACCEPT,
        "%s/v2/%s/manifests/%s"
        % (config["registry"], encoded_repo, encoded_digest),
    ]
    output, error = machines[0].process(config, command)[0]
    if error or not output:
        return None
    try:
        payload = json.loads("\n".join(output))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    schema_version = payload.get("schemaVersion")
    manifest_media_type = payload.get("mediaType")
    descriptor_media_types = _MANIFEST_DESCRIPTOR_MEDIA_TYPES.get(manifest_media_type)
    manifest_config = payload.get("config")
    layers = payload.get("layers")
    if not (
        isinstance(schema_version, int)
        and not isinstance(schema_version, bool)
        and schema_version == 2
        and descriptor_media_types is not None
        and _registry_descriptor_is_valid(
            manifest_config, descriptor_media_types["config"]
        )
        and isinstance(layers, list)
        and all(
            _registry_descriptor_is_valid(layer, descriptor_media_types["layers"])
            for layer in layers
        )
    ):
        return None
    return manifest_digest, manifest_config["digest"]


def qemu_preload_base_names(config, base_names):
    """Return the existing QEMU preload scope (Kubernetes-family endpoints only)."""
    if config_access.orchestrator_name(config) in (
        "kubernetes", "kubeedge", "kubecontrol", "kube_kata"
    ):
        return [name for name in base_names if "endpoint" in name]
    return list(base_names)


def _base_preload_requirements(requirements, base_name):
    """Apply the same actual tier selection to preload and cache validation."""
    tier = orchestration_schema.tier_from_base_name(
        orchestration_schema.normalized_base_name(base_name)
    )
    return [requirement for requirement in requirements
            if not requirement["tier_targets"] or tier in requirement["tier_targets"]]


def qemu_base_preload_identities(config, machines, base_name):
    """Read only the registry identities actually preloaded into one QEMU base."""
    requirements = get_prefetch_requirements(config)
    if not requirements or not qemu_preload_base_names(config, [base_name]):
        return []
    identities = []
    for requirement in _base_preload_requirements(requirements, base_name):
        local_name = requirement["local_name"]
        repo_name = _registry_repo_name(local_name)
        tag_name = _registry_tag_name(local_name) or "latest"
        if _registry_has_digest(local_name):
            raise RuntimeError(
                "Unsupported QEMU base preload local digest reference: %s" % local_name
            )
        identity = _registry_manifest_identity(config, machines, repo_name, tag_name)
        if identity is None:
            raise RuntimeError("Cannot verify QEMU base preload identity: %s" % local_name)
        source = requirement["source_ref"]
        if image_requirements.source_ref_is_digest_pinned(source):
            expected = image_requirements.expected_local_config_digest(source)
            if expected is None or identity[1] != expected:
                raise RuntimeError("QEMU base preload does not match pinned source: %s" % source)
        identities.append({
            "image": os.path.join(config["registry"], local_name),
            "manifest_digest": identity[0],
            "config_digest": identity[1],
        })
    return sorted(identities, key=lambda item: item["image"])


def docker_pull(config, machines, base_names):
    """Pull required prefetched images into selected base images."""
    requirements = get_prefetch_requirements(config)
    if not base_names or not requirements:
        return

    logging.info("Pull docker containers into base images")

    for machine in machines:
        commands = []
        sshs = []
        for name, ip in zip(machine.base_names, machine.base_ips):
            name_r = orchestration_schema.normalized_base_name(name)
            if name_r not in base_names:
                continue

            for requirement in _base_preload_requirements(requirements, name_r):
                command = [
                    "docker",
                    "pull",
                    os.path.join(config["registry"], requirement["local_name"]),
                ]
                commands.append(command)
                sshs.append(orchestration_schema.guest_login_name(name) + "@" + ip)

        if commands:
            results = machines[0].process(config, commands, ssh=sshs)

            for ssh, (output, error) in zip(sshs, results):
                if error:
                    logging.error("Docker pull failed on %s: %s", ssh, "".join(error))
                    sys.exit(1)
                if not output:
                    logging.error("No output from docker pull on %s", ssh)
                    sys.exit(1)
