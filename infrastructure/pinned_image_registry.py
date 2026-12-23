"""Stage exact platform manifests into an admitted local registry."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Mapping

from input.configuration.image_requirements import (
    ImageDeclaration,
    _is_registry_authority,
    expected_local_config_digest,
    external_tls_authority,
    local_oci_archive_path,
    validate_image_declarations,
)

from . import oci_image_identity as oci
from .local_oci_source import freeze_archive


REGCTL_SHA256 = "8e0e62a497fcdb8048d18aa927a139613176ba0531f412bc541044e28f9856bd"
_MAX_METADATA = 4 * 1024 * 1024
_READ_TIMEOUT = 30
_COPY_TIMEOUT = 900
_ACCEPT = ", ".join((
    oci.OCI_MANIFEST, oci.DOCKER_MANIFEST,
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
))


@dataclass(frozen=True)
class OwnedRegistry:
    """A registry admitted by the caller after checking the owned, pinned daemon.

    The caller proves both listeners reach that daemon and that the fixed local
    filesystem store cannot redirect downloads or return off-loopback upload
    Location values. This value carries that admission, without probing Docker.
    """

    loopback: str
    guest_authority: str
    daemon_id: str
    local_store_without_redirects: bool
    listener_nonce: str | None = None

    def __post_init__(self):
        if (
            not isinstance(self.daemon_id, str)
            or not re.fullmatch("[0-9a-f]{64}", self.daemon_id)
            or self.local_store_without_redirects is not True
        ):
            raise ValueError("Expected proof of an owned daemon and fixed local registry storage")
        if not isinstance(self.loopback, str) or not isinstance(self.guest_authority, str):
            raise ValueError("Expected matched loopback and guest registry authorities")
        if self.listener_nonce is not None and (
            not isinstance(self.listener_nonce, str)
            or not re.fullmatch(r"[0-9a-f]{32}", self.listener_nonce)
        ):
            raise ValueError("Invalid owned registry listener nonce")
        if (
            not self.loopback.startswith("127.0.0.1:")
            or not _is_registry_authority(self.loopback)
            or not _is_registry_authority(self.guest_authority)
            or self.loopback.rpartition(":")[2] != self.guest_authority.rpartition(":")[2]
        ):
            raise ValueError("Expected matched loopback and guest registry authorities")

    def destination(self, declaration):
        """Return the existing run-owned image alias."""
        return declaration.local_name

    @property
    def software_repository(self):
        """Return the run-owned software repository authority."""
        return self.guest_authority


def _image_key(declaration):
    return (declaration.local_name, declaration.source_manifest_digest,
            declaration.expected_config_digest, declaration.platform)


def _identity_hash(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class SharedRegistry:
    """Operator-managed loopback transport with an explicit isolated repository prefix."""

    loopback: str
    namespace: str
    software_images: tuple[ImageDeclaration, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.loopback, str)
            or not self.loopback.startswith("127.0.0.1:")
            or not _is_registry_authority(self.loopback)):
            raise ValueError("Shared registry requires an IPv4 loopback authority")
        if (not isinstance(self.namespace, str) or len(self.namespace) > 100
            or not re.fullmatch(r"continuum(?:/[a-z0-9]+(?:[-_.][a-z0-9]+)*)+",
                                self.namespace)):
            raise ValueError("Shared registry namespace must be below continuum/")
        if not isinstance(self.software_images, tuple):
            raise ValueError("Shared software images require an immutable declaration tuple")
        declarations = validate_image_declarations(self.software_images)
        for declaration in declarations:
            _runnable_source(declaration)
        object.__setattr__(self, "software_images", declarations)

    @property
    def guest_authority(self):
        """Guests reach the same loopback authority through their strict SSH forward."""
        return self.loopback

    @property
    def daemon_id(self):
        """Shared mode does not claim ownership of the operator daemon."""
        return None

    @property
    def listener_nonce(self):
        """Shared mode authenticates exact content instead of an owned listener nonce."""
        return None

    @property
    def software_repository(self):
        """Use a common software cohort root compatible with stock kubeadm tags."""
        cohort = sorted(set(_image_key(item) for item in self.software_images))
        return f"{self.loopback}/{self.namespace}/software/{_identity_hash(cohort)}"

    def destination(self, declaration):
        """Map logical aliases to content-stable repositories within the admitted prefix."""
        _runnable_source(declaration)
        key = _image_key(declaration)
        if any(_image_key(item) == key for item in self.software_images):
            root = self.software_repository.partition("/")[2]
            return f"{root}/{declaration.local_name}"
        repository = declaration.local_name.partition(":")[0]
        return f"{self.namespace}/workloads/{repository}:sha256-{_identity_hash(key)}"


@dataclass(frozen=True)
class StagedImage:
    """One verified artifact and its exact module bindings for this execution."""

    local_name: str
    immutable_ref: str
    identity: oci.ImageIdentity
    bindings: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PreparedImageBatch:
    """Validated declarations and source identities obtained before local lifecycle actions."""

    declarations: tuple[ImageDeclaration, ...]
    mode: str
    sources: Mapping[tuple[str, str, str | None], oci.ImageIdentity]


def _capture(argv, env, timeout, limit):
    """Capture bounded bytes directly from a subprocess with a total deadline."""
    deadline = time.monotonic() + timeout
    output = bytearray()
    with subprocess.Popen(
        argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process, selectors.DefaultSelector() as selector:
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError
                chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > limit:
                    raise RuntimeError(f"{Path(argv[0]).name} output limit exceeded")
            status = process.wait(timeout=max(0, deadline - time.monotonic()))
            if status:
                raise RuntimeError(f"{Path(argv[0]).name} exited with status {status}")
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"{Path(argv[0]).name} timed out") from exc
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(output)


def _local_read(registry, path, *, head=False):
    argv = [
        "/usr/bin/curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
        "--proto", "=http", "--max-time", str(_READ_TIMEOUT),
        "--header", f"Accept: {_ACCEPT}",
        "--write-out", "%{http_code}",
    ]
    if head:
        argv.append("--head")
    else:
        argv.extend(("--max-filesize", str(_MAX_METADATA)))
    argv.append(f"http://{registry.loopback}/v2/{path}")
    result = _capture(argv, {}, _READ_TIMEOUT + 1, _MAX_METADATA + 3)
    body, status = result[:-3], result[-3:]
    if status == b"404":
        return None
    if status != b"200":
        raise RuntimeError(f"Registry read failed with HTTP status {status!r}")
    return body


def preflight_shared_registry(registry: SharedRegistry):
    """Read only the bounded registry API endpoint without following redirects."""
    if not isinstance(registry, SharedRegistry):
        raise ValueError("Expected an explicit shared registry binding")
    if _local_read(registry, "") is None:
        raise RuntimeError("Shared registry API endpoint returned HTTP 404")


def read_regctl_binary(binary: Path) -> bytes:
    """Check the pinned executable without creating any transport files."""
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("Expected a trusted absolute regctl binary path")
    with binary.open("rb") as stream:
        contents = stream.read(16_000_001)
    if len(contents) > 16_000_000 or hashlib.sha256(contents).hexdigest() != REGCTL_SHA256:
        raise ValueError("Unexpected regctl binary SHA-256")
    return contents


class RegctlTransport:
    """Use an owner-private verified regctl copy for the lifetime of a context."""

    def __init__(self, binary: Path):
        self._source_binary = Path(binary)
        self._directory = None
        self._local_archives = {}

    def __enter__(self):
        if self._directory is not None:
            raise RuntimeError("Regctl transport is already open")
        contents = read_regctl_binary(self._source_binary)

        directory = tempfile.TemporaryDirectory(prefix="continuum-regctl-")
        try:
            executable = Path(directory.name) / "regctl"
            executable.write_bytes(contents)
            executable.chmod(0o500)
            config = Path(directory.name) / "config.json"
            config.write_text('{"incDockerCred":false,"incDockerCert":false}', encoding="utf-8")
        except OSError:
            directory.cleanup()
            raise
        self._directory = directory
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        self._directory.cleanup()
        self._directory = None
        self._local_archives.clear()

    def _local_source(self, source):
        path = local_oci_archive_path(source)
        if path is None:
            return None
        if self._directory is None:
            raise RuntimeError("Regctl transport is not open")
        if path not in self._local_archives:
            destination = Path(self._directory.name) / f"archive-{len(self._local_archives)}"
            try:
                self._local_archives[path] = freeze_archive(Path(path), destination)
            except BaseException:
                # A failed admission must never leave a reusable partial snapshot.
                shutil.rmtree(destination, ignore_errors=True)
                raise
        layout, verified = self._local_archives[path]
        if source.partition("@")[2] != verified["manifest_digest"]:
            raise ValueError("Local OCI archive runnable leaf differs from its source pin")
        return layout

    def _run(self, arguments, timeout=_READ_TIMEOUT, limit=_MAX_METADATA):
        if self._directory is None:
            raise RuntimeError("Regctl transport is not open")
        directory = Path(self._directory.name)
        return _capture(
            [str(directory / "regctl"), *arguments],
            {"REGCTL_CONFIG": str(directory / "config.json")}, timeout, limit,
        )

    def source_manifest(self, source):
        """Read raw manifest bytes from a verified external or frozen local source."""
        layout = self._local_source(source)
        if layout is not None:
            return (layout / "blobs" / "sha256" / source.partition("@sha256:")[2]).read_bytes()
        return self._run([
            "--host", f"reg={external_tls_authority(source)},tls=enabled",
            "manifest", "get", "--format", "raw-body", source,
        ])

    def source_config(self, source, digest):
        """Read an exact source config blob by digest."""
        layout = self._local_source(source)
        if layout is not None:
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError("Invalid local OCI config digest")
            blob = layout / "blobs" / "sha256" / digest[7:]
            if blob.stat().st_size > _MAX_METADATA:
                raise ValueError("Local OCI config exceeds the metadata limit")
            return blob.read_bytes()
        return self._run([
            "--host", f"reg={external_tls_authority(source)},tls=enabled",
            "blob", "get", "--format", "raw-body", source.partition("@")[0], digest,
        ])

    def copy(self, source, registry, alias):
        """Copy a pinned leaf and repair missing blobs without an insecure source fallback."""
        layout = self._local_source(source)
        if layout is not None:
            self._run([
                "--host", f"reg={registry.loopback},tls=disabled",
                "image", "copy", "--force-recursive",
                f"ocidir://{layout}@{source.partition('@')[2]}", f"{registry.loopback}/{alias}",
            ], timeout=_COPY_TIMEOUT, limit=65536)
            return
        self._run([
            "--host", f"reg={external_tls_authority(source)},tls=enabled",
            "--host", f"reg={registry.loopback},tls=disabled",
            "image", "copy", "--force-recursive", source, f"{registry.loopback}/{alias}",
        ], timeout=_COPY_TIMEOUT, limit=65536)

    @staticmethod
    def local_manifest(registry, repository, reference):
        """Read the admitted registry's exact manifest by tag or by digest."""
        return _local_read(registry, f"{repository}/manifests/{reference}")

    @staticmethod
    def local_config(registry, repository, digest):
        """Read the admitted registry's config blob by digest."""
        return _local_read(registry, f"{repository}/blobs/{digest}")

    @staticmethod
    def local_blob_present(registry, repository, layer):
        """Check the requested blob exists in this repository with the declared size."""
        headers = _local_read(registry, f"{repository}/blobs/{layer.digest}", head=True)
        if headers is None:
            return False
        lengths = []
        for line in headers.splitlines():
            name, _, value = line.partition(b":")
            if name.lower() == b"content-length":
                lengths.append(value.strip())
        return lengths == [str(layer.size).encode("ascii")]


def _runnable_source(declaration):
    """Normalize only the existing trusted index mappings to an explicit source leaf."""
    if declaration.source_digest is None:
        raise ValueError('Pinned staging requires an explicit runnable platform leaf')
    if declaration.source_digest != declaration.source_manifest_digest:
        expected = expected_local_config_digest(declaration.source_ref)
        if (expected is None or expected != declaration.expected_config_digest
            or declaration.platform != 'linux/amd64'):
            raise ValueError('Pinned staging requires a trusted runnable leaf/config mapping')
        return declaration.source_ref.partition('@')[0]+'@'+declaration.source_manifest_digest
    return declaration.source_ref


def _source_identity(transport, declaration):
    source = _runnable_source(declaration)
    digest = declaration.source_manifest_digest
    manifest = transport.source_manifest(source)
    leaf = oci.verify_leaf_manifest(manifest, digest)
    if leaf.config.size > _MAX_METADATA:
        raise ValueError("Pinned source config exceeds the metadata limit")
    config = transport.source_config(source, leaf.config.digest)
    return oci.verify_leaf(
        manifest, config, digest, declaration.platform,
        expected_config_digest=declaration.expected_config_digest,
    )


def _cached_identity(transport, registry, declaration, expected_config):
    repository, _, tag = registry.destination(declaration).partition(":")
    manifest = transport.local_manifest(registry, repository, tag or "latest")
    if manifest is None:
        return None
    digest = declaration.source_manifest_digest
    try:
        leaf = oci.verify_leaf_manifest(manifest, digest)
    except ValueError:
        return None
    if leaf.config.size > _MAX_METADATA or leaf.config.digest != expected_config:
        return None
    if transport.local_manifest(registry, repository, digest) != manifest:
        return None
    config = transport.local_config(registry, repository, leaf.config.digest)
    try:
        identity = oci.verify_leaf(
            manifest, config, digest, declaration.platform, expected_config_digest=expected_config,
        )
    except ValueError:
        identity = None
    return identity if identity is not None and all(
        transport.local_blob_present(registry, repository, layer) for layer in leaf.layers
    ) else None


def _source_key(declaration):
    return declaration.source_ref, declaration.platform, declaration.expected_config_digest


def _verified_source(sources, transport, declaration):
    key = _source_key(declaration)
    if key not in sources:
        sources[key] = _source_identity(transport, declaration)
    return sources[key]


def preflight_pinned_images(
    declarations: Iterable[ImageDeclaration],
    transport: RegctlTransport,
    *,
    mode: str,
) -> PreparedImageBatch:
    """Authenticate every origin read-only before any cache or provisioning action."""
    if mode not in ("missing", "all"):
        raise ValueError("Invalid registry refresh mode")
    declarations = validate_image_declarations(declarations)
    for declaration in declarations:
        _runnable_source(declaration)

    sources = {}
    for declaration in declarations:
        _verified_source(sources, transport, declaration)
    return PreparedImageBatch(declarations, mode, MappingProxyType(sources))


def _aliases(batch):
    aliases = {}
    for declaration in batch.declarations:
        aliases.setdefault(declaration.local_name, []).append(declaration)
    return aliases


def _validate_blob_budget(limit):
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError("Invalid pinned image declared blob budget")


def _require_blob_budget(identities, limit):
    size = sum(
        identity.manifest.config.size + sum(layer.size for layer in identity.layers)
        for identity in identities
    )
    if size > limit:
        raise ValueError(f"Pinned image declared blob budget exceeded: {size} bytes")
    return size


def require_cold_blob_budget(batch: PreparedImageBatch, *, max_declared_blob_bytes: int) -> int:
    """Admit the exact config/layer bytes per destination alias in a cold registry."""
    if not isinstance(batch, PreparedImageBatch):
        raise ValueError("Cold image budget requires a prepared image batch")
    _validate_blob_budget(max_declared_blob_bytes)
    identities = (
        batch.sources[_source_key(group[0])] for group in _aliases(batch).values()
    )
    return _require_blob_budget(identities, max_declared_blob_bytes)


def stage_pinned_images(
    batch: PreparedImageBatch,
    registry: OwnedRegistry | SharedRegistry,
    transport: RegctlTransport,
    *,
    max_declared_blob_bytes: int,
) -> tuple[StagedImage, ...]:
    """Stage a verified batch, admitting copies by declared config and layer sizes.

    The byte estimate counts descriptors per destination alias before copy.
    Actual network traffic depends on existing blobs, retries and protocol overhead.
    """
    if not isinstance(batch, PreparedImageBatch) or not isinstance(
        registry, (OwnedRegistry, SharedRegistry)
    ):
        raise ValueError("Pinned staging requires a prepared batch and proved registry binding")
    _validate_blob_budget(max_declared_blob_bytes)
    aliases = _aliases(batch)
    ready = {}
    to_copy = {}
    for alias, group in sorted(aliases.items()):
        declaration = group[0]
        origin = batch.sources[_source_key(declaration)]
        if isinstance(registry, SharedRegistry) and any(
            _image_key(item) == _image_key(declaration) for item in registry.software_images
        ):
            repository, _, tag = registry.destination(declaration).partition(":")
            existing = transport.local_manifest(registry, repository, tag or "latest")
            if existing is not None:
                try:
                    oci.verify_leaf_manifest(existing, declaration.source_manifest_digest)
                except ValueError as exc:
                    raise ValueError(f"Shared software tag conflict for {alias!r}") from exc
        if batch.mode == "missing":
            identity = _cached_identity(transport, registry, declaration, origin.config_digest)
            if identity is not None:
                ready[alias] = identity
                continue
        to_copy[alias] = origin

    _require_blob_budget(to_copy.values(), max_declared_blob_bytes)

    for alias, origin in to_copy.items():
        declaration = aliases[alias][0]
        transport.copy(_runnable_source(declaration), registry, registry.destination(declaration))
        identity = _cached_identity(transport, registry, declaration, origin.config_digest)
        if identity != origin:
            raise ValueError(f"Cannot verify staged pinned image alias {alias!r}")
        ready[alias] = identity

    return tuple(
        StagedImage(
            alias,
            f"{registry.guest_authority}/"
            f"{registry.destination(aliases[alias][0]).partition(':')[0]}"
            f"@{identity.manifest_digest}",
            identity,
            tuple((declaration.owner, declaration.role) for declaration in aliases[alias]),
        )
        for alias, identity in sorted(ready.items())
    )
