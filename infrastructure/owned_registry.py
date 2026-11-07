"""Manage the first local QEMU pilot's private Distribution daemon."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import secrets
import socket
import stat
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .pinned_image_registry import OwnedRegistry, _capture


REGISTRY_LEAF = "sha256:33c69a810cc314b55c9e1e218ab9eb1b39034b28b023234854f093a207a87154"
REGISTRY_CONFIG = "sha256:9363667f8aecb904d1f10cef4ca936f6507d25f0a50b103b55f78d336dbabe57"
REGISTRY_SOURCE = f"docker.io/library/registry@{REGISTRY_LEAF}"
RUN_HEADER = "X-Continuum-Registry-Run"
_CONTAINER_CONFIG = "/continuum-registry.json"
_CONTAINER_STORE = "/var/lib/registry"
_PROBE_PATH = "/v2/continuum-probe/blobs/uploads/"
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _RunRegistry:
    name: str
    labels: dict[str, str]
    user: str
    config: Path
    store: Path
    cidfile: Path
    port: int
    nonce: str
    image_id: str

    @property
    def authority(self):
        """Return the single loopback authority served by this registry."""
        return f"127.0.0.1:{self.port}"


def _docker(arguments, *, timeout=30):
    with tempfile.TemporaryDirectory(prefix="continuum-docker-cli-") as config:
        return _capture([
            "/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
            "--config", config, *arguments,
        ], {}, timeout, 1024 * 1024)


def _inspect(kind, reference):
    rows = json.loads(_docker([kind, "inspect", reference]))
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError(f"Invalid {kind} inspection response")
    return rows[0]


def _check_image():
    details = _inspect("image", REGISTRY_SOURCE)
    known_refs = {REGISTRY_SOURCE, f"registry@{REGISTRY_LEAF}", f"library/registry@{REGISTRY_LEAF}"}
    refs = details.get("RepoDigests")
    image_id = details.get("Id")
    if (
        image_id not in (REGISTRY_LEAF, REGISTRY_CONFIG)
        or details.get("Os") != "linux"
        or details.get("Architecture") != "amd64"
        or not isinstance(refs, list)
        or not any(isinstance(ref, str) and ref in known_refs for ref in refs)
    ):
        raise ValueError("Cached Distribution image does not match the pinned image identity")
    return image_id


def _safe_mount_path(path):
    return not any(
        character in ',"' or unicodedata.category(character) == "Cc"
        for character in str(path)
    )


def validate_registry_invocation(root: Path, run_token: str, port: int) -> None:
    """Validate the exact private mount root and registry invocation arguments."""
    root = Path(root)
    if not isinstance(run_token, str) or not re.fullmatch(r"[0-9a-f]{32}", run_token):
        raise ValueError("Expected a 32-digit hexadecimal run token")
    _validate_port(port)
    if not root.is_absolute() or root.resolve(strict=True) != root or not _safe_mount_path(root):
        raise ValueError("Unsafe registry mount path")
    status = root.stat()
    if (
        not stat.S_ISDIR(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) != 0o700
        or os.getuid() == 0
    ):
        raise ValueError("Registry requires an owner-private normal-user run directory")


def _assert_port_available(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", port))
    except OSError as exc:
        raise RuntimeError(f"Registry loopback port {port} is unavailable") from exc


def _validate_port(port):
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        raise ValueError("Expected an unprivileged registry port")


def preflight_owned_registry(port: int) -> str:
    """Inspect the pinned cached image and check loopback availability without starting it."""
    _validate_port(port)
    image_id = _check_image()
    _assert_port_available(port)
    return image_id


def _allocate(root, run_token, port, image_id):
    directory = root / "registry"
    directory.mkdir(mode=0o700)
    store = directory / "data"
    store.mkdir(mode=0o700)
    uid, gid = os.getuid(), os.getgid()
    nonce = secrets.token_hex(16)
    labels = {
        "continuum.registry.run": run_token,
        "continuum.registry.owner": str(uid),
        "continuum.registry.nonce": nonce,
    }
    return _RunRegistry(
        f"continuum-registry-{run_token}", labels, f"{uid}:{gid}",
        directory / "registry.json", store, directory / "container.id", port, nonce, image_id,
    )


def _config(run):
    return json.dumps({
        "version": "0.1",
        "storage": {
            "filesystem": {"rootdirectory": _CONTAINER_STORE},
            "redirect": {"disable": True},
            "delete": {"enabled": False},
        },
        "http": {
            "addr": run.authority, "relativeurls": True,
            "secret": secrets.token_hex(32),
            "headers": {RUN_HEADER: [run.nonce]},
        },
    }, sort_keys=True).encode("utf-8")


def _create(run):
    arguments = [
        "container", "create", "--pull", "never", "--platform", "linux/amd64",
        "--name", run.name, "--cidfile", str(run.cidfile),
        "--network", "host", "--user", run.user, "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--restart", "no",
        "--env", "OTEL_TRACES_EXPORTER=none", "--entrypoint", "/bin/registry",
        "--mount", f"type=bind,src={run.config},dst={_CONTAINER_CONFIG},readonly",
        "--mount", f"type=bind,src={run.store},dst={_CONTAINER_STORE}",
    ]
    for key, value in run.labels.items():
        arguments.extend(("--label", f"{key}={value}"))
    output = _docker([*arguments, REGISTRY_SOURCE, "serve", _CONTAINER_CONFIG])
    container_id = _read_cid(run.cidfile)
    if container_id is None or output.strip() != container_id.encode("ascii"):
        raise RuntimeError("Distribution create did not return the exact recorded container ID")
    return container_id


def _read_cid(path):
    try:
        with path.open("r", encoding="ascii") as stream:
            candidate = stream.read(66).strip()
    except (OSError, UnicodeError):
        return None
    return candidate if _CONTAINER_ID.fullmatch(candidate) else None


def _matches_mounts(mounts, run):
    expected = {
        _CONTAINER_CONFIG: (str(run.config), False),
        _CONTAINER_STORE: (str(run.store), True),
    }
    if not isinstance(mounts, list) or len(mounts) != len(expected):
        return False
    for mount in mounts:
        if not isinstance(mount, dict) or mount.get("Type") != "bind":
            return False
        destination = mount.get("Destination")
        if not isinstance(destination, str) or destination not in expected:
            return False
        source, writable = expected.pop(destination)
        if mount.get("Source") != source or mount.get("RW") is not writable:
            return False
    return not expected


def _prove_owner(run, expected_id=None):
    details = _inspect("container", expected_id or run.name)
    container_id = details.get("Id")
    if not isinstance(container_id, str) or not _CONTAINER_ID.fullmatch(container_id):
        raise ValueError("Expected a full registry container ID")
    expected_identity = {"Name": f"/{run.name}", "Image": run.image_id}
    if (
        (expected_id is not None and container_id != expected_id)
        or any(details.get(key) != value for key, value in expected_identity.items())
        or not _matches_mounts(details.get("Mounts"), run)
    ):
        raise ValueError("Registry container identity or mounts do not match the owned run")
    descriptor = details.get("ImageManifestDescriptor")
    if descriptor is not None:
        _check_manifest_descriptor(descriptor)
    config = details["Config"]
    labels = config.get("Labels") or {}
    expected_config = {
        "User": run.user,
        "Image": REGISTRY_SOURCE,
        "Entrypoint": ["/bin/registry"],
        "Cmd": ["serve", _CONTAINER_CONFIG],
    }
    env = config.get("Env") or ()
    if (
        any(labels.get(key) != value for key, value in run.labels.items())
        or any(config.get(key) != value for key, value in expected_config.items())
        or "OTEL_TRACES_EXPORTER=none" not in env
        or any(value.startswith("REGISTRY_") for value in env)
    ):
        raise ValueError("Registry container labels or configuration do not match the owned run")
    host = details["HostConfig"]
    security = host.get("SecurityOpt") or ()
    if (
        host.get("NetworkMode") != "host"
        or host.get("ReadonlyRootfs") is not True
        or host.get("Privileged") is not False
        or host.get("CapDrop") != ["ALL"]
        or not {"no-new-privileges", "no-new-privileges:true"}.intersection(security)
    ):
        raise ValueError("Registry container isolation does not match the owned run")
    if host.get("PortBindings") or (host.get("RestartPolicy") or {}).get("Name") != "no":
        raise ValueError("Registry container host settings do not match the owned run")
    return container_id, details["State"]["Running"] is True


def _check_manifest_descriptor(descriptor):
    if not isinstance(descriptor, dict) or descriptor.get("digest") != REGISTRY_LEAF:
        raise ValueError("Registry runtime manifest does not match the pinned platform leaf")
    platform = descriptor.get("platform")
    if platform is not None and (
        not isinstance(platform, dict)
        or platform.get("os") != "linux"
        or platform.get("architecture") != "amd64"
        or platform.get("variant", "") != ""
    ):
        raise ValueError("Registry runtime manifest has an unexpected platform")


@contextmanager
def _http(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)

    def request(method, path):
        connection.request(method, path)
        response = connection.getresponse()
        if len(response.read(4097)) > 4096 or not response.isclosed():
            raise RuntimeError("Owned registry probe response exceeded the body limit")
        return response.status, response.getheaders()

    try:
        connection.connect()
        connection.auto_open = False
        yield request
    finally:
        connection.close()


def _header(headers, name):
    values = [value for key, value in headers if key.lower() == name.lower()]
    return values[0] if len(values) == 1 else None


def _check_api(run, response, expected_status):
    status, headers = response
    if _header(headers, RUN_HEADER) != run.nonce:
        raise RuntimeError("Registry listener identity does not match the owned run")
    if status != expected_status:
        raise RuntimeError(f"Owned registry returned unexpected HTTP status {status}")
    return headers


def _upload_location(headers):
    location = _header(headers, "Location")
    if not location or not _safe_mount_path(location):
        raise RuntimeError("Registry did not provide a safe relative upload Location")
    url = urlsplit(location)
    if (
        url.scheme or url.netloc or url.fragment
        or not re.fullmatch(re.escape(_PROBE_PATH) + r"[A-Za-z0-9_-]+", url.path)
    ):
        raise RuntimeError("Registry did not provide a safe relative upload Location")
    return location


def _prove_listener(run):
    deadline = time.monotonic() + 10
    while True:
        admitted = False
        try:
            with _http(run.port) as request:
                _check_api(run, request("GET", "/v2/"), 200)
                admitted = True
                headers = _check_api(run, request("POST", _PROBE_PATH), 202)
                location = _upload_location(headers)
                _check_api(run, request("DELETE", location), 204)
                return
        except (ConnectionError, TimeoutError) as exc:
            if admitted:
                raise RuntimeError("Owned registry connection failed during upload probe") from exc
            if time.monotonic() >= deadline:
                raise RuntimeError("Owned registry listener did not become ready") from exc
            time.sleep(0.1)


def _find_late_create(run):
    """Only retry a successful local inventory query that reports the name absent."""
    deadline = time.monotonic() + 3
    while True:
        recorded = _read_cid(run.cidfile)
        if recorded is not None:
            return recorded
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"Cannot reconcile creation of registry {run.name}")
        result = _docker([
            "container", "ls", "--all", "--no-trunc",
            "--filter", f"name=^/{run.name}$", "--format", "{{.ID}}",
        ], timeout=min(remaining, 1))
        if result:
            candidate = result.decode("ascii").strip()
            if not _CONTAINER_ID.fullmatch(candidate):
                raise ValueError(f"Ambiguous registry inventory for {run.name}")
            return candidate
        time.sleep(min(remaining, 0.1))


def _cleanup(run, candidate):
    container_id, running = _prove_owner(run, candidate or _find_late_create(run))
    if running:
        _docker(["container", "stop", "--time", "5", container_id])
    _docker(["container", "rm", container_id])


@contextmanager
def owned_registry(root: Path, run_token: str, port: int):
    """Start an exact local daemon and tear down only the proved owned container.

    RUN must independently prove guest forwarding and allocation privacy. Host
    loopback isolates the listener from the LAN but is shared by local accounts.
    """
    root = Path(root)
    validate_registry_invocation(root, run_token, port)
    image_id = preflight_owned_registry(port)
    run = _allocate(root, run_token, port, image_id)
    config = _config(run)
    run.config.write_bytes(config)
    run.config.chmod(0o400)

    container_id = None
    try:
        container_id = _create(run)
        _prove_owner(run, container_id)
        _docker(["container", "start", container_id])
        _, running = _prove_owner(run, container_id)
        if not running or run.config.read_bytes() != config:
            raise RuntimeError("Owned registry failed its running configuration check")
        _prove_listener(run)
        yield OwnedRegistry(
            run.authority, run.authority, container_id, local_store_without_redirects=True,
            listener_nonce=run.nonce,
        )
    except BaseException:
        try:
            _cleanup(run, container_id)
        except Exception:  # Preserve the initiating error, including an interrupt.
            _LOG.warning("Could not reconcile registry %s. Ownership evidence: %s",
                         run.name, run.config.parent)
        raise
    else:
        _cleanup(run, container_id)
