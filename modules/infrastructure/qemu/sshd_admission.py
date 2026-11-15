"""Attest the active stock sshd policy on held, pinned QEMU pilot guests."""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Sequence
from ipaddress import IPv4Address
from uuid import UUID

from infrastructure.pinned_image_registry import _capture
from infrastructure.registry_forwarding import ActiveSSHDProof, _guest_destination, _ssh
from input.configuration.image_requirements import is_valid_sha256_digest
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu.deployment_state import GuestAllocation, OwnerWorkspace
from modules.infrastructure.qemu.runtime import Deployment


# Runs only through the already pinned guest connection and its noninteractive sudo.
_PROBE = r'''
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

SSHD = "/usr/sbin/sshd"
SYSTEMCTL = "/usr/bin/systemctl"
PROPERTIES = (
    "FragmentPath", "DropInPaths", "NeedDaemonReload", "LoadState", "ActiveState",
    "SubState", "MainPID", "Environment", "EnvironmentFiles", "RootDirectory",
    "RootImage", "TriggeredBy", "ExecCondition", "ExecStartPre", "ExecStart",
    "ExecStartPost", "ExecReload",
)

def command(*args):
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, timeout=5, env={"LC_ALL": "C", "PATH": "/usr/bin:/usr/sbin"},
    ).stdout

def unit_properties(unit, properties):
    output = command(SYSTEMCTL, "show", "--no-pager", "--all",
                     *("--property=" + key for key in properties), unit)
    exec_lists = {"ExecCondition", "ExecStartPre", "ExecStart", "ExecStartPost", "ExecReload"}
    rows = {}
    for line in output.decode().splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in properties:
            raise ValueError("unexpected systemd unit property")
        if key in rows:
            if key not in exec_lists:
                raise ValueError("duplicate systemd unit property")
            rows[key] += " " + value
        else:
            rows[key] = value
    for key in ("ExecCondition", "ExecStartPost"):
        if key in properties:
            rows.setdefault(key, "")
    if set(rows) != set(properties):
        raise ValueError("incomplete systemd unit properties")
    return rows

def argv_entries(value):
    return re.findall(r"\{ path=([^;]+?) ; argv\[\]=([^;]+?) ;", value)

def validate_service(service, socket_state):
    if (
        service["FragmentPath"] not in (
            "/lib/systemd/system/ssh.service", "/usr/lib/systemd/system/ssh.service"
        )
        or any(service[key] for key in (
            "DropInPaths", "Environment", "RootImage", "TriggeredBy", "ExecCondition",
            "ExecStartPost",
        ))
        or service["RootDirectory"] not in ("", "/")
        or service["EnvironmentFiles"] not in ("", "/etc/default/ssh (ignore_errors=yes)")
        or service["NeedDaemonReload"] != "no"
        or (service["LoadState"], service["ActiveState"], service["SubState"])
           != ("loaded", "active", "running")
        or socket_state != "inactive"
    ):
        raise ValueError("unexpected ssh.service override or socket activation")
    starts = argv_entries(service["ExecStart"])
    reloads = argv_entries(service["ExecReload"])
    if (
        argv_entries(service["ExecStartPre"]) != [(SSHD, SSHD + " -t")]
        or starts not in ([(SSHD, SSHD + " -D $SSHD_OPTS")], [(SSHD, SSHD + " -D")])
        or len(reloads) != 2
        or reloads[0] != (SSHD, SSHD + " -t")
        or reloads[1][0] not in ("/bin/kill", "/usr/bin/kill")
        or reloads[1][1] not in (
            reloads[1][0] + " -HUP $MAINPID", reloads[1][0] + " -HUP ${MAINPID}",
        )
    ):
        raise ValueError("unexpected ssh.service start or reload command")
    pid = int(service["MainPID"])
    if pid <= 1:
        raise ValueError("missing ssh.service MainPID")
    return pid

def root_owned_file(path):
    info = os.lstat(path)
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise ValueError("unexpected stock sshd file ownership or type")

def live_process(pid):
    root = Path(f"/proc/{pid}")
    if os.readlink(root / "exe") != SSHD or os.readlink(root / "root") != "/":
        raise ValueError("active sshd executable or process root differs")
    if not os.path.samefile(root / "exe", SSHD):
        raise ValueError("active sshd executable does not match the stock path")
    argv = (root / "cmdline").read_bytes().rstrip(b"\0").decode()
    title = re.fullmatch(
        r"sshd: /usr/sbin/sshd -D \[listener\](?: [0-9]+ of [0-9]+-[0-9]+ startups)?",
        argv,
    )
    if argv != SSHD + "\0-D" and title is None:
        raise ValueError("active sshd arguments contain an unproved override")
    for item in (root / "environ").read_bytes().split(b"\0"):
        key, _, value = item.partition(b"=")
        if value and (key in (b"SSHD_OPTS", b"LISTEN_FDS", b"LISTEN_PID")
                      or key.startswith(b"LD_")):
            raise ValueError("active sshd environment contains an unproved override")
    head, separator, fields = (root / "stat").read_text(encoding="ascii").rpartition(")")
    fields = fields.split()
    if (not separator or not head.startswith(f"{pid} (") or len(fields) <= 19
            or fields[0] in ("Z", "X", "x")):
        raise ValueError("active sshd process is not live")
    return int(fields[19])

def validate_listeners(output, pid, address, port):
    matches = False
    for line in output.splitlines():
        fields = line.strip().split(None, 5)
        if len(fields) != 6 or fields[0] != "LISTEN":
            raise ValueError("unexpected ssh listener record")
        endpoint, process = fields[3], fields[5]
        if not re.fullmatch(r'users:\(\("sshd",pid=' + str(pid) + r',fd=[0-9]+\)\)', process):
            raise ValueError("SSH listener does not belong exclusively to MainPID")
        host, sep, local_port = endpoint.rpartition(":")
        if not sep or local_port != str(port):
            raise ValueError("unexpected SSH listener port")
        if host in (address, "0.0.0.0", "*"):
            matches = True
    if not matches:
        raise ValueError("MainPID does not serve the authenticated guest IPv4 listener")

def snapshot(request, connection):
    if os.geteuid() != 0 or os.environ.get("SUDO_USER") != request["login"]:
        raise ValueError("unexpected authenticated guest login")
    remote, _remote_port, local, port = connection.split()
    remote, local = (str(ipaddress.IPv4Address(value)) for value in (remote, local))
    if local != request["ip"] or port != "22":
        raise ValueError("SSH connection does not match the assigned address and port")
    service = unit_properties("ssh.service", PROPERTIES)
    socket = unit_properties("ssh.socket", ("ActiveState",))
    pid = validate_service(service, socket["ActiveState"])
    for path in (service["FragmentPath"], SSHD, "/etc/ssh/sshd_config"):
        root_owned_file(path)
    if service["EnvironmentFiles"] and os.path.lexists("/etc/default/ssh"):
        root_owned_file("/etc/default/ssh")
        lines = Path("/etc/default/ssh").read_text(encoding="ascii").splitlines()
        for line in lines:
            line = line.strip()
            if line and not line.startswith("#") and line not in (
                "SSHD_OPTS=", 'SSHD_OPTS=""', "SSHD_OPTS=''",
            ):
                raise ValueError("unexpected stock sshd environment file setting")
    start = live_process(pid)
    listeners = command("/usr/bin/ss", "-H", "-ltnp", "sport", "=", ":22").decode()
    validate_listeners(listeners, pid, local, 22)
    match = f"user={request['login']},host={remote},addr={remote},laddr={local},lport={port}"
    effective = command(SSHD, "-T", "-C", match)
    settings = dict(line.split(None, 1) for line in effective.decode().splitlines() if " " in line)
    if (
        settings.get("usedns") != "no"
        or settings.get("gatewayports") not in ("no", "clientspecified")
        or settings.get("allowtcpforwarding") not in ("yes", "remote")
    ):
        raise ValueError("effective sshd Match policy is incompatible with scoped forwarding")
    if live_process(pid) != start:
        raise ValueError("sshd MainPID changed while inspecting the listener")
    return {
        "pid": pid, "start_ticks": start,
        "effective_sha256": "sha256:" + hashlib.sha256(effective).hexdigest(),
        "connection": [remote, local, 22],
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
    }

def reload_observed(output, snapshot, after):
    restart = 0
    for line in output.splitlines():
        entry = json.loads(line)
        if (entry.get("_PID") != str(snapshot["pid"])
                or entry.get("_BOOT_ID") != snapshot["boot_id"].replace("-", "")):
            continue
        stamp = int(entry.get("__MONOTONIC_TIMESTAMP", 0))
        if stamp <= after:
            continue
        message = entry.get("MESSAGE")
        if message == "Received SIGHUP; restarting.":
            restart = stamp
        elif restart and stamp > restart and message in (
            "Server listening on 0.0.0.0 port 22.",
            f"Server listening on {snapshot['connection'][1]} port 22.",
        ):
            return True
    return False

def await_reload(observed, after):
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        journal = command(
            "/usr/bin/journalctl", "--no-pager", "--unit=ssh.service", "--boot",
            "--lines=80", "--output=json", f"_PID={observed['pid']}",
        ).decode()
        if reload_observed(journal, observed, after):
            return
        time.sleep(0.2)
    raise ValueError("no fresh sshd restart and listener evidence")

def probe(request, connection):
    observed = snapshot(request, connection)
    if request["mode"] == "reload":
        command(SSHD, "-t")
        observed["reload_after"] = time.monotonic_ns() // 1000
        command(SYSTEMCTL, "reload", "ssh.service")
        await_reload(observed, observed["reload_after"])
    elif request["mode"] == "confirm":
        await_reload(observed, request["after"])
        observed["reloaded"] = True
    else:
        raise ValueError("unexpected sshd proof operation")
    return observed

if __name__ == "__main__":
    try:
        print(json.dumps(probe(json.loads(sys.argv[1]), sys.argv[2])))
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        # Do not echo commands, environment, or guest configuration in a failure receipt.
        print(json.dumps({"failed": True}))
'''


def _scope(deployment, vm_ids):
    if (not isinstance(deployment, Deployment) or not deployment.owners
        or any(not isinstance(owner, OwnerWorkspace) for owner in deployment.owners)):
        raise ValueError("sshd admission requires the held QEMU deployment")
    owners = {owner.owner_id: owner for owner in deployment.owners}
    if (len(owners) != len(deployment.owners) or deployment.owners[0].owner_id != 'local'
        or len(owners) > 1 and not callable(deployment.guard_check)):
        raise ValueError('sshd admission requires unique owners and a guarded local coordinator')
    ssh_dir = owners['local'].workspace / ".continuum" / "ssh"
    ids = tuple(vm_ids)
    if (
        not ids
        or any(not is_int(vm_id) or vm_id <= 0 for vm_id in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("sshd admission requires unique assigned VM IDs")
    if (
        deployment.ssh_key != ssh_dir / "id_rsa_continuum"
        or deployment.known_hosts != ssh_dir / "known_hosts"
    ):
        raise ValueError("sshd admission requires the exact deployment SSH artifacts")
    bindings = {guest.vm_id: guest for guest in deployment.bindings}
    if len(bindings) != len(deployment.bindings) or not set(ids) <= bindings.keys():
        raise ValueError("sshd admission requires an exact guest binding for each assigned VM")
    for vm_id in ids:
        guest = bindings[vm_id]
        owner = owners.get(guest.owner_id)
        if owner is None:
            raise ValueError(f'VM {vm_id} lacks an admitted physical owner')
        disks = (str(guest.overlay_path), str(guest.cloud_init_path))
        matches = [
            domain for domain in deployment.domains
            if (domain.owner_id, domain.name, domain.uuid, domain.disks)
            == (owner.owner_id, guest.name, guest.uuid, disks)
        ]
        if (
            len(matches) != 1
            or guest.owner_id != owner.owner_id
            or guest.owner_login != owner.login
            or deployment.allocations.count(
                GuestAllocation(vm_id, guest.owner_id, guest.name, guest.ip)
            ) != 1
        ):
            raise ValueError(f"VM {vm_id} lacks an exact admitted QEMU binding")
        _guest_destination(guest, vm_id)
    return tuple(bindings[vm_id] for vm_id in ids)


def _probe(ssh, guest, mode, *, after=None):
    destination = _guest_destination(guest, guest.vm_id)
    request = {"mode": mode, "login": destination.partition("@")[0], "ip": guest.ip}
    if after is not None:
        request["after"] = after
    remote = shlex.join([
        "/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", "-c", _PROBE,
        json.dumps(request, separators=(",", ":")),
    ]) + ' "$SSH_CONNECTION"'
    command = [*ssh, "-o", "HostKeyAlgorithms=ssh-ed25519", "--", destination, remote]
    try:
        result = json.loads(_capture(command, os.environ.copy(), 50, 8192))
        if not isinstance(result, dict) or result.get("failed"):
            raise ValueError("guest sshd inspection failed")
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError(f"VM {guest.vm_id}: cannot verify active sshd {mode} proof") from None
    return result


def _identity(result, guest):
    try:
        pid, start = result["pid"], result["start_ticks"]
        digest, boot = result["effective_sha256"], result["boot_id"]
        remote, local, port = result["connection"]
        if not is_int(pid) or pid <= 1 or not is_int(start) or start <= 0:
            raise ValueError("invalid sshd process identity")
        if (
            not is_valid_sha256_digest(digest)
            or not isinstance(boot, str)
            or str(UUID(boot)) != boot
        ):
            raise ValueError("invalid sshd policy or boot identity")
        if (
            str(IPv4Address(remote)) != remote or local != guest.ip
            or not is_int(port) or port != 22
        ):
            raise ValueError("invalid sshd connection identity")
    except (KeyError, TypeError, ValueError):
        raise RuntimeError(f"VM {guest.vm_id}: invalid active sshd identity") from None
    return pid, start, digest, boot, remote, local, port


def attest_sshd(
    deployment: Deployment, vm_ids: Sequence[int],
) -> dict[int, ActiveSSHDProof]:
    """Test and reload stock sshd, then reauthenticate and attest the loaded policy."""
    guests = _scope(deployment, vm_ids)
    if deployment.guard_check is not None:
        deployment.guard_check()
    ssh = _ssh(deployment.ssh_key, deployment.known_hosts)
    proofs = {}
    for guest in guests:
        if deployment.guard_check is not None:
            deployment.guard_check()
        before = _probe(ssh, guest, "reload")
        identity = _identity(before, guest)
        after = before.get("reload_after")
        if not is_int(after) or after <= 0:
            raise RuntimeError(f"VM {guest.vm_id}: invalid sshd reload evidence")
        if deployment.guard_check is not None:
            deployment.guard_check()
        confirmed = _probe(ssh, guest, "confirm", after=after)
        if confirmed.get("reloaded") is not True or _identity(confirmed, guest) != identity:
            raise RuntimeError(f"VM {guest.vm_id}: active sshd changed or reload was not proved")
        pid, start, digest, *_ = identity
        proofs[guest.vm_id] = ActiveSSHDProof(guest, pid, start, digest)
    if deployment.guard_check is not None:
        deployment.guard_check()
    return proofs
