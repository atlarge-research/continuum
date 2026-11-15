"""Staged local QEMU infrastructure runtime for canonical experiments."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
import fcntl
from ipaddress import IPv4Address, IPv4Interface
import json
import logging
import os
from pathlib import Path
import pwd
import re
import stat
import time
from types import MappingProxyType

from infrastructure import ansible, orchestration_schema
from infrastructure.directed_links import DirectedLink, plan_static_links
from infrastructure.machine import Machine
from infrastructure.qemu import qemu
from input.configuration.resolved_lock import load_lock, prepare_lock
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu.directed_links import apply as apply_directed_links
from modules.infrastructure.qemu.deployment_state import (
    GuestAllocation, GuestBinding, OwnerWorkspace, load_resume_state, state_file_path,
)
from modules.infrastructure.qemu.host_inventory import admit_hosts
from modules.infrastructure.qemu.placement import place_resources
from modules.infrastructure.qemu.python_bootstrap import cache_identity
from modules.infrastructure.qemu.guest_images import guest_image


_COMMON_BASE = "playbooks/infrastructure/common_base_install.yml"


@dataclass(frozen=True)
class LaunchPlan:
    """The private transport context, active owner and exact guest identities."""

    config: dict
    owner: Machine
    guests: tuple[qemu.Guest, ...]
    links: tuple[DirectedLink, ...] = ()

    @property
    def addresses(self) -> frozenset[str]:
        """The exact guest and base addresses that must be reserved."""
        return frozenset([*(guest.ip for guest in self.guests), *self.owner.base_ips])


@dataclass(frozen=True)
class Deployment:
    """Verified workload identities and SSH artifact locations for phase callers."""

    owners: tuple[OwnerWorkspace, ...]
    allocations: tuple[GuestAllocation, ...]
    bindings: tuple[GuestBinding, ...]
    domains: tuple[qemu.BoundDomain, ...]
    ssh_key: Path
    known_hosts: Path
    network_validation_path: Path | None = None
    guest_release: str = "20.04"


def _validate_local_scope(experiment):
    options = experiment.provider.config
    if (
        experiment.provider.descriptor.name != "qemu"
        or options["external_physical_machines"]
        or options["cpu_pin"]
    ):
        raise ValueError("QEMU pilot requires a local unpinned QEMU provider")
    network = experiment.infrastructure.network
    if network.wireless_preset.endswith("_mahimahi"):
        raise ValueError("QEMU canonical runtime does not support Mahimahi replay")
    if network.emulation and network.wireless_preset not in {"4g", "5g"}:
        raise ValueError("QEMU canonical runtime requires a static 4g or 5g link preset")


def _validate_scope(experiment, base_recipes):
    _validate_local_scope(experiment)
    if (
        experiment.run.required_prior_phase is not None
    ):
        raise ValueError("QEMU pilot does not support retained resume")
    if not experiment.software:
        if (
            experiment.run.targets != ("infrastructure",) or experiment.benchmark or base_recipes
            or experiment.run.prepare_for_resume
        ):
            raise ValueError("QEMU pilot without selected software requires infrastructure only")
    elif experiment.run.targets not in (
        ("infrastructure", "software"), ("infrastructure", "software", "benchmark"),
    ):
        if (
            experiment.run.targets != ("infrastructure",)
            or not experiment.run.prepare_for_resume or experiment.benchmark is not None
            or experiment.provider.config["delete_on_exit"]
        ):
            raise ValueError("QEMU pilot base recipes require fresh phases or retained preparation")


def _select_recipes(experiment, base_recipes):
    requests = {} if base_recipes is None else base_recipes
    if not isinstance(requests, Mapping) or set(requests) != {
        module.id for module in experiment.software
    }:
        raise ValueError("QEMU pilot requires explicit base recipes for all selected software")
    selected = {}
    resources = {vm.vm_id: vm for vm in experiment.infrastructure.resources}
    for module in experiment.software:
        recipe = requests[module.id]
        identity = cache_identity(experiment.provider.config.get("guest_release", "20.04"))
        if not isinstance(recipe, qemu.BaseRecipe):
            raise ValueError(f"QEMU pilot requires a typed base recipe for {module.id!r}")
        supplied = set(recipe.variables).intersection(identity)
        if (
            supplied != set(identity) or any(
                type(recipe.variables[key]) is not type(value) or recipe.variables[key] != value
                for key, value in identity.items()
            )
            or any(key.startswith("continuum_guest_python_") and key not in identity
                   for key in recipe.variables)
        ):
            raise ValueError("QEMU base recipe requires the exact core guest Python identity")
        if module.descriptor.software_role == "addon" and not recipe.playbooks:
            assigned = module.assigned_vm_ids
            known = {vm.vm_id for vm in experiment.infrastructure.resources}
            if (
                not isinstance(assigned, tuple) or not assigned
                or not all(is_int(vm_id) for vm_id in assigned)
                or len(set(assigned)) != len(assigned) or not set(assigned) <= known
                or set(recipe.variables) != set(identity)
            ):
                raise ValueError(f"QEMU pilot add-on {module.id!r} has invalid empty base inputs")
            continue
        assigned = module.assigned_vm_ids
        if (not isinstance(assigned, tuple) or not assigned
            or not all(is_int(vm_id) for vm_id in assigned)
            or len(set(assigned)) != len(assigned) or not set(assigned) <= set(resources)):
            raise ValueError(f"QEMU base recipe for {module.id!r} has invalid assignments")
        if not recipe.playbooks or recipe.playbooks[-1] != _COMMON_BASE:
            raise ValueError(f"QEMU base recipe for {module.id!r} must use common setup last")
        qemu.validate_base_recipe_variables(recipe.variables)
        for tier in sorted({resources[vm_id].tier for vm_id in assigned}):
            ids = {vm.vm_id for vm in resources.values() if vm.tier == tier}
            owned = {vm_id for vm_id in assigned if resources[vm_id].tier == tier}
            if tier not in {"cloud", "edge", "endpoint"} or owned != ids or tier in selected:
                raise ValueError(
                    f"QEMU base recipe for {module.id!r} must own the entire {tier} tier "
                    "without another contributor"
                )
            selected[tier] = recipe
    return selected


def _bind_recipe(config, name, recipe):
    """Freeze the inventory values which the exact scoped installer must receive."""
    if not recipe.playbooks:
        return recipe
    orchestrator = config["domains"]["software"]["modules"][0]
    variables = {
        "continuum_repo_root": config["base"],
        "continuum_resource_manager_type": orchestrator["type"],
        "continuum_username": config["username"],
        "username": orchestration_schema.guest_login_name(name),
        "continuum_registry_ip": "",
        "registry_ip": "",
    }
    # The registry may be supplied through either existing role variable.
    registry = recipe.variables.get(
        "registry_ip", recipe.variables.get("continuum_registry_ip", ""),
    )
    if recipe.variables.get("continuum_registry_ip", registry) != registry:
        raise ValueError("QEMU pilot base recipe registry variables disagree")
    if registry and not re.fullmatch(r"[A-Za-z0-9_.:-]+", registry):
        raise ValueError("QEMU pilot base recipe registry must be a host and optional port")
    variables.update(recipe.variables)
    variables.update(cache_identity(config["infrastructure"].get("guest_release", "20.04")))
    variables["registry_ip"] = variables["continuum_registry_ip"] = registry
    bound = qemu.BaseRecipe(recipe.playbooks, variables)
    return bound


def _orchestrator_context(experiment):
    selected = tuple(module for module in experiment.software
                     if module.descriptor.software_role == "orchestrator")
    if len(selected) > 1:
        raise ValueError("QEMU requires at most one canonical orchestrator")
    orchestrator = selected[0] if selected else None
    projected = {"id": "none", "type": "none", "config": {}} if orchestrator is None else {
        "id": orchestrator.id, "type": orchestrator.descriptor.name,
        "config": dict(orchestrator.config),
    }
    return orchestrator, projected


def validate_request(experiment, *, base_recipes=None, repo_root=None):
    """Validate resolved provider and base intent without probing hosts or image sources."""
    _validate_scope(experiment, base_recipes)
    recipes = _select_recipes(experiment, base_recipes)
    orchestrator, projected = _orchestrator_context(experiment)
    config = {
        "base": str(Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[3]),
        "canonical_orchestrator": orchestrator,
        "domains": {"software": {"modules": [projected]}},
        "infrastructure": {"wireless_network_preset": ""},
    }
    for recipe in recipes.values():
        qemu.validate_base_recipe_sources(config, recipe)
    # Uncontributed slots still run core common setup, with the managed interpreter.
    if {vm.tier for vm in experiment.infrastructure.resources} - set(recipes):
        qemu.validate_base_recipe_sources(config, _common_recipe(
            experiment.provider.config.get("guest_release", "20.04")))
    return recipes


def _common_recipe(guest_release="20.04"):
    return qemu.BaseRecipe((_COMMON_BASE,), cache_identity(guest_release))


def plan(experiment, capacities, *, repo_root, username, base_recipes=None) -> LaunchPlan:
    """Plan the local pilot without reading or changing workspace or guest state."""
    recipes_by_tier = validate_request(experiment, base_recipes=base_recipes, repo_root=repo_root)
    launch = _plan_guests(experiment, capacities, repo_root, username)
    common = _common_recipe(experiment.provider.config.get("guest_release", "20.04"))
    slots = {}
    for name in launch.owner.base_names:
        tier = orchestration_schema.tier_from_base_name(name)
        slots[name] = _bind_recipe(launch.config, name, recipes_by_tier.get(tier, common))
    launch.config["qemu_base_recipes"] = MappingProxyType(slots)
    return launch


def _plan_guests(experiment, capacities, repo_root, username):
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
    orchestrator, software_context = _orchestrator_context(experiment)
    transport_targets = ["infrastructure"]
    if experiment.software:
        transport_targets.append("software")
    config = {
        "canonical_orchestrator": orchestrator,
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
        "qemu_netperf": options["netperf"],
        "domains": {
            "run": {
                "targets": transport_targets,
                "prepare_for_resume": False,
            },
            "software": {"modules": [software_context]},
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
    if "guest_release" in options:
        config["infrastructure"]["guest_release"] = guest_image(options["guest_release"]).release
    placement = options.get('placement')
    owner_by_vm = (None if placement is None else
                   {int(key): owner for key, owner in placement.items()})
    rows = place_resources(experiment.infrastructure.resources, capacities, cpu_pin=False,
                           owner_by_vm=owner_by_vm)
    if not rows:
        raise ValueError("QEMU pilot requires at least one guest")
    owner = Machine("local", True)
    guests = qemu.set_placement_ip_names(config, (owner,), rows)
    allocations = tuple(GuestAllocation(
        guest.placement.resource.vm_id, guest.placement.owner_id, guest.name, guest.ip,
    ) for guest in guests)
    links = plan_static_links(experiment.infrastructure.network,
                              experiment.infrastructure.resources, allocations,
                              endpoint_pairs=experiment.infrastructure.network.endpoint_pairs)
    if options["netperf"] and not links:
        raise ValueError("QEMU netperf requires at least one planned directed guest link")
    return LaunchPlan(config, owner, guests, links)


def prepare(experiment, *, repo_root, base_recipes=None) -> LaunchPlan:
    """Check the pilot scope, then probe the local allocation read-only."""
    validate_request(experiment, base_recipes=base_recipes, repo_root=repo_root)
    account = pwd.getpwuid(os.geteuid())
    capacities = admit_hosts({}, (Machine("local", True),))
    launch = plan(experiment, capacities, repo_root=repo_root, username=account.pw_name,
                  base_recipes=base_recipes)
    launch.config["physical_python_proofs"] = ansible.admit_physical_python(
        launch.config, (launch.owner,),
    )
    return launch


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


def _inspect_workspace_root(launch):
    base = Path(launch.config["infrastructure"]["base_path"])
    account = pwd.getpwuid(os.geteuid())
    if launch.config["username"] != account.pw_name:
        raise RuntimeError("QEMU pilot account differs from the effective account")
    if not base.is_dir() or base.resolve() != base or base == Path(account.pw_dir):
        raise RuntimeError(f"QEMU pilot requires an existing dedicated run directory: {base}")
    info = base.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not os.access(base, os.W_OK):
        raise RuntimeError(f"QEMU pilot run directory is not exclusively owned: {base}")
    # Trust the operator and root. A trusted sticky directory protects the
    # trusted child from replacement by other users, including on /tmp.
    trusted_uids = {0, os.geteuid()}
    for path in (base, *base.parents):
        ancestor = path.stat()
        if ancestor.st_uid not in trusted_uids or (
            ancestor.st_mode & 0o022 and not ancestor.st_mode & stat.S_ISVTX
        ):
            raise RuntimeError(f"QEMU pilot run directory has an untrusted ancestor: {path}")


def _inspect_workspace(launch):
    _inspect_workspace_root(launch)
    base = Path(launch.config["infrastructure"]["base_path"])
    if any(base.iterdir()):
        raise RuntimeError(f"QEMU pilot run directory must be empty: {base}")
    for path in (base, *base.parents):
        if not path.stat().st_mode & stat.S_IXOTH:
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


def _verify_guest_ssh(launch, *, timeout_seconds=600):
    """Verify each workload guest with its preseeded host key."""
    deadline = time.monotonic() + timeout_seconds
    for guest in launch.guests:
        qemu.verify_pinned_guest(
            launch.config, launch.owner, guest.name, guest.ip, deadline=deadline,
        )


def _deployment_allocation(launch):
    config, owner = launch.config, launch.owner
    workspace = OwnerWorkspace(
        owner.name, config["username"], Path(config["infrastructure"]["base_path"]),
    )
    allocations = tuple(
        GuestAllocation(guest.placement.resource.vm_id, guest.placement.owner_id,
                        guest.name, guest.ip)
        for guest in launch.guests
    )
    return workspace, allocations


def _deployment(launch, domains):
    config = launch.config
    workspace, allocations = _deployment_allocation(launch)
    by_name = {domain.name: domain for domain in domains}
    if len(domains) != len(allocations) or set(by_name) != {guest.name for guest in allocations}:
        raise RuntimeError("Live QEMU guests differ from the planned workload guests")
    bindings = []
    for guest in allocations:
        domain = by_name[guest.name]
        if domain.owner_id != workspace.owner_id or domain.owner_id != guest.owner_id:
            raise RuntimeError(f"Live QEMU owner differs for VM {guest.vm_id}")
        bindings.append(GuestBinding(
            guest.vm_id, guest.owner_id, workspace.login, guest.name, domain.uuid, guest.ip,
            Path(domain.disks[0]), Path(domain.disks[1]),
        ))
    return Deployment(
        (workspace,), allocations, tuple(bindings), domains, Path(config["ssh_key"]),
        Path(config["ssh_known_hosts_file"]),
        guest_release=config["infrastructure"].get("guest_release", "20.04"),
    )


def _require_retained_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise RuntimeError(f"Expected a trusted retained QEMU directory: {path}")


def _require_retained_file(path):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise RuntimeError(f"Expected a private retained QEMU file: {path}")


def _verify_retained_ssh_files(launch, workload_ips):
    key = Path(launch.config["ssh_key"])
    trust = Path(launch.config["ssh_known_hosts_file"])
    _require_retained_directory(key.parent)
    _require_retained_file(key)
    _require_retained_file(trust)
    pinned_ips, pinned_keys = set(), set()
    # SSH strings encode their length as a four-byte unsigned integer.
    ed25519_prefix = b"\0\0\0\x0bssh-ed25519\0\0\0 "
    try:
        for row in trust.read_text(encoding="ascii").splitlines():
            ip, algorithm, encoded = row.split(" ")
            if algorithm != "ssh-ed25519" or ip not in workload_ips or ip in pinned_ips:
                raise ValueError("invalid pin host or algorithm")
            raw = base64.b64decode(encoded, validate=True)
            if (
                not raw.startswith(ed25519_prefix) or len(raw) != len(ed25519_prefix) + 32
                or base64.b64encode(raw).decode("ascii") != encoded
                or raw in pinned_keys
            ):
                raise ValueError("invalid pin")
            pinned_ips.add(ip)
            pinned_keys.add(raw)
        if pinned_ips != workload_ips:
            raise ValueError("missing pin")
    except ValueError:
        raise RuntimeError(f"Invalid retained QEMU known_hosts: {trust}") from None


def _load_retained_state(experiment, workspace, allocations):
    directory = workspace.workspace / ".continuum"
    _require_retained_directory(directory)
    prior_path = directory / "experiment_lock.json"
    _require_retained_file(prior_path)
    prior, _ = load_lock(prior_path)
    required = experiment.run.required_prior_phase
    if (
        prior.run.targets[-1:] != (required,)
        or (
            required == "infrastructure"
            and (prior.run.targets != ("infrastructure",) or not prior.run.prepare_for_resume)
        )
        or prior.provider.config.get("delete_on_exit") is not False
    ):
        raise ValueError("QEMU prior lock does not describe an intentionally retained prior leg")
    prepared = prepare_lock(experiment)
    if prepare_lock(prior).resume_fingerprint != prepared.resume_fingerprint:
        raise ValueError("QEMU prior lock is incompatible with the requested resume")
    _require_retained_file(state_file_path(experiment))
    return load_resume_state(experiment, prepared, (workspace,), allocations)


@contextmanager
def admit_retained(experiment, capacities, *, repo_root, reserved_ips, on_verified_exit=None,
                   on_guarded_exit=None):
    """Hold the UID guard through retained identity verification and the caller's body.

    The caller must use the same source revision and establish separate authority
    for phase execution or recovery from a partially attempted phase. The optional
    callback runs only after a normal body exit and final exact domain and pinned
    SSH checks, under the guard; callers must raise body and cleanup failures.
    Shaped software-to-benchmark callers must authenticate and verify retained
    network observations inside this identity guard before any phase effects.
    """
    _validate_local_scope(experiment)
    network = experiment.infrastructure.network.emulation or experiment.provider.config["netperf"]
    if network and (experiment.run.required_prior_phase != "software"
                    or experiment.run.targets != ("benchmark",)):
        raise ValueError("QEMU retained admission does not support network shaping or netperf")
    if experiment.run.required_prior_phase not in ("infrastructure", "software"):
        raise ValueError("QEMU retained admission requires a retained resume leg")
    account = pwd.getpwuid(os.geteuid())
    launch = _plan_guests(experiment, capacities, repo_root, account.pw_name)
    workspace, allocations = _deployment_allocation(launch)
    workload_ips = frozenset(guest.ip for guest in allocations)
    if workload_ips != frozenset(reserved_ips):
        raise ValueError("QEMU retained reservation must match the exact workload addresses")
    launch.config["ssh_pinned_host_keys"] = True
    with account_guard():
        _inspect_workspace_root(launch)
        state = _load_retained_state(experiment, workspace, allocations)
        _verify_retained_ssh_files(launch, workload_ips)
        domains = tuple(qemu.BoundDomain(
            row.owner_id, row.uuid, row.name, (str(row.overlay_path), str(row.cloud_init_path)),
        ) for row in state.guests)
        qemu.verify_bound_domains(launch.config, launch.owner, domains)
        _verify_guest_ssh(launch, timeout_seconds=30)
        qemu.verify_bound_domains(launch.config, launch.owner, domains)
        verified, failure, teardown_called = False, None, False

        def teardown():
            nonlocal teardown_called
            if teardown_called:
                raise RuntimeError("retained teardown can run only once")
            teardown_called = True
            qemu.destroy_bound_domains(launch.config, launch.owner, domains)
            qemu.scrub_unattached_seeds(launch.config, launch.owner)

        try:
            yield state, _deployment(launch, domains)
            qemu.verify_bound_domains(launch.config, launch.owner, domains)
            _verify_guest_ssh(launch, timeout_seconds=30)
            qemu.verify_bound_domains(launch.config, launch.owner, domains)
            if on_verified_exit is not None:
                on_verified_exit()
            verified = True
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if on_guarded_exit is not None:
                try:
                    on_guarded_exit(verified, failure, teardown)
                except BaseException as secondary:
                    if failure is None:
                        raise
                    failure.add_note(f"Retained guarded exit failed: {secondary!r}")


def _rollback(config, owner, baseline, bound):
    try:
        if bound is None:
            bound, problems = qemu.bind_new_domains(config, owner, baseline)
            if problems:
                logging.error("QEMU launch rollback skipped protected domains: %s",
                              "; ".join(problems))
        qemu.destroy_bound_domains(config, owner, bound)
    except (Exception, SystemExit, KeyboardInterrupt) as cleanup_error:
        logging.error("QEMU launch rollback failed: %s", cleanup_error)
    _scrub_seeds_after_error(config, owner)


def _scrub_seeds_after_error(config, owner):
    try:
        qemu.scrub_unattached_seeds(config, owner)
    except (Exception, SystemExit, KeyboardInterrupt) as cleanup_error:
        logging.error("QEMU seed cleanup failed: %s", cleanup_error)


@contextmanager
def deploy(launch, *, bridge, gateway, reserved_ips, libvirt_uid, base_installer=None):
    """Hold the account guard through verified provisioning, phases and teardown."""
    config, owner = launch.config, launch.owner
    if "qemu_base_recipes" not in config:
        raise ValueError("QEMU deployment requires explicit canonical base recipes")
    qemu.validate_canonical_base_install(config, (owner,), base_installer)
    delete_on_exit = config["infrastructure"]["delete"]
    checks = {
        "bridge": bridge, "gateway": gateway, "reserved_ips": tuple(reserved_ips),
        "libvirt_uid": libvirt_uid,
    }
    baseline = inspect(launch, **checks)
    with account_guard():
        if inspect(launch, **checks) != baseline:
            raise RuntimeError("System libvirt inventory changed before QEMU launch")
        config["physical_python_proofs"] = ansible.admit_physical_python(
            config, (owner,), proofs=config.get("physical_python_proofs"),
        )
        _create_workspace(launch, libvirt_uid)
        config["ssh_pinned_host_keys"] = True
        bound = None
        try:
            installer_options = (
                {"base_installer": base_installer} if base_installer is not None else {}
            )
            qemu.start(config, (owner,), guests=launch.guests,
                       bridge_gateway=(bridge, gateway), fresh_workspace=True, **installer_options)
            bound, problems = qemu.bind_new_domains(config, owner, baseline)
            if problems:
                logging.error("QEMU launch rollback skipped protected domains: %s",
                              "; ".join(problems))
                raise RuntimeError("QEMU domain verification failed: " + "; ".join(problems))
            deployment = _deployment(launch, bound)
            _verify_guest_ssh(launch)
            observed, problems = qemu.bind_new_domains(config, owner, baseline)
            if problems or set(observed) != set(bound):
                raise RuntimeError("QEMU domain bindings changed during pinned SSH verification")
            if config["qemu_netperf"] or any(link.profile is not None for link in launch.links):
                evidence = apply_directed_links(launch, deployment)
                deployment = replace(deployment, network_validation_path=evidence)
            yield deployment
            if not delete_on_exit:
                observed, problems = qemu.bind_new_domains(config, owner, baseline)
                if problems or set(observed) != set(bound):
                    raise RuntimeError("QEMU domain bindings changed before retained completion")
                _verify_guest_ssh(launch)
                observed, problems = qemu.bind_new_domains(config, owner, baseline)
                if problems or set(observed) != set(bound):
                    raise RuntimeError("QEMU domain bindings changed during retained final SSH")
        except BaseException:
            _rollback(config, owner, baseline, bound)
            raise
        if delete_on_exit:
            try:
                qemu.destroy_bound_domains(config, owner, bound)
            except BaseException:
                _scrub_seeds_after_error(config, owner)
                raise
            qemu.scrub_unattached_seeds(config, owner)


def run(launch, *, bridge, gateway, reserved_ips, libvirt_uid, base_installer=None):
    """Run the software-free pilot through the same held deployment context."""
    with deploy(
        launch, bridge=bridge, gateway=gateway, reserved_ips=reserved_ips,
        libvirt_uid=libvirt_uid, base_installer=base_installer,
    ) as deployment:
        return deployment.domains
