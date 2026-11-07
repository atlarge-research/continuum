"""Staged local QEMU infrastructure runtime for canonical experiments."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
from ipaddress import IPv4Address, IPv4Interface
import json
import logging
import os
from pathlib import Path
import pwd
import re
import stat

from infrastructure import orchestration_schema
from infrastructure.machine import Machine
from infrastructure.qemu import qemu
from modules.infrastructure.qemu.host_inventory import admit_hosts
from modules.infrastructure.qemu.placement import place_resources


@dataclass(frozen=True)
class LaunchPlan:
    """The private transport context, active owner and exact guest identities."""

    config: dict
    owner: Machine
    guests: tuple[qemu.Guest, ...]

    @property
    def addresses(self) -> frozenset[str]:
        """The exact guest and base addresses that must be reserved."""
        return frozenset([*(guest.ip for guest in self.guests), *self.owner.base_ips])


def _validate_scope(experiment):
    options = experiment.provider.config
    if (
        experiment.provider.descriptor.name != "qemu"
        or options["external_physical_machines"]
        or options["cpu_pin"]
    ):
        raise ValueError("QEMU pilot requires a local unpinned QEMU provider")
    if (
        options["netperf"]
        or experiment.infrastructure.network.emulation
        or experiment.infrastructure.network.wireless_preset.endswith("_mahimahi")
    ):
        raise ValueError("QEMU pilot does not support network emulation or netperf")
    if (
        experiment.run.targets != ("infrastructure",)
        or experiment.run.prepare_for_resume
        or experiment.run.required_prior_phase is not None
        or experiment.software
        or experiment.benchmark is not None
    ):
        raise ValueError(
            "QEMU pilot requires infrastructure without resume, selected software or benchmark"
        )


def plan(experiment, capacities, *, repo_root, username) -> LaunchPlan:
    """Plan the local pilot without reading or changing workspace or guest state."""
    _validate_scope(experiment)
    if tuple(host.owner_id for host in capacities) != ("local",):
        raise ValueError("QEMU pilot requires exactly one admitted local host")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", username):
        raise ValueError("QEMU pilot requires a valid local account name")
    options = experiment.provider.config
    base = Path(options["base_path"])
    repo = Path(repo_root)
    if not base.is_absolute() or not repo.is_absolute() or base == repo or base in repo.parents:
        raise ValueError("QEMU pilot requires an absolute dedicated run directory")
    ssh_dir = base / ".continuum" / "ssh"
    config = {
        "base": str(repo),
        "home": str(base),
        "username": username,
        "ssh_key": str(ssh_dir / "id_rsa_continuum"),
        "ssh_known_hosts_file": str(ssh_dir / "known_hosts"),
        "ssh_strict_host_key_checking": "yes",
        "tmp_dir": str(base / ".continuum" / "tmp"),
        "postfixIP_lower": 2,
        "postfixIP_upper": 252,
        "mode": "cloud",
        # The generic infrastructure base has no module-owned software or images.
        "prefetch_image_requirements": [],
        "domains": {
            "run": {"targets": ["infrastructure"], "prepare_for_resume": False},
            "software": {"modules": [{"id": "none", "type": "none", "config": {}}]},
        },
        "infrastructure": {
            "base_path": str(base),
            "provider": "qemu",
            "cpu_pin": False,
            "delete": options["delete_on_exit"],
            "prefixIP": options["ip"]["prefix"],
            "middleIP": options["ip"]["middle"],
            "middleIP_base": options["ip"]["middle_base"],
            "wireless_network_preset": experiment.infrastructure.network.wireless_preset,
        },
    }
    rows = place_resources(experiment.infrastructure.resources, capacities, cpu_pin=False)
    if not rows:
        raise ValueError("QEMU pilot requires at least one guest")
    owner = Machine("local", True)
    guests = qemu.set_placement_ip_names(config, (owner,), rows)
    return LaunchPlan(config, owner, guests)


def prepare(experiment, *, repo_root) -> LaunchPlan:
    """Check the pilot scope, then probe the local allocation read-only."""
    _validate_scope(experiment)
    account = pwd.getpwuid(os.geteuid())
    capacities = admit_hosts({}, (Machine("local", True),))
    return plan(experiment, capacities, repo_root=repo_root, username=account.pw_name)


@contextmanager
def account_guard(home=None):
    """Exclude concurrent canonical runs for the effective UID across run roots."""
    if home is None:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    path = home / ".continuum-qemu-account.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise RuntimeError(f"Invalid QEMU account guard file {path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("This account already has an active QEMU run") from exc
        yield
    finally:
        os.close(fd)


def _inspect_workspace(launch):
    base = Path(launch.config["infrastructure"]["base_path"])
    account = pwd.getpwuid(os.geteuid())
    if launch.config["username"] != account.pw_name:
        raise RuntimeError("QEMU pilot account differs from the effective account")
    if not base.is_dir() or base.resolve() != base or base == Path(account.pw_dir):
        raise RuntimeError(f"QEMU pilot requires an existing dedicated run directory: {base}")
    info = base.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not os.access(base, os.W_OK):
        raise RuntimeError(f"QEMU pilot run directory is not exclusively owned: {base}")
    if any(base.iterdir()):
        raise RuntimeError(f"QEMU pilot run directory must be empty: {base}")
    # Trust the operator and root. A trusted sticky directory protects the
    # trusted child from replacement by other users, including on /tmp.
    trusted_uids = {0, os.geteuid()}
    for path in (base, *base.parents):
        ancestor = path.stat()
        if ancestor.st_uid not in trusted_uids or (
            ancestor.st_mode & 0o022 and not ancestor.st_mode & stat.S_ISVTX
        ):
            raise RuntimeError(f"QEMU pilot run directory has an untrusted ancestor: {path}")
        if not ancestor.st_mode & stat.S_IXOTH:
            raise RuntimeError(f"QEMU traversal must be pre-authorized on {path}")


def _owner_output(launch, args, **kwargs):
    [(output, errors)] = launch.owner.process_on_owner(launch.config, args, **kwargs)
    if errors:
        raise RuntimeError(f"{args[0]} failed on QEMU owner {launch.owner.name}: {errors}")
    return output


def _create_workspace(launch, libvirt_uid):
    temporary = Path(launch.config["tmp_dir"])
    workspace = temporary.parent
    workspace.mkdir(mode=0o700)
    # Replace inherited ACLs before creating anything beneath the private root.
    _owner_output(launch, ["setfacl", "-k", "--", str(workspace)], timeout_seconds=10)
    acl = f"u::rwx,u:{libvirt_uid}:--x,g::---,m::--x,o::---"
    _owner_output(launch, ["setfacl", "--set", acl, "--", str(workspace)], timeout_seconds=10)
    images = workspace / "images"
    images.mkdir(mode=0o755)
    images.chmod(0o755)
    temporary.mkdir(mode=0o700)


def _ip_json(launch, *args):
    output = _owner_output(launch, ["ip", "-j", *args], timeout_seconds=10)
    try:
        rows = json.loads("".join(output))
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("expected a list of objects")
        return rows
    except ValueError as exc:
        raise RuntimeError(f"Invalid ip inspection output for {' '.join(args)}") from exc


def _inspect_network(launch, bridge, gateway, reserved_ips):
    if launch.addresses != frozenset(reserved_ips):
        raise RuntimeError(
            "QEMU pilot reservation must match the concrete guest and base addresses"
        )
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,15}", bridge):
        raise RuntimeError("Invalid QEMU pilot bridge name")
    links = _ip_json(launch, "-d", "link", "show", "dev", bridge)
    if (
        len(links) != 1
        or links[0].get("linkinfo", {}).get("info_kind") != "bridge"
        or "UP" not in links[0].get("flags", ())
    ):
        raise RuntimeError(f"QEMU pilot requires an up bridge: {bridge}")

    gateway = IPv4Address(gateway)
    addresses = {IPv4Address(value) for value in launch.addresses}
    interfaces = _ip_json(launch, "-4", "addr", "show")
    local_ips = set()
    bridge_interfaces = []
    for interface in interfaces:
        for row in interface.get("addr_info", ()):
            address = IPv4Interface(f"{row['local']}/{row['prefixlen']}")
            local_ips.add(address.ip)
            if interface.get("ifname") == bridge:
                bridge_interfaces.append(address)
    if addresses.intersection(local_ips | {gateway}):
        raise RuntimeError("QEMU pilot address conflicts with a host or gateway address")
    if not any(
        all(ip in subnet and ip not in (subnet.network_address, subnet.broadcast_address)
            for ip in addresses | {gateway})
        for subnet in (interface.network for interface in bridge_interfaces)
    ):
        raise RuntimeError(f"QEMU pilot addresses and gateway are not on the {bridge} subnet")
    if any(
        IPv4Interface(f"{ip}/16").network != IPv4Interface(f"{gateway}/16").network
        for ip in addresses
    ):
        raise RuntimeError("QEMU pilot cloud-init addresses and gateway must share a /16")
    if not any(interface.ip == gateway for interface in bridge_interfaces):
        routes = _ip_json(launch, "-4", "route", "show", "default", "dev", bridge)
        if not any(route.get("gateway") == str(gateway) for route in routes):
            raise RuntimeError(f"QEMU pilot cannot verify gateway {gateway} on {bridge}")
    neighbors = _ip_json(launch, "-4", "neigh", "show", "dev", bridge)
    if any(row.get("dst") in launch.addresses and row.get("lladdr") for row in neighbors):
        raise RuntimeError(f"QEMU pilot address has an existing link-layer neighbor on {bridge}")


def inspect(launch, *, bridge, gateway, reserved_ips, libvirt_uid):
    """Verify the explicit allocation and system libvirt without changing either."""
    if (
        not isinstance(libvirt_uid, int) or isinstance(libvirt_uid, bool)
        or libvirt_uid <= 0 or libvirt_uid == os.geteuid()
    ):
        raise ValueError("QEMU pilot requires a distinct, non-root libvirt service UID")
    _inspect_workspace(launch)
    _inspect_network(launch, bridge, gateway, reserved_ips)
    required_vcpus = max(guest.placement.resource.spec.cores for guest in launch.guests)
    return qemu.inspect_fresh_start(launch.config, launch.owner, required_vcpus=required_vcpus)


def _check_guest_connectivity(launch):
    """Check SSH and the expected hostname after trust-on-first-use key discovery."""
    for guest in launch.guests:
        user = orchestration_schema.guest_login_name(guest.name)
        target = f"{user}@{guest.ip}"
        [(output, errors)] = launch.owner.process(
            launch.config, ["hostname"], ssh=target, timeout_seconds=30,
        )
        if errors or output != [guest.name.replace("_", "")]:
            raise RuntimeError(f"Cannot verify SSH connectivity and hostname at {target}")


def run(launch, *, bridge, gateway, reserved_ips, libvirt_uid):
    """Launch the checked local pilot under the account guard and return its bindings."""
    checks = {
        "bridge": bridge, "gateway": gateway, "reserved_ips": tuple(reserved_ips),
        "libvirt_uid": libvirt_uid,
    }
    baseline = inspect(launch, **checks)
    with account_guard():
        if inspect(launch, **checks) != baseline:
            raise RuntimeError("System libvirt inventory changed before QEMU launch")
        config, owner = launch.config, launch.owner
        _create_workspace(launch, libvirt_uid)
        try:
            qemu.start(config, (owner,), guests=launch.guests,
                       bridge_gateway=(bridge, gateway), fresh_workspace=True)
            bound, problems = qemu.bind_new_domains(config, owner, baseline)
            if problems:
                raise RuntimeError("QEMU domain verification failed: " + "; ".join(problems))
            if {domain.name for domain in bound} != {guest.name for guest in launch.guests}:
                raise RuntimeError("Live QEMU guests differ from the planned workload guests")
            _check_guest_connectivity(launch)
        except (Exception, SystemExit, KeyboardInterrupt):
            try:
                bound, problems = qemu.bind_new_domains(config, owner, baseline)
                if problems:
                    logging.error("QEMU launch rollback skipped protected domains: %s",
                                  "; ".join(problems))
                qemu.destroy_bound_domains(config, owner, bound)
            except (Exception, SystemExit) as cleanup_error:
                logging.error("QEMU launch rollback failed: %s", cleanup_error)
            raise
        if config["infrastructure"]["delete"]:
            qemu.destroy_bound_domains(config, owner, bound)
        return bound
