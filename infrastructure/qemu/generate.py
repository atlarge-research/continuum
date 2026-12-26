"""\
Generate a QEMU configuration file
The file is generated from scratch instead of using an existing template file as
too many things can change depending on user input.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from xml.sax.saxutils import escape

import yaml

from infrastructure import orchestration_schema
from input.configuration import config_access

_KIB_PER_GIB = 1048576
_CPU_PERIOD = 100000
_MIN_QUOTA_US = 1000
_MAX_QUOTA_US = 17592186044415
_MAX_MEMORY_KIB = (2**63 - 1) // 1024  # libvirt's signed byte limit on 64-bit hosts.
_MAX_VCPUS = 2**16 - 1  # Libvirt's countCPU XML type is unsignedShort.
_CPU_MASK_LENGTH = 16384  # Libvirt's VIR_DOMAIN_CPUMASK_LEN.
# QEMU's THROTTLE_VALUE_MAX applies to the average and burst rates.
_MAX_STORAGE_BYTES_PER_SECOND = 10**15


def _tmp_path(config, name):
    """Return the canonical generated-artifact path for one temp file."""
    root = config.get("tmp_dir", os.path.join(config.get("base", "."), ".tmp"))
    return os.path.join(root, name)


def _memory_gib_to_kib(memory_gib):
    """Convert GiB to whole KiB without provisioning less memory than requested."""
    numerator, denominator = memory_gib.as_integer_ratio()
    scaled_numerator = numerator * _KIB_PER_GIB
    aligned_memory_kib, remainder = divmod(scaled_numerator, denominator)
    if remainder == 0:
        return aligned_memory_kib

    memory_kib = Decimal(str(memory_gib)) * Decimal(_KIB_PER_GIB)
    return int(memory_kib.to_integral_value(rounding=ROUND_CEILING))


DOMAIN = """\
<domain type='kvm'>
    <name>%s</name>
    <memory>%i</memory>
    <os>
        <type>hvm</type>
        <boot dev="hd"/>
    </os>
%s
    <features>
        <acpi/>
    </features>
    <vcpu placement="static">%i</vcpu>
    <cputune>
        <period>%i</period>
        <quota>%i</quota>
%s
    </cputune>
    <devices>
        <interface type='bridge'>
            <source bridge='%s'/>
            <model type='e1000'/>
        </interface>
        <disk type='file' device='disk'>
            <driver type='qcow2' cache='none'/>
            <source file='%s/.continuum/images/%s.qcow2'/>
            <target dev='vda' bus='virtio'/>
            <iotune>
                <read_bytes_sec>%i</read_bytes_sec>
                <write_bytes_sec>%i</write_bytes_sec>
                <read_bytes_sec_max>%i</read_bytes_sec_max>
                <write_bytes_sec_max>%i</write_bytes_sec_max>
            </iotune>
        </disk>
        <disk type='file' device='disk'>
            <source file='%s/.continuum/images/user_data_%s.img'/>
            <target dev='vdb' bus='virtio'/>
        </disk>
        <console type="pty">
           <target type="serial" port="1"/>
        </console>
    </devices>
</domain>
"""

NETWORK_CONFIG = """\
version: 2
ethernets:
  primary:
    match:
      name: "e*"
    dhcp4: false
    addresses: [%s/16]
    routes:
      - to: 0.0.0.0/0
        via: %s
    nameservers:
      addresses: [1.1.1.1, 8.8.8.8]
      search: []
"""


@dataclass(frozen=True)
class HostKey:
    """An ephemeral controller-side SSH key for one cloud-init seed."""

    private: str = field(repr=False)
    public: str


def _render_user_data(hostname, guest_user, ssh_key, *, host_key):
    """Render cloud-init user-data for one generated QEMU guest."""
    data = {
        "hostname": hostname,
        "fqdn": hostname,
        "manage_etc_hosts": True,
        "users": [{
            "name": guest_user,
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "groups": "users, admin",
            "homedir": f"/home/{guest_user}",
            "shell": "/bin/bash",
            "lock_passwd": True,
            "ssh_authorized_keys": [ssh_key],
        }],
        "ssh_pwauth": False,
        "disable_root": True,
        "final_message": "The system is finally up, after $UPTIME seconds",
        "ssh_deletekeys": True,
        "ssh_quiet_keygen": True,
        "ssh_keys": {"ed25519_private": host_key.private, "ed25519_public": host_key.public},
    }
    return "#cloud-config\n" + yaml.safe_dump(data, sort_keys=False)


def create_keypair(config):
    """Keep the guest SSH client key on the coordinator that opens every connection."""
    key = Path(config["ssh_key"])
    public = key.with_name(key.name + ".pub")
    key.parent.mkdir(mode=0o700, parents=True)
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "rsa", "-b", "4096", "-N", "", "-f", str(key)],
        check=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    key.chmod(0o600)
    public.chmod(0o600)


def prepare_host_keys(config, machines, guests):
    """Seed distinct identities and publish public keys before connecting to guests."""
    targets = [(guest.name, guest.ip) for guest in guests]
    targets.extend(
        (name, ip) for owner in machines for name, ip in zip(owner.base_names, owner.base_ips)
    )
    if len({name for name, _ in targets}) != len(targets) or len({
        ip for _, ip in targets
    }) != len(targets):
        raise ValueError("Pinned QEMU guest keys require distinct domains and addresses")
    keys = {}
    with tempfile.TemporaryDirectory(dir=config["tmp_dir"]) as directory:
        for index, (name, _) in enumerate(targets):
            path = Path(directory) / str(index)
            try:
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                    check=True, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                fields = path.with_suffix(".pub").read_text(encoding="ascii").split()
                if len(fields) < 2 or fields[0] != "ssh-ed25519":
                    raise ValueError("unexpected host key")
                keys[name] = HostKey(
                    path.read_text(encoding="ascii"), " ".join(fields[:2]),
                )
            except (OSError, ValueError, subprocess.SubprocessError):
                raise RuntimeError(f"Cannot generate pinned SSH identity for {name}") from None
    if len({key.public for key in keys.values()}) != len(targets):
        raise RuntimeError("Duplicate generated QEMU SSH host identities")
    path = config["ssh_known_hosts_file"]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        for name, ip in targets:
            stream.write(f"{ip} {keys[name].public}\n")
    return keys


@dataclass(frozen=True)
class _DomainLimits:
    memory_kib: int
    cores: int
    period: int
    quota: int
    pins: tuple[int, ...]
    read_bytes_per_second: int
    write_bytes_per_second: int


def _storage_bytes_per_second(limit):
    """Convert documented decimal MB/s to a representable QEMU throttle."""
    bytes_per_second = Decimal(str(limit)) * 1_000_000
    if bytes_per_second == 0:
        return 0
    if not (
        bytes_per_second.is_finite()
        and 1 <= bytes_per_second <= _MAX_STORAGE_BYTES_PER_SECOND
    ):
        raise ValueError(f"QEMU storage limit {limit} MB/s is outside the bytes/s range")
    return int(bytes_per_second)


def _placement_limits(placement):
    spec = placement.resource.spec
    if (
        not isinstance(spec.cores, int)
        or isinstance(spec.cores, bool)
        or not 1 <= spec.cores <= _MAX_VCPUS
    ):
        raise ValueError(f"cores must be an integer from 1 to {_MAX_VCPUS}")
    if not 0 < spec.memory_gb <= _MAX_MEMORY_KIB / _KIB_PER_GIB:
        raise ValueError(f"memory must be positive and fit in {_MAX_MEMORY_KIB} KiB")
    memory_kib = _memory_gib_to_kib(spec.memory_gb)
    if memory_kib > _MAX_MEMORY_KIB:
        raise ValueError(f"memory must fit in {_MAX_MEMORY_KIB} KiB")
    quota = Decimal(str(spec.cpu_quota)) * _CPU_PERIOD
    if not quota.is_finite() or (quota != 0 and not _MIN_QUOTA_US <= quota <= _MAX_QUOTA_US):
        raise ValueError(f"quota must be zero or from {_MIN_QUOTA_US} to {_MAX_QUOTA_US} us")
    return _DomainLimits(
        memory_kib,
        spec.cores,
        _CPU_PERIOD,
        int(quota),
        placement.cpu_pins,
        _storage_bytes_per_second(spec.storage_read_mbps),
        _storage_bytes_per_second(spec.storage_write_mbps),
    )


def _validated_limits(placements, *, cpu_pin):
    owner_pins = {}
    for placement in placements:
        vm_id = placement.resource.vm_id
        pins = placement.cpu_pins
        try:
            limits = _placement_limits(placement)
            if cpu_pin is not None and bool(pins) != cpu_pin:
                raise ValueError("pins do not match the requested CPU pin mode")
            if pins and (
                len(pins) != limits.cores
                or any(
                    not isinstance(cpu, int)
                    or isinstance(cpu, bool)
                    or not 0 <= cpu < _CPU_MASK_LENGTH
                    for cpu in pins
                )
                or len(set(pins)) != len(pins)
            ):
                raise ValueError(
                    f"pins require one distinct CPU ID below {_CPU_MASK_LENGTH} per vCPU"
                )
            assigned = owner_pins.setdefault(placement.owner_id, set())
            if assigned.intersection(pins):
                raise ValueError(f"pins reuse an assigned CPU on owner {placement.owner_id!r}")
            assigned.update(pins)
        except ValueError as exc:
            raise ValueError(f"QEMU VM {vm_id}: {exc}") from exc
        yield limits


def validate_placements(placements, *, cpu_pin=None):
    """Check canonical VM limits and pins without touching hosts or files.

    The live launch path must separately verify system libvirt's allowed CPUs.
    """
    for _ in _validated_limits(placements, cpu_pin=cpu_pin):
        pass


def _write_guest(config, name, ip, limits, bridge, gateway, ssh_key, using_kata, host_key):
    pins = "\n".join(
        f'        <vcpupin vcpu="{vcpu}" cpuset="{cpu}"/>'
        for vcpu, cpu in enumerate(limits.pins)
    )
    # The XML uses single quotes for attribute values.
    entities = {"'": "&apos;"}
    base_path = escape(config["infrastructure"]["base_path"], entities)
    xml_name = escape(name, entities)
    read = limits.read_bytes_per_second
    write = limits.write_bytes_per_second
    with open(_tmp_path(config, f"domain_{name}.xml"), "w", encoding="utf-8") as stream:
        stream.write(DOMAIN % (
            xml_name, limits.memory_kib,
            "    <cpu mode='host-passthrough'/>" if using_kata else "    <cpu mode='host-model'/>",
            limits.cores, limits.period, limits.quota, pins, escape(bridge, entities),
            base_path, xml_name, read, write, read, write, base_path, xml_name,
        ))
    user_data = _render_user_data(
        name.replace("_", ""), orchestration_schema.guest_login_name(name),
        ssh_key, host_key=host_key,
    )
    network_config = NETWORK_CONFIG % (ip, gateway)
    for kind, content in (("user_data", user_data), ("network_config", network_config)):
        path = _tmp_path(config, f"{kind}_{name}.yml")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)


def start(config, machines, *, guests, bridge_gateway, host_keys):
    """Render the checked network, placements and distinct SSH identities for this launch."""
    bridge_name, gateway = bridge_gateway
    expected = {guest.name for guest in guests}
    expected.update(name for owner in machines for name in owner.base_names)
    if set(host_keys) != expected:
        raise ValueError("Pinned SSH keys must match the exact QEMU domains")
    limits = _validated_limits(
        (guest.placement for guest in guests), cpu_pin=config["infrastructure"].get("cpu_pin"),
    )
    domains = [(guest.name, guest.ip, limit) for guest, limit in zip(guests, limits)]

    using_kata = False
    if config_access.orchestrator_name(config) == "kube_kata" and "kata" in str(
        config_access.orchestrator_value(config, "runtime")
    ):
        using_kata = True

    ssh_key = Path(f"{config['ssh_key']}.pub").read_text(encoding="utf-8").rstrip()
    for name, ip, domain_limits in domains:
        _write_guest(config, name, ip, domain_limits, bridge_name, gateway, ssh_key, using_kata,
                     host_keys[name])

    base_limits = _DomainLimits(_KIB_PER_GIB, 1, 0, 0, (), 0, 0)
    for machine in machines:
        for ip, name in zip(machine.base_ips, machine.base_names):
            _write_guest(config, name, ip, base_limits, bridge_name, gateway, ssh_key, using_kata,
                         host_keys[name])
