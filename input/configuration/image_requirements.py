"""Typed workload images, source identities and verified registry references."""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import AddressValueError, IPv4Address
from pathlib import PurePosixPath
from typing import Iterable, Mapping

_TEXT_TRANSLATION_PUBLISHER_SOURCE = (
    "redplanet00/continuum-text-translation-publisher"
    "@sha256:502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf"
)
_TEXT_TRANSLATION_SUBSCRIBER_SOURCE = (
    "redplanet00/continuum-text-translation-subscriber"
    "@sha256:9aac61a0a1f0fe8938db7283b7f09ab9f9c5f84d95467fa267e9ca3220aabd26"
)
_TEXT_TRANSLATION_PUBLISHER_CONFIG_DIGEST = (
    "sha256:5fab1472b1ba67c56b86dcb48c7d9aeee270604a42514f0edf6f853988f57cfe"
)
_TEXT_TRANSLATION_SUBSCRIBER_CONFIG_DIGEST = (
    "sha256:8973a8d27ba02c08b5dbbc43329a1c8f54c56a887945e3520cc10bab63167417"
)
_LOCAL_IMAGE_NAMES_BY_SOURCE = {
    _TEXT_TRANSLATION_PUBLISHER_SOURCE: "text_translation_publisher_en-nl-8aad73b-r1",
    _TEXT_TRANSLATION_SUBSCRIBER_SOURCE: "text_translation_subscriber_en-nl-8aad73b-r1",
}
_LOCAL_IMAGE_CONFIG_DIGEST_BY_SOURCE = {
    _TEXT_TRANSLATION_PUBLISHER_SOURCE: _TEXT_TRANSLATION_PUBLISHER_CONFIG_DIGEST,
    _TEXT_TRANSLATION_SUBSCRIBER_SOURCE: _TEXT_TRANSLATION_SUBSCRIBER_CONFIG_DIGEST,
}
_TRANSLATION_PLATFORM_MANIFESTS = {
    _TEXT_TRANSLATION_PUBLISHER_SOURCE:
        "sha256:131c660632302a286541d4d7c1e5e313751eae0d260a59d7929899af3c0a010f",
    _TEXT_TRANSLATION_SUBSCRIBER_SOURCE:
        "sha256:183227758afcf34482871ef704ffc6c26d2a3f616bab2b9cd2b9f8618f41d821",
}
_SHA256_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}\Z")
_REPOSITORY_COMPONENT = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
_AUTHORITY_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_NUMERIC_HOST_PART = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_OWNER_OR_ROLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
REGISTRY_GUEST_IMAGE_PLATFORMS = frozenset({"linux/amd64", "wasi/wasm"})
_PINNED_PLATFORMS = REGISTRY_GUEST_IMAGE_PLATFORMS | {"linux/arm64", "linux/arm64/v8"}


def is_valid_sha256_digest(value: object) -> bool:
    """Return whether a value is a canonical sha256 digest string."""
    return isinstance(value, str) and _SHA256_DIGEST_PATTERN.fullmatch(value) is not None


def is_supported_image_platform(value: object) -> bool:
    """Return whether the pinned-image path supports this exact image platform."""
    return isinstance(value, str) and value in _PINNED_PLATFORMS


def _has_registry_marker(value: str) -> bool:
    return "." in value or ":" in value or value == "localhost"


def _is_registry_authority(value: str) -> bool:
    host, separator, port = value.partition(":")
    return (
        _has_registry_marker(value)
        and len(host) <= 253
        and all(_AUTHORITY_LABEL.fullmatch(label) for label in host.split("."))
        and (not separator or bool(re.fullmatch(r"[1-9][0-9]{0,4}", port))
             and int(port) <= 65535)
    )


def _require_external_authority(authority: str) -> None:
    host = authority.partition(":")[0]
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Pinned image source cannot use a loopback registry authority")
    if all(_NUMERIC_HOST_PART.fullmatch(part) for part in host.split(".")):
        try:
            address = IPv4Address(host)
        except AddressValueError as exc:
            raise ValueError("Pinned image source requires a canonical numeric authority") from exc
        if str(address) != host:
            raise ValueError("Pinned image source requires a canonical numeric authority")
        if address.is_loopback or address.is_unspecified:
            raise ValueError("Pinned image source cannot use a loopback or unspecified authority")


def local_oci_archive_path(value: str) -> str | None:
    """Return the canonical absolute archive spelling for a pinned local source."""
    if not isinstance(value, str) or not value.startswith("oci-archive:"):
        return None
    path, separator, digest = value[len("oci-archive:"):].partition("@")
    parsed = PurePosixPath(path)
    canonical = (path.startswith("/") and not path.startswith("//")
                 and str(parsed) == path and ".." not in parsed.parts)
    if (not separator or not is_valid_sha256_digest(digest)
        or not canonical or any(ord(c) < 32 for c in path)):
        raise ValueError("Expected a canonical absolute OCI archive path and SHA-256 leaf pin")
    return path


def _validate_image_name(value: str, *, local: bool) -> str | None:
    """Check the supported repository/tag grammar and return the digest, if present."""
    if not isinstance(value, str) or not value:
        raise ValueError("Expected a nonempty image reference")
    if local_oci_archive_path(value) is not None:
        if local:
            raise ValueError("Local OCI archives are source references only")
        return value.partition("@")[2]
    reference, digest_separator, digest = value.partition("@")
    if digest_separator and (local or not is_valid_sha256_digest(digest)):
        raise ValueError(f"Invalid image digest reference: {value!r}")
    prefix, slash, name = reference.rpartition("/")
    repository_name, tag_separator, tag = name.partition(":")
    if tag_separator and (digest_separator or not _TAG.fullmatch(tag)):
        raise ValueError(f"Invalid image tag: {value!r}")
    if not (local or digest_separator or tag_separator):
        raise ValueError(f"Expected an explicit source tag or digest: {value!r}")
    repository = prefix.split("/") + [repository_name] if slash else [repository_name]
    first = repository[0]
    if len(repository) > 1 and _has_registry_marker(first):
        if local or not _is_registry_authority(first):
            raise ValueError(f"Invalid image registry authority: {value!r}")
        if digest_separator:
            _require_external_authority(first)
        repository = repository[1:]
    if (
        len("/".join(repository)) > 255
        or any(not _REPOSITORY_COMPONENT.fullmatch(part) for part in repository)
    ):
        raise ValueError(f"Invalid image repository: {value!r}")
    return digest if digest_separator else None


def external_tls_authority(source_ref: str) -> str:
    """Return the TLS registry authority for a validated immutable source reference."""
    if local_oci_archive_path(source_ref) is not None:
        raise ValueError("Local OCI archives have no external TLS authority")
    if _validate_image_name(source_ref, local=False) is None:
        raise ValueError("External TLS image source requires a pinned digest")
    first, separator, _ = source_ref.partition("/")
    return first if separator and _has_registry_marker(first) else "docker.io"


@dataclass(frozen=True)
class ImageDeclaration:
    """A module's image binding for one named role and explicitly planned guests."""

    owner: str
    role: str
    source_ref: str
    local_name: str
    target_vm_ids: tuple[int, ...]
    platform: str | None = None
    expected_config_digest: str | None = None

    def __post_init__(self):
        if any(
            not isinstance(part, str) or not _OWNER_OR_ROLE.fullmatch(part)
            for part in (self.owner, self.role)
        ):
            raise ValueError("Invalid image declaration owner or role")
        source_digest = _validate_image_name(self.source_ref, local=False)
        if local_oci_archive_path(self.source_ref) is not None and self.platform != "linux/amd64":
            raise ValueError("Local OCI archives require linux/amd64")
        _validate_image_name(self.local_name, local=True)
        if self.local_name.endswith(":latest"):
            object.__setattr__(self, "local_name", self.local_name.rsplit(":", 1)[0])
        if (
            not isinstance(self.target_vm_ids, tuple)
            or not self.target_vm_ids
            or any(
                not isinstance(vm_id, int) or isinstance(vm_id, bool) or vm_id < 1
                for vm_id in self.target_vm_ids
            )
            or len(set(self.target_vm_ids)) != len(self.target_vm_ids)
        ):
            raise ValueError("Image targets must be distinct positive VM IDs")
        object.__setattr__(self, "target_vm_ids", tuple(sorted(self.target_vm_ids)))
        if self.source_ref in _TRANSLATION_PLATFORM_MANIFESTS:
            config_digest = _LOCAL_IMAGE_CONFIG_DIGEST_BY_SOURCE[self.source_ref]
            if (
                self.platform != "linux/amd64"
                or self.local_name != _LOCAL_IMAGE_NAMES_BY_SOURCE[self.source_ref]
                or self.expected_config_digest not in (None, config_digest)
            ):
                raise ValueError("Translation image declaration disagrees with its trusted pin")
            object.__setattr__(self, "expected_config_digest", config_digest)
        if (source_digest is not None or self.platform is not None) and (
            not is_supported_image_platform(self.platform)
        ):
            raise ValueError("Image declaration requires a supported image platform")
        if self.expected_config_digest is not None and (
            source_digest is None or not is_valid_sha256_digest(self.expected_config_digest)
        ):
            raise ValueError("Invalid expected image config digest")

    @property
    def source_digest(self) -> str | None:
        """Return the digest pinned in the external source reference."""
        return self.source_ref.partition("@")[2] or None

    @property
    def source_manifest_digest(self) -> str | None:
        """Return the runnable leaf pin, using the trusted leaf for translation indexes."""
        return expected_source_manifest_digest(self.source_ref)


def expected_source_manifest_digest(source_ref: str) -> str | None:
    """Use only checked-in leaf identities; valid tagged inputs retain their unpinned value."""
    if not isinstance(source_ref, str):
        raise ValueError('Expected an image source reference')
    digest = source_ref.partition('@')[2] or None
    if digest is not None and not is_valid_sha256_digest(digest):
        raise ValueError('Invalid image source digest')
    return _TRANSLATION_PLATFORM_MANIFESTS.get(source_ref, digest)


def validate_image_declarations(
    declarations: Iterable[ImageDeclaration],
) -> tuple[ImageDeclaration, ...]:
    """Order declarations and reject conflicting bindings before registry access."""
    bindings = {}
    aliases = {}
    for declaration in declarations:
        if not isinstance(declaration, ImageDeclaration):
            raise ValueError("Expected a typed image declaration")
        binding = (declaration.owner, declaration.role)
        if binding in bindings:
            raise ValueError(f"Duplicate image declaration: {binding!r}")
        bindings[binding] = declaration
        identity = (
            declaration.source_ref, declaration.platform, declaration.expected_config_digest,
        )
        if aliases.setdefault(declaration.local_name, identity) != identity:
            raise ValueError(f"Conflicting image alias: {declaration.local_name!r}")
    return tuple(bindings[binding] for binding in sorted(bindings))


def verified_image_ref(
    declarations: Iterable[ImageDeclaration],
    verified_refs: Mapping[str, str],
    registry: str,
    owner: str,
    role: str,
    *, mapped_repository: str | None = None,
) -> str:
    """Resolve an execution's verified immutable image for an exact owner and role."""
    for declaration in validate_image_declarations(declarations):
        if (declaration.owner, declaration.role) == (owner, role):
            break
    else:
        raise ValueError(f"No image declaration for {(owner, role)!r}")

    if not isinstance(registry, str) or not _is_registry_authority(registry):
        raise ValueError("Invalid runtime image registry authority")
    if not isinstance(verified_refs, Mapping):
        raise ValueError("Missing verified runtime image references")
    repository = _local_repo_name(declaration.local_name)
    if mapped_repository is not None:
        _validate_image_name(mapped_repository, local=True)
        repository = _local_repo_name(mapped_repository)
    prefix = f"{registry}/{repository}@"
    verified = verified_refs.get(declaration.local_name)
    if not isinstance(verified, str) or not verified.startswith(prefix):
        raise ValueError(f"Missing or invalid verified image for {(owner, role)!r}")
    digest = verified[len(prefix):]
    if not is_valid_sha256_digest(digest):
        raise ValueError(f"Invalid verified image digest for {(owner, role)!r}")
    expected_digest = declaration.source_manifest_digest
    if expected_digest is not None and digest != expected_digest:
        raise ValueError(f"Unexpected verified image digest for {(owner, role)!r}")
    return verified


def expected_local_config_digest(source_ref: str) -> str | None:
    """Return the trusted run-local image-config identity for a pinned source."""
    expected_digest = _LOCAL_IMAGE_CONFIG_DIGEST_BY_SOURCE.get(source_ref)
    if expected_digest is None:
        return None
    if not is_valid_sha256_digest(expected_digest):
        raise ValueError(
            "Invalid expected local image-config digest for source '%s': %r"
            % (source_ref, expected_digest)
        )
    return expected_digest


def _local_repo_name(local_name: str) -> str:
    if "@" in local_name:
        return local_name.split("@", 1)[0]
    last_slash = local_name.rfind("/")
    last_colon = local_name.rfind(":")
    if last_colon > last_slash:
        return local_name[:last_colon]
    return local_name
