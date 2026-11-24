"""Manage loopback registry forwards for the exact admitted QEMU guests."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import stat
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

from input.configuration.image_requirements import (
    REGISTRY_GUEST_IMAGE_PLATFORMS,
    is_valid_sha256_digest,
    validate_image_declarations,
)
from modules.infrastructure.qemu.deployment_state import GuestBinding

from .orchestration_schema import guest_login_name
from .owned_registry import RUN_HEADER
from .pinned_image_registry import OwnedRegistry, SharedRegistry, StagedImage, _capture


_LOG = logging.getLogger(__name__)
_READY_TIMEOUT = 15
_METADATA_LIMIT = 4 * 1024 * 1024

# This program runs on an already admitted guest, via the same strict SSH identity as its forward.
_GUEST_PROBE = r'''
import hashlib
import http.client
import ipaddress
import json
import os
import pwd
import subprocess
import sys

def policy(user, expected_config):
    if pwd.getpwuid(os.getuid()).pw_name != user:
        raise ValueError("Guest SSH login mismatch")
    address, _client_port, local_address, local_port = os.environ["SSH_CONNECTION"].split()
    address = str(ipaddress.ip_address(address))
    local_address = str(ipaddress.ip_address(local_address))
    local_port = int(local_port)
    if not 1 <= local_port <= 65535:
        raise ValueError("Invalid guest SSH connection port")
    match = f"user={user},host={address},addr={address},laddr={local_address},lport={local_port}"
    effective = subprocess.run(
        ["/usr/bin/sudo", "-n", "/usr/sbin/sshd", "-T", "-C", match],
        check=True, capture_output=True, timeout=5,
    ).stdout
    if "sha256:" + hashlib.sha256(effective).hexdigest() != expected_config:
        raise ValueError("Effective disk configuration differs from the active sshd receipt")
    lines = effective.decode("utf-8").splitlines()
    settings = dict(line.split(None, 1) for line in lines if " " in line)
    # With UseDNS disabled, the Match Host is the numeric address of this connection.
    if settings.get("usedns") != "no":
        raise ValueError("Pilot forwarding requires effective sshd UseDNS=no")
    if settings.get("gatewayports") not in ("no", "clientspecified"):
        raise ValueError("Effective sshd GatewayPorts can expose the forward")
    if settings.get("allowtcpforwarding") not in ("yes", "remote"):
        raise ValueError("Effective sshd policy disallows remote TCP forwarding")

def active_daemon(pid, expected_start_ticks):
    try:
        executable = os.readlink(f"/proc/{pid}/exe")
    except PermissionError:
        # A normal guest login may be unable to inspect the root daemon executable.
        executable = None
    if executable is not None and executable != "/usr/sbin/sshd":
        raise ValueError("Active sshd daemon has an unexpected executable")
    with open(f"/proc/{pid}/stat", encoding="ascii") as process:
        identity, separator, fields = process.read(8192).rpartition(")")
    fields = fields.split()
    if (
        not separator
        or not identity.startswith(f"{pid} (")
        or len(fields) <= 19
        or fields[0] in ("Z", "X", "x")
        or int(fields[19]) != expected_start_ticks
    ):
        raise ValueError("Active sshd daemon was replaced or is no longer live")

def listeners(port):
    result = subprocess.run(
        ["/usr/bin/ss", "-H", "-ltn", "sport", "=", f":{port}"],
        check=True, capture_output=True, text=True, timeout=3,
    ).stdout
    return [line.split()[3] for line in result.splitlines() if line.strip()]

def read(port, path, nonce, digest=None, size=None):
    limit = (4 * 1024 * 1024 if digest else 4096) if size is None else size
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", path, headers={
            "Accept": "application/vnd.oci.image.manifest.v1+json, "
                      "application/vnd.docker.distribution.manifest.v2+json",
            "Accept-Encoding": "identity",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Registry returned HTTP {response.status}")
        headers = [value for key, value in response.getheaders() if key.lower() == HEADER.lower()]
        if nonce is not None and headers != [nonce]:
            raise ValueError("Registry nonce mismatch")
        blob = response.read(limit + 1)
        if len(blob) > limit or (size is not None and len(blob) != size):
            raise ValueError("Registry metadata size mismatch")
        if digest is not None and "sha256:" + hashlib.sha256(blob).hexdigest() != digest:
            raise ValueError("Registry metadata digest mismatch")
    finally:
        connection.close()

def probe(data):
    system = os.uname()
    if (system.sysname, system.machine) != ("Linux", "x86_64"):
        raise ValueError("Guest execution-host platform must be Linux/x86_64")
    port = data["port"]
    if data["mode"] == "admit":
        policy(data["user"], data["effective_config_sha256"])
        if listeners(port):
            raise ValueError("Guest registry port is already occupied")
        active_daemon(data["daemon_pid"], data["daemon_start_ticks"])
        return True
    endpoints = listeners(port)
    if not endpoints:
        return False
    if endpoints != [f"127.0.0.1:{port}"]:
        raise ValueError("Guest registry listener is not the exact IPv4 loopback")
    nonce = data["nonce"]
    read(port, "/v2/", nonce)
    for image in data["images"]:
        repository, _, tag = image["alias"].partition(":")
        base = f"/v2/{repository}"
        read(port, f"{base}/manifests/{tag or 'latest'}", nonce, image["leaf"])
        read(port, f"{base}/manifests/{image['leaf']}", nonce, image["leaf"])
        read(port, f"{base}/blobs/{image['config']}", nonce, image["config"], image["size"])
    return True

if __name__ == "__main__":
    data = json.loads(sys.argv[1])
    try:
        print(json.dumps({"ready": probe(data)}))
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError,
            http.client.HTTPException) as exc:
        print(json.dumps({"error": str(exc)[:512]}))
'''
_GUEST_PROBE = f"HEADER = {RUN_HEADER!r}\n" + _GUEST_PROBE


def _private_ssh_file(path, *, key=False):
    path = Path(path)
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path)) or path.resolve(strict=True) != path:
        raise ValueError("Expected an exact absolute SSH identity path")
    info = path.stat()
    forbidden = 0o077 if key else 0o022
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & forbidden:
        raise ValueError("Expected an owned SSH identity file with safe permissions")
    return path


def _ssh(ssh_key, known_hosts):
    key = _private_ssh_file(ssh_key, key=True)
    known = _private_ssh_file(known_hosts)
    options = (
        "BatchMode=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile={known}",
        "GlobalKnownHostsFile=/dev/null", "IdentitiesOnly=yes", "IdentityAgent=none",
        "PreferredAuthentications=publickey", "ForwardAgent=no", "ForwardX11=no",
        "ControlMaster=no", "ControlPath=none", "ControlPersist=no",
        "UpdateHostKeys=no", "VerifyHostKeyDNS=no", "ConnectTimeout=5",
        "ConnectionAttempts=1", "ServerAliveInterval=5", "ServerAliveCountMax=2",
    )
    return [
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-i", str(key),
        *(arg for option in options for arg in ("-o", option)),
    ]


def _guest_destination(guest, vm_id):
    if not isinstance(guest, GuestBinding) or guest.vm_id != vm_id:
        raise ValueError(f"Missing or mismatched admitted registry guest VM {vm_id}")
    try:
        ip = IPv4Address(guest.ip)
    except ValueError as exc:
        raise ValueError(f"Invalid admitted address for registry guest VM {vm_id}") from exc
    if str(ip) != guest.ip or ip.is_loopback or ip.is_unspecified:
        raise ValueError(f"Invalid admitted address for registry guest VM {vm_id}")
    user = guest_login_name(guest.name)
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
        raise ValueError(f"Invalid admitted login for registry guest VM {vm_id}")
    return f"{user}@{ip}"


def _assigned_images(registry, declarations, staged):
    declarations = validate_image_declarations(declarations)
    if not declarations:
        raise ValueError("Registry forwarding requires active image declarations")
    expected = {(item.owner, item.role) for item in declarations}
    by_binding = {}
    aliases = set()
    for image in staged:
        if not isinstance(image, StagedImage) or image.local_name in aliases or not image.bindings:
            raise ValueError("Invalid or duplicate staged image evidence")
        aliases.add(image.local_name)
        for binding in image.bindings:
            if binding in by_binding:
                raise ValueError("Duplicate staged image binding")
            by_binding[binding] = image
    if expected != set(by_binding):
        raise ValueError("Active declarations do not match staged image bindings")

    assignments = {}
    for item in declarations:
        image = by_binding[item.owner, item.role]
        destination = registry.destination(item)
        repository = destination.partition(":")[0]
        expected_ref = f"{registry.guest_authority}/{repository}@{item.source_manifest_digest}"
        identity = image.identity
        if (item.source_manifest_digest is None
            or item.platform not in REGISTRY_GUEST_IMAGE_PLATFORMS):
            raise ValueError(
                f"Expected a pinned forwardable image platform for {item.owner}/{item.role}"
            )
        if (
            item.local_name != image.local_name
            or expected_ref != image.immutable_ref
            or identity.manifest_digest != item.source_manifest_digest
            or identity.platform != item.platform
        ):
            raise ValueError(f"Invalid staged image identity for {item.owner}/{item.role}")
        if (
            not is_valid_sha256_digest(identity.config_digest)
            or item.expected_config_digest not in (None, identity.config_digest)
        ):
            raise ValueError(f"Invalid staged config identity for {item.owner}/{item.role}")
        size = identity.manifest.config.size
        if not 0 < size <= _METADATA_LIMIT:
            raise ValueError(f"Invalid staged config size for {item.owner}/{item.role}")
        evidence = {"alias": destination, "leaf": identity.manifest_digest,
                    "config": identity.config_digest, "size": size}
        for vm_id in item.target_vm_ids:
            assignments.setdefault(vm_id, {})[item.local_name] = evidence
    return assignments


class _Forward:
    def __init__(self, argv, vm_id):
        self.vm_id = vm_id
        self.diagnostics = bytearray()
        # The parent context owns this process across guest proof and consumer phases.
        # pylint: disable-next=consider-using-with
        self.process = subprocess.Popen(
            argv, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        try:
            self.reader.start()
        except BaseException:
            _close_forwards((self,), primary_failure=True)
            raise

    def _read(self):
        while True:
            data = self.process.stderr.read(4096)
            if not data:
                return
            self.diagnostics.extend(data[:max(0, 4096 - len(self.diagnostics))])

    def assert_live(self):
        """Report unexpected exit with only the retained bounded diagnostics."""
        status = self.process.poll()
        if status is not None:
            self.reader.join(timeout=0.1)
            detail = self.diagnostics.decode(errors="replace").strip()
            raise RuntimeError(
                f"Registry forward for VM {self.vm_id} exited ({status}): {detail!r}"
            )

    def close(self):
        """Stop and reap this exact SSH child without signaling other processes."""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        if self.reader.ident is not None:
            self.reader.join(timeout=1)
        if self.reader.is_alive():
            raise RuntimeError(f"Registry forward diagnostics did not close for VM {self.vm_id}")
        self.process.stderr.close()


def _start_forward(argv, vm_id):
    return _Forward(argv, vm_id)


@dataclass(frozen=True)
class ActiveSSHDProof:
    """Caller-attested active stock sshd listener and config for an exact guest.

    The caller must bind the stock daemon PID/start identity to the listener
    serving this guest's SSH connection and prove the effective configuration
    was loaded. A disk-only sshd -T capture does not establish this receipt.
    The digest binds the raw effective output in the guest's SSH Match context.
    """

    guest: GuestBinding
    daemon_pid: int
    daemon_start_ticks: int
    effective_config_sha256: str

    def __post_init__(self):
        if not isinstance(self.guest, GuestBinding):
            raise ValueError("Active sshd proof requires an admitted guest binding")
        if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in (
            self.daemon_pid, self.daemon_start_ticks,
        )):
            raise ValueError("Active sshd proof requires exact process identity")
        if not is_valid_sha256_digest(self.effective_config_sha256):
            raise ValueError("Active sshd proof requires an effective config digest")


@dataclass(frozen=True)
class RegistryForwards:
    """Live local handles for a fresh run's registry tunnel set."""

    registry: OwnedRegistry | SharedRegistry
    guests: tuple[GuestBinding, ...]
    _children: tuple[_Forward, ...]

    @property
    def vm_ids(self):
        """Return the exact forwarded VM IDs."""
        return tuple(guest.vm_id for guest in self.guests)

    def assert_live(self):
        """Fail if any process has already exited before consumers proceed."""
        for child in self._children:
            child.assert_live()


def _probe(argv, payload, vm_id, timeout=15):
    command = shlex.join(["/usr/bin/python3", "-c", _GUEST_PROBE, json.dumps(payload)])
    try:
        result = json.loads(_capture([*argv, command], {}, timeout, 4096))
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"Registry guest probe failed for VM {vm_id}: {exc}") from exc
    if isinstance(result, dict) and set(result) == {"ready"} and isinstance(result["ready"], bool):
        return result["ready"]
    if isinstance(result, dict) and set(result) == {"error"} and isinstance(result["error"], str):
        raise RuntimeError(f"Registry guest probe rejected VM {vm_id}: {result['error']!r}")
    raise RuntimeError(f"Invalid registry guest probe response for VM {vm_id}")


def _verify_guest(argv, payload, child):
    deadline = time.monotonic() + _READY_TIMEOUT
    while True:
        child.assert_live()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"Registry forward did not become ready for VM {child.vm_id}")
        if _probe(argv, payload, child.vm_id, timeout=remaining):
            return
        time.sleep(min(remaining, 0.1))


def _close_forwards(children, *, primary_failure):
    failures = []
    for child in reversed(children):
        try:
            child.close()
        except Exception as exc:
            _LOG.warning("Could not close owned registry forward for VM %s: %s", child.vm_id, exc)
            failures.append(child.vm_id)
    if failures and not primary_failure:
        raise RuntimeError(f"Could not close registry forwards for VMs {failures}")


@contextmanager
def registry_forwards(
    registry, declarations, staged, guests_by_id, *, ssh_key, known_hosts, ssh_admissions,
):
    """Forward the admitted registry; exact phase declarations govern guest consumption.

    Only live fresh-run handles are supported. Keep an owned registry context open
    until this context exits, and check liveness before each consumer phase.
    """
    if (not isinstance(registry, (OwnedRegistry, SharedRegistry))
        or registry.guest_authority != registry.loopback):
        raise ValueError("Registry forwarding requires the exact IPv4 loopback authority")
    if isinstance(registry, OwnedRegistry) and registry.listener_nonce is None:
        raise ValueError("Registry forwarding requires the owned listener nonce")

    assigned = _assigned_images(registry, declarations, staged)
    common_ssh = _ssh(ssh_key, known_hosts)
    port = int(registry.loopback.rpartition(":")[2])
    guest_ids = sorted(assigned)
    guests = tuple(guests_by_id.get(vm_id) for vm_id in guest_ids)
    targets = {
        vm_id: _guest_destination(guest, vm_id) for vm_id, guest in zip(guest_ids, guests)
    }
    if len({destination.partition("@")[2] for destination in targets.values()}) != len(targets):
        raise ValueError("Duplicate admitted guest destination in registry forward targets")
    if not isinstance(ssh_admissions, Mapping) or set(ssh_admissions) != set(guest_ids):
        raise ValueError("Expected active sshd proof for exactly the assigned registry guests")
    admissions = {vm_id: ssh_admissions[vm_id] for vm_id in guest_ids}
    for vm_id, guest in zip(guest_ids, guests):
        admission = admissions[vm_id]
        if not isinstance(admission, ActiveSSHDProof) or admission.guest != guest:
            raise ValueError(f"Invalid active sshd proof for registry guest VM {vm_id}")

    children = []
    try:
        for vm_id, destination in targets.items():
            admission = admissions[vm_id]
            if not _probe([*common_ssh, "--", destination], {
                "mode": "admit", "port": port, "user": destination.partition("@")[0],
                "effective_config_sha256": admission.effective_config_sha256,
                "daemon_pid": admission.daemon_pid,
                "daemon_start_ticks": admission.daemon_start_ticks,
            }, vm_id):
                raise RuntimeError(f"Registry guest VM {vm_id} did not pass forwarding admission")
            child = _start_forward([
                *common_ssh, "-N", "-o", "ExitOnForwardFailure=yes",
                "-R", f"{registry.loopback}:{registry.loopback}", "--", destination,
            ], vm_id)
            children.append(child)
            _verify_guest([*common_ssh, "--", destination], {
                "mode": "verify", "port": port, "nonce": registry.listener_nonce,
                "images": list(assigned[vm_id].values()),
            }, child)

        active = RegistryForwards(registry, guests, tuple(children))
        active.assert_live()
        yield active
        active.assert_live()
    except BaseException:
        _close_forwards(children, primary_failure=True)
        raise
    else:
        _close_forwards(children, primary_failure=False)
