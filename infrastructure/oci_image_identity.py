"""Authenticate OCI and Docker runnable image manifests and configs from raw bytes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from input.configuration.image_requirements import (
    is_supported_image_platform,
    is_valid_sha256_digest,
)


OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
_DESCRIPTOR_TYPES = {
    OCI_MANIFEST: (
        "application/vnd.oci.image.config.v1+json",
        frozenset(
            f"application/vnd.oci.image.layer{kind}.v1.tar{compression}"
            for kind in ("", ".nondistributable")
            for compression in ("", "+gzip", "+zstd")
        ),
    ),
    DOCKER_MANIFEST: (
        "application/vnd.docker.container.image.v1+json",
        frozenset({
            "application/vnd.docker.image.rootfs.diff.tar.gzip",
            "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip",
        }),
    ),
}


@dataclass(frozen=True)
class BlobDescriptor:
    """Content address, declared byte size and media type of one blob."""

    digest: str
    size: int
    media_type: str


@dataclass(frozen=True)
class LeafManifest:
    """Authenticated runnable manifest and its ordered references."""

    digest: str
    config: BlobDescriptor
    layers: tuple[BlobDescriptor, ...]


@dataclass(frozen=True)
class ImageIdentity:
    """Runnable manifest identity with an authenticated config and platform."""

    manifest: LeafManifest
    platform: str

    @property
    def manifest_digest(self) -> str:
        """Return the runnable manifest's content address."""
        return self.manifest.digest

    @property
    def config_digest(self) -> str:
        """Return the platform config's content address."""
        return self.manifest.config.digest

    @property
    def layers(self) -> tuple[BlobDescriptor, ...]:
        """Return the layer descriptors in manifest order."""
        return self.manifest.layers


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate image identity JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"Invalid image identity JSON constant: {value}")


def _load_object(blob, label):
    try:
        value = json.loads(blob.decode("utf-8"), object_pairs_hook=_unique_keys,
                           parse_constant=_invalid_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"Invalid {label} JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {label} JSON object")
    return value


def _require_digest(blob, expected, label):
    if (
        not isinstance(blob, bytes)
        or not is_valid_sha256_digest(expected)
        or f"sha256:{hashlib.sha256(blob).hexdigest()}" != expected
    ):
        raise ValueError(f"Invalid or mismatched {label} digest")


def _descriptor(value, media_types, label):
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {label} descriptor")
    media_type = value.get("mediaType")
    size = value.get("size")
    digest = value.get("digest")
    if (
        not isinstance(media_type, str)
        or media_type not in media_types
        or not is_valid_sha256_digest(digest)
    ):
        raise ValueError(f"Invalid {label} descriptor")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError(f"Invalid {label} descriptor size")
    return BlobDescriptor(digest, size, media_type)


def verify_leaf_manifest(manifest_bytes: bytes, expected_manifest_digest: str) -> LeafManifest:
    """Authenticate a runnable leaf and return the config address for subsequent retrieval."""
    _require_digest(manifest_bytes, expected_manifest_digest, "manifest")
    manifest = _load_object(manifest_bytes, "manifest")
    schema = manifest.get("schemaVersion")
    media_type = manifest.get("mediaType")
    layers = manifest.get("layers")
    if (
        not isinstance(schema, int)
        or schema != 2
        or not isinstance(media_type, str)
        or media_type not in _DESCRIPTOR_TYPES
        or not isinstance(layers, list)
    ):
        raise ValueError("Expected a runnable schema-2 image manifest")
    config_type, layer_types = _DESCRIPTOR_TYPES[media_type]
    config = _descriptor(manifest.get("config"), (config_type,), "config")
    return LeafManifest(expected_manifest_digest, config, tuple(
        _descriptor(layer, layer_types, "layer") for layer in layers
    ))


def verify_leaf(
    manifest_bytes: bytes,
    config_bytes: bytes,
    expected_manifest_digest: str,
    platform: str,
    *,
    expected_config_digest: str | None = None,
) -> ImageIdentity:
    """Authenticate a runnable manifest and config for the exact expected image platform."""
    manifest = verify_leaf_manifest(manifest_bytes, expected_manifest_digest)
    return verify_leaf_config(
        manifest, config_bytes, platform, expected_config_digest=expected_config_digest,
    )


def verify_leaf_config(
    manifest: LeafManifest,
    config_bytes: bytes,
    platform: str,
    *,
    expected_config_digest: str | None = None,
) -> ImageIdentity:
    """Bind the config and platform to the leaf returned by verify_leaf_manifest."""
    if expected_config_digest is not None and expected_config_digest != manifest.config.digest:
        raise ValueError("Manifest does not match the expected config digest")
    _require_digest(config_bytes, manifest.config.digest, "config")
    if len(config_bytes) != manifest.config.size:
        raise ValueError("Invalid or mismatched config size")
    config = _load_object(config_bytes, "config")
    rootfs = config.get("rootfs")
    if not isinstance(rootfs, dict) or rootfs.get("type") != "layers":
        raise ValueError("Invalid image config rootfs type")
    diff_ids = rootfs.get("diff_ids")
    if (
        not isinstance(diff_ids, list)
        or len(diff_ids) != len(manifest.layers)
        or not all(is_valid_sha256_digest(diff_id) for diff_id in diff_ids)
    ):
        raise ValueError("Invalid image config rootfs diff_ids for manifest layers")
    os_name = config.get("os")
    architecture = config.get("architecture")
    variant = config.get("variant", "")
    observed = (os_name, architecture, variant)
    if not is_supported_image_platform(platform):
        raise ValueError(f"Unsupported expected image platform: {platform!r}")
    expected_os, expected_arch, *expected_variant = platform.split("/")
    if observed != (expected_os, expected_arch, expected_variant[0] if expected_variant else ""):
        raise ValueError(f"Image config platform {observed!r} does not match {platform!r}")
    return ImageIdentity(manifest, platform)
