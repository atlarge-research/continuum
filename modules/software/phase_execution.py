"""Execute first-slice software actions on admitted QEMU guest identities."""

from __future__ import annotations

from ipaddress import IPv4Address
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from resource_manager.kubernetes.kubernetes import wait_for_scoped_cluster
from resource_manager.owned_plan import PlaybookAction

_KUBE_PLAYBOOK = "playbooks/resource_manager/k8s_cluster.yml"
_ENDPOINT_PLAYBOOK = "playbooks/resource_manager/endpoint_install.yml"
_GROUPS = {"cloud": "clouds", "endpoint": "endpoints"}
_READINESS_COMMAND_TIMEOUT = 30


def _scope_actions(experiment, plan, guests):
    resources = {vm.vm_id: vm for vm in experiment.infrastructure.resources}
    bindings = {guest.vm_id: guest for guest in guests}
    if (
        len(bindings) != len(guests)
        or len({guest.name for guest in guests}) != len(guests)
        or len({guest.ip for guest in guests}) != len(guests)
    ):
        raise ValueError("duplicate admitted guest identity")
    if set(bindings) != set(resources):
        raise ValueError("admitted guests do not match resolved VM IDs")
    modules = {module.id: module for module in experiment.software}
    scoped = []
    seen = set()
    for entry in next(phase.actions for phase in plan.phases if phase.phase == "software"):
        module = modules.get(entry.owner.id)
        action = entry.action
        if (
            entry.owner.kind != ModuleKind.SOFTWARE
            or entry.owner.id in seen
            or module is None
            or module.descriptor.name != entry.owner_type
            or not isinstance(action, PlaybookAction)
            or action.extra_vars
        ):
            raise ValueError("invalid scoped software action owner or extra variables")
        if entry.owner_type == "kubernetes":
            expected = module.assigned_vm_ids
            playbook = _KUBE_PLAYBOOK
        elif entry.owner_type == "endpoint_runtime":
            expected = tuple(
                vm_id for vm_id in module.assigned_vm_ids if resources[vm_id].tier == "endpoint"
            )
            playbook = _ENDPOINT_PLAYBOOK
        else:
            raise ValueError(f"unsupported scoped software owner {entry.owner_type!r}")
        if action.playbook != playbook or not expected or action.vm_ids != expected:
            raise ValueError(f"{module.id}: action must target its exact assigned guests")
        targets = tuple((resources[vm_id], bindings[vm_id]) for vm_id in expected)
        scoped.append((module, action, targets))
        seen.add(entry.owner.id)
    if seen != set(modules):
        raise ValueError("scoped software plan must include every selected module")
    return scoped


def _inventory(module, targets, ssh_key, join_dir, join_file):
    groups = {}
    names = {}
    controller = None
    for resource, guest in targets:
        hostname = guest.name.replace("_", "")  # QEMU cloud-init uses this hostname.
        if (
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", hostname)
            or hostname in names
            or str(IPv4Address(guest.ip)) != guest.ip
        ):
            raise ValueError(f"invalid or duplicate guest hostname/address for VM {guest.vm_id}")
        names[hostname] = guest.ip
        group = _GROUPS.get(resource.tier)
        if module.descriptor.name == "kubernetes":
            if group != "clouds":
                raise ValueError("stock Kubernetes requires cloud guest assignments")
            if resource.tags.get("role") == "controller":
                if controller is not None:
                    raise ValueError("Kubernetes requires exactly one assigned controller")
                controller = guest
                group = "cloudcontroller"
        host = {
            "ansible_host": guest.ip,
            "ansible_user": guest_login_name(guest.name),
            "ansible_ssh_private_key_file": str(ssh_key),
        }
        groups.setdefault(group, {"hosts": {}})["hosts"][f"vm_{guest.vm_id}"] = host
    variables = {}
    if module.descriptor.name == "kubernetes":
        if controller is None:
            raise ValueError("Kubernetes requires exactly one assigned controller")
        variables = {
            "rm_k8s_control_plane_cloud_ip": controller.ip,
            "rm_k8s_control_plane_username": guest_login_name(controller.name),
            "rm_k8s_control_plane_kubeversion": module.config["kube_version"].removeprefix("v"),
            "continuum_scoped_join_dir": str(join_dir),
            "continuum_scoped_join_file": join_file,
            "continuum_scoped_join_workers": len(targets) > 1,
        }
    return {"all": {"children": groups, "vars": variables}}, controller, names


def _readiness(runner, controller, names, ssh_key, known_hosts):
    command = [
        "ssh", *scoped_ssh_options(known_hosts), "-i", str(ssh_key), "--",
        f"{guest_login_name(controller.name)}@{controller.ip}",
        "kubectl", "--request-timeout=10s", "get", "nodes", "-o", "json",
    ]
    wait_for_scoped_cluster(
        lambda: runner.run_command(command, check=False, timeout_seconds=_READINESS_COMMAND_TIMEOUT),
        names,
    )


def execute_software(experiment, plan, guests, runner, *, ssh_key, known_hosts, invocation_dir):
    """Run scoped software actions after the caller verifies exact guest identity and trust."""
    if "software" not in plan.targets or plan.targets != experiment.run.targets:
        raise ValueError("software phase is not selected by the resolved plan")
    if not all(Path(path).is_absolute() for path in (ssh_key, known_hosts, invocation_dir)):
        raise ValueError("scoped software requires absolute trust and invocation paths")
    scoped = _scope_actions(experiment, plan, tuple(guests))
    if not scoped:
        return

    join_file = f"/run/continuum-kubeadm-{uuid4().hex}.sh"
    with tempfile.TemporaryDirectory(prefix="software-", dir=invocation_dir) as scratch:
        scratch = Path(scratch)
        prepared = [
            (action, *_inventory(module, targets, ssh_key, scratch, join_file))
            for module, action, targets in scoped
        ]
        for index, (action, inventory, controller, names) in enumerate(prepared):
            path = scratch / f"action-{index}.json"
            write_private_receipt(path, canonical_json(inventory) + b"\n", "Ansible inventory")
            aliases = tuple(f"vm_{vm_id}" for vm_id in action.vm_ids)
            runner.run_scoped_playbook(action.playbook, path, aliases, known_hosts)
            if controller is not None:
                _readiness(runner, controller, names, ssh_key, known_hosts)
