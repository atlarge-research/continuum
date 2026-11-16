"""Internal image requirement discovery for registry prefetch behavior."""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import AddressValueError, IPv4Address
from pathlib import PurePosixPath
from typing import Callable, Iterable, Mapping

from . import config_access, module_registry

_STAGE_IMAGE_CATALOG: dict[str, tuple[str, ...]] = {
    "empty": ("app.empty",),
    "empty_kata": ("app.empty_kata",),
    "mem_usage": ("app.mem_usage",),
    "stress": ("app.stress",),
    "image_classification": ("app.image_classification",),
    "text_translation": ("app.text_translation",),
}
_KUBE_ETCD_COREDNS_PAUSE_BY_VERSION: dict[str, tuple[str, str, str]] = {
    "v1.27.0": ("3.5.7-0", "v1.10.1", "3.9"),
    "v1.26.0": ("3.5.6-0", "v1.9.3", "3.9"),
    "v1.25.0": ("3.5.4-0", "v1.9.3", "3.8"),
    "v1.24.0": ("3.5.3-0", "v1.8.6", "3.7"),
    "v1.23.0": ("3.5.1-0", "v1.8.6", "3.6"),
}


def _required_mapping(value, path: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Missing required config path %s" % (path,))
    return value


def _required_non_empty_string(value, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing required config path %s" % (path,))
    return value.strip()


def _kube_control_plane_images(owner_record: dict | None, _config: dict | None) -> tuple[str, ...]:
    module = _required_mapping(owner_record, "image-prefetch owner record")
    module_id = _required_non_empty_string(module.get("id"), "image-prefetch owner id")
    module_config = _required_mapping(
        module.get("config"),
        "image-prefetch owner config for module '%s'" % (module_id,),
    )

    raw_version = module_config.get("kube_version")
    if not isinstance(raw_version, str) or not raw_version.strip():
        raise ValueError(
            "Missing required kube_version for image prefetch on module '%s'" % (module_id,)
        )
    kube_version = raw_version.strip()
    version_tuple = _KUBE_ETCD_COREDNS_PAUSE_BY_VERSION.get(kube_version)
    if version_tuple is None:
        raise ValueError(
            "Unsupported Kubernetes version '%s' for image prefetch "
            "(supported: %s)"
            % (kube_version, ", ".join(sorted(_KUBE_ETCD_COREDNS_PAUSE_BY_VERSION)))
        )
    etcd_version, coredns_version, pause_version = version_tuple
    return (
        "redplanet00/kube-proxy:%s" % (kube_version),
        "redplanet00/kube-controller-manager:%s" % (kube_version),
        "redplanet00/kube-scheduler:%s" % (kube_version),
        "redplanet00/kube-apiserver:%s" % (kube_version),
        "redplanet00/etcd:%s" % (etcd_version),
        "redplanet00/coredns:%s" % (coredns_version),
        "redplanet00/pause:%s" % (pause_version),
    )


def _image_classification_images(
    _owner_record: dict | None, config: dict | None
) -> tuple[str, ...]:
    if not isinstance(config, dict):
        raise ValueError("Missing required runtime config for image_classification image mapping")
    if config_access.has_addon(config, "openfaas"):
        return (
            "redplanet00/kubeedge-applications:image_classification_publisher_serverless",
            "redplanet00/kubeedge-applications:image_classification_subscriber_serverless",
        )
    return (
        "redplanet00/kubeedge-applications:image_classification_combined",
        "redplanet00/kubeedge-applications:image_classification_publisher",
        "redplanet00/kubeedge-applications:image_classification_subscriber",
    )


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
_IMAGE_CATALOG: dict[
    str,
    str | tuple[str, ...] | Callable[[dict | None, dict | None], str | tuple[str, ...]],
] = {
    "kube.control_plane": _kube_control_plane_images,
    "kube.kata_jaeger": "jaegertracing/all-in-one:1.47",
    "app.empty": "redplanet00/kubeedge-applications:empty",
    "app.empty_kata": "ansk/empty:empty",
    "app.mem_usage": "redplanet00/kubeedge-applications:empty",
    "app.stress": "ansk/empty:stress",
    "app.image_classification": _image_classification_images,
    "app.text_translation": (
        _TEXT_TRANSLATION_PUBLISHER_SOURCE,
        _TEXT_TRANSLATION_SUBSCRIBER_SOURCE,
    ),
}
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


@dataclass(frozen=True)
class ImageRequirement:
    """Resolved image requirement consumed by infrastructure registry flow."""

    source_ref: str
    local_name: str
    owners: tuple[str, ...]
    tier_targets: tuple[str, ...]


def _local_name_for_source(source_ref: str) -> str:
    explicit_name = _LOCAL_IMAGE_NAMES_BY_SOURCE.get(source_ref)
    if explicit_name is not None:
        return explicit_name
    if "/" not in source_ref:
        return source_ref
    return source_ref.split("/", 1)[1]


def source_ref_is_digest_pinned(source_ref: str) -> bool:
    """Return whether an image source uses an immutable digest reference."""
    return isinstance(source_ref, str) and "@" in source_ref.strip()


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


def _local_runtime_ref(registry: str, local_name: str) -> str:
    return "%s/%s" % (registry.rstrip("/"), local_name.lstrip("/"))


def _local_repo_name(local_name: str) -> str:
    if "@" in local_name:
        return local_name.split("@", 1)[0]
    last_slash = local_name.rfind("/")
    last_colon = local_name.rfind(":")
    if last_colon > last_slash:
        return local_name[:last_colon]
    return local_name


def runtime_image_ref(config: dict, legacy_runtime_ref: str) -> str:
    """Return a verified immutable ref for known pinned aliases, preserving other refs."""
    if not isinstance(legacy_runtime_ref, str) or not legacy_runtime_ref:
        raise ValueError("Runtime image reference must be a non-empty string")
    registry = config.get("registry")
    if not isinstance(registry, str) or not registry.strip():
        raise ValueError("Missing required config path registry")
    registry = registry.strip().rstrip("/")

    for source_ref in _LOCAL_IMAGE_CONFIG_DIGEST_BY_SOURCE:
        local_name = _local_name_for_source(source_ref)
        if legacy_runtime_ref != _local_runtime_ref(registry, local_name):
            continue

        verified_refs = config.get("verified_runtime_image_refs")
        if not isinstance(verified_refs, dict):
            raise ValueError(
                "Missing verified immutable runtime image mapping for pinned alias '%s'"
                % (local_name,)
            )
        verified_ref = verified_refs.get(local_name)
        expected_prefix = "%s/%s@" % (registry, _local_repo_name(local_name))
        if not isinstance(verified_ref, str) or not verified_ref.startswith(expected_prefix):
            raise ValueError(
                "Invalid verified immutable runtime image mapping for pinned alias '%s'"
                % (local_name,)
            )
        if not is_valid_sha256_digest(verified_ref[len(expected_prefix) :]):
            raise ValueError(
                "Invalid verified immutable runtime image mapping for pinned alias '%s'"
                % (local_name,)
            )
        return verified_ref

    return legacy_runtime_ref


def _normalize_catalog_sources(
    value: str | tuple[str, ...] | list[str] | None,
    catalog_ref: str,
    owner: str,
) -> tuple[str, ...]:
    if value is None:
        raise ValueError(
            "Missing internal image catalog mapping for '%s' (owner=%s)" % (catalog_ref, owner)
        )
    if isinstance(value, str):
        normalized = (value,)
    elif isinstance(value, tuple):
        normalized = value
    elif isinstance(value, list):
        normalized = tuple(value)
    else:
        raise ValueError(
            "Invalid internal image catalog mapping for '%s' (owner=%s)" % (catalog_ref, owner)
        )
    cleaned = tuple(str(item).strip() for item in normalized if str(item).strip())
    if not cleaned:
        raise ValueError(
            "Internal image catalog mapping for '%s' resolved to empty source set (owner=%s)"
            % (catalog_ref, owner)
        )
    return cleaned


def _resolve_catalog_sources(
    catalog_ref: str,
    owner: str,
    owner_record: dict | None = None,
    config: dict | None = None,
) -> tuple[str, ...]:
    source_ref = _IMAGE_CATALOG.get(catalog_ref)
    if callable(source_ref):
        resolved = source_ref(owner_record, config)
        return _normalize_catalog_sources(resolved, catalog_ref, owner)
    return _normalize_catalog_sources(source_ref, catalog_ref, owner)


def _tier_targets_for_record(
    record: dict, resources_by_vm_id: dict[int, dict], owner: str
) -> tuple[str, ...]:
    resolved_vm_ids = record.get("resolved_vm_ids")
    if not isinstance(resolved_vm_ids, list):
        raise ValueError("Missing required resolved_vm_ids for %s" % (owner,))
    if not resolved_vm_ids:
        raise ValueError("resolved_vm_ids must not be empty for %s" % (owner,))

    tiers = set()
    for vm_id in resolved_vm_ids:
        if not isinstance(vm_id, int) or vm_id <= 0:
            raise ValueError("Invalid vm_id in resolved_vm_ids for %s: %r" % (owner, vm_id))
        resource = resources_by_vm_id.get(vm_id)
        if not isinstance(resource, dict):
            raise ValueError(
                "Resolved vm_id %s for %s is missing from normalized.infrastructure.resources"
                % (vm_id, owner)
            )
        tags = resource.get("tags")
        if not isinstance(tags, dict):
            raise ValueError("Missing tags for vm_id %s (%s)" % (vm_id, owner))
        tier = tags.get("tier")
        if not isinstance(tier, str) or not tier:
            raise ValueError("Missing tier tag for vm_id %s (%s)" % (vm_id, owner))
        tiers.add(tier)

    return tuple(sorted(tiers))


def _collect_module_image_refs(module: dict) -> tuple[str, ...]:
    module_type = module.get("type")
    if not isinstance(module_type, str) or not module_type.strip():
        raise ValueError("Missing required software module type for image prefetch discovery")
    module_type = module_type.strip()
    spec = module_registry.get_spec(module_type)
    if spec is None:
        raise ValueError("Unknown software module type '%s' in image prefetch discovery" % (module_type,))
    return tuple(spec.image_catalog_refs or ())


def _collect_stage_image_refs(stage: dict) -> tuple[str, ...]:
    stage_type = stage.get("type")
    if not isinstance(stage_type, str) or not stage_type.strip():
        raise ValueError("Missing required benchmark stage type for image prefetch discovery")
    stage_type = stage_type.strip()
    refs = _STAGE_IMAGE_CATALOG.get(stage_type)
    if refs is None:
        raise ValueError(
            "Missing internal stage image mapping for benchmark stage type '%s'" % (stage_type)
        )
    return tuple(refs)


def discover_required_images(config: dict) -> list[ImageRequirement]:
    """Discover deterministic image requirements from module and benchmark intent."""
    run_targets = set(config_access.run_targets(config))
    normalized = _required_mapping(config.get("normalized"), "normalized")
    infrastructure = _required_mapping(normalized.get("infrastructure"), "normalized.infrastructure")
    resources = infrastructure.get("resources")
    if not isinstance(resources, list):
        raise ValueError("Missing required config path normalized.infrastructure.resources")

    resources_by_vm_id: dict[int, dict] = {}
    for index, resource in enumerate(resources):
        if not isinstance(resource, dict):
            raise ValueError(
                "Invalid normalized.infrastructure.resources[%s]: expected mapping" % (index,)
            )
        vm_id = resource.get("vm_id")
        if not isinstance(vm_id, int) or isinstance(vm_id, bool) or vm_id <= 0:
            raise ValueError(
                "Invalid normalized.infrastructure.resources[%s].vm_id: expected integer >= 1"
                % (index,)
            )
        if vm_id in resources_by_vm_id:
            raise ValueError(
                "Duplicate vm_id '%s' in normalized.infrastructure.resources" % (vm_id,)
            )
        resources_by_vm_id[vm_id] = resource

    aggregates: dict[str, dict[str, set[str]]] = {}

    if "software" in run_targets or "application" in run_targets:
        for module in config_access.software_modules(config):
            module_id = _required_non_empty_string(
                module.get("id"),
                "domains.software.modules[*].id",
            )
            owner = "software.module:%s" % (module_id)
            for catalog_ref in _collect_module_image_refs(module):
                for source_ref in _resolve_catalog_sources(catalog_ref, owner, module, config):
                    aggregate = aggregates.setdefault(
                        source_ref, {"owners": set(), "tier_targets": set()}
                    )
                    aggregate["owners"].add(owner)
                    aggregate["tier_targets"].update(
                        _tier_targets_for_record(module, resources_by_vm_id, owner)
                    )

    benchmark_pipeline = []
    if "application" in run_targets:
        benchmark_pipeline = config_access.benchmark_pipeline(config)
        for stage in benchmark_pipeline:
            stage_id = _required_non_empty_string(
                stage.get("id"),
                "domains.benchmark.pipeline[*].id",
            )
            owner = "benchmark.stage:%s" % (stage_id)
            for catalog_ref in _collect_stage_image_refs(stage):
                for source_ref in _resolve_catalog_sources(catalog_ref, owner, stage, config):
                    aggregate = aggregates.setdefault(
                        source_ref, {"owners": set(), "tier_targets": set()}
                    )
                    aggregate["owners"].add(owner)
                    aggregate["tier_targets"].update(
                        _tier_targets_for_record(stage, resources_by_vm_id, owner)
                    )

    requirements = []
    for source_ref in sorted(aggregates):
        aggregate = aggregates[source_ref]
        requirements.append(
            ImageRequirement(
                source_ref=source_ref,
                local_name=_local_name_for_source(source_ref),
                owners=tuple(sorted(aggregate["owners"])),
                tier_targets=tuple(sorted(aggregate["tier_targets"])),
            )
        )
    return requirements
