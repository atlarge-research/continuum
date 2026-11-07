"""Execute first-slice software actions on admitted QEMU guest identities."""

from __future__ import annotations

from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from input.configuration.validation_utils import is_int
from modules.software.kubernetes.runtime_assets import (
    check_containerd_config,
    check_cri_image,
    check_kubeadm_aliases,
    check_pause_container,
    check_system_pods,
    prepare_kubernetes_assets,
    ready_sandbox_ids,
)
from resource_manager.kubernetes.kubernetes import wait_for_scoped_cluster
from resource_manager.owned_plan import PlaybookAction

_KUBE_PLAYBOOK = "playbooks/resource_manager/k8s_cluster.yml"
_KUBE_REGISTRY = "playbooks/resource_manager/k8s_registry.yml"
_ENDPOINT_PLAYBOOK = "playbooks/resource_manager/endpoint_install.yml"
_GROUPS = {"cloud": "clouds", "endpoint": "endpoints"}
_READINESS_COMMAND_TIMEOUT = 30


def _scope_actions(experiment, software_phase, guests):
    resources = {vm.vm_id: vm for vm in experiment.infrastructure.resources}
    bindings = {guest.vm_id: guest for guest in guests}
    if (
        len(bindings) != len(guests)
        or len({guest.name for guest in guests}) != len(guests)
        or len({guest.ip for guest in guests}) != len(guests)
    ):
        raise ValueError("duplicate admitted guest identity")
    if not all(is_int(vm_id) for vm_id in bindings) or set(bindings) != set(resources):
        raise ValueError("admitted guests do not match resolved VM IDs")
    modules = {module.id: module for module in experiment.software}
    scoped = []
    seen = {}
    for entry in software_phase.actions:
        module = modules.get(entry.owner.id)
        action = entry.action
        if (
            entry.owner.kind != ModuleKind.SOFTWARE
            or module is None
            or module.descriptor.name != entry.owner_type
            or not isinstance(action, PlaybookAction)
        ):
            raise ValueError("invalid scoped software action owner or extra variables")
        if entry.owner_type == "kubernetes":
            expected = module.assigned_vm_ids
            manifest = module.config.get("flannel_manifest_sha256")
            if not manifest:
                raise ValueError("scoped Kubernetes requires verified stock and Flannel inputs")
            actions = (_KUBE_REGISTRY, _KUBE_PLAYBOOK)
            extra = (
                {"flannel_manifest_sha256": manifest} if action.playbook == _KUBE_REGISTRY else {}
            )
        elif entry.owner_type == "endpoint_runtime":
            expected = tuple(
                vm_id for vm_id in module.assigned_vm_ids if resources[vm_id].tier == "endpoint"
            )
            actions = (_ENDPOINT_PLAYBOOK,)
            extra = {}
        else:
            raise ValueError(f"unsupported scoped software owner {entry.owner_type!r}")
        index = seen.get(entry.owner.id, 0)
        if (
            index >= len(actions) or action.playbook != actions[index]
            or not expected or action.vm_ids != expected or action.extra_vars != extra
        ):
            raise ValueError(f"{module.id}: action must target its exact assigned guests")
        targets = tuple((resources[vm_id], bindings[vm_id]) for vm_id in expected)
        scoped.append((module, action, targets))
        seen[entry.owner.id] = index + 1
    if any(
        seen.get(module.id) != (2 if module.descriptor.name == "kubernetes" else 1)
        for module in modules.values()
    ):
        raise ValueError("scoped software plan must include every selected module")
    return scoped


def _inventory(module, targets, ssh_key, join_dir, join_file, assets):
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
            "continuum_scoped_kubernetes": True,
            "rm_k8s_control_plane_image_repository": assets.authority,
            "rm_containerd_setup_registry_ip": assets.authority,
            "rm_containerd_setup_pause_image": assets.image("pause").immutable_ref,
            "rm_containerd_setup_config_src": str(
                Path(__file__).resolve().parents[2]
                / "resource_manager/kubernetes/cloud/config.toml"
            ),
            "continuum_scoped_flannel_manifest": assets.flannel_manifest,
            "continuum_scoped_flannel_path": join_file.removesuffix(".sh") + "-flannel.yml",
        }
    return {"all": {"children": groups, "vars": variables}}, controller, names


def _guest_command(guest, ssh_key, known_hosts, arguments):
    return [
        "ssh", *scoped_ssh_options(known_hosts), "-i", str(ssh_key), "--",
        f"{guest_login_name(guest.name)}@{guest.ip}", *arguments,
    ]


def _query(runner, guest, ssh_key, known_hosts, arguments, *, timeout=30):
    command = _guest_command(guest, ssh_key, known_hosts, arguments)
    output, errors = runner.run_command(command, check=False, timeout_seconds=timeout)
    if errors:
        raise ValueError(f"VM {guest.vm_id}: verified Kubernetes command failed: {arguments[0]}")
    return output


def _readiness(runner, controller, names, ssh_key, known_hosts):
    command = _guest_command(
        controller, ssh_key, known_hosts,
        ("kubectl", "--request-timeout=10s", "get", "nodes", "-o", "json"),
    )
    wait_for_scoped_cluster(
        lambda: runner.run_command(
            command, check=False, timeout_seconds=_READINESS_COMMAND_TIMEOUT
        ),
        names,
    )


def _preflight_kubeadm(query, controller, version, assets):
    query(controller, ("sudo", "-n", "test", "!", "-e", "/etc/kubernetes/admin.conf"))
    if query(controller, ("kubeadm", "version", "-o", "short")) != [version]:
        raise ValueError("installed kubeadm version does not match the resolved Kubernetes version")
    aliases = query(controller, (
        "kubeadm", "config", "images", "list",
        "--kubernetes-version", version, "--image-repository", assets.authority,
    ))
    check_kubeadm_aliases(aliases, assets.kubeadm_aliases)


def _json(query, guest, arguments):
    return json.loads("\n".join(query(guest, arguments)))


def _check_guest_images(query, targets, assets, *, pull=False):
    pause = assets.image("pause").immutable_ref
    for _resource, guest in targets:
        config = _json(query, guest, ("sudo", "-n", "crictl", "info"))
        check_containerd_config(config, assets.authority, pause)
        for image in assets.images:
            if guest.vm_id not in image.vm_ids:
                continue
            ref = (
                image.immutable_ref if image.role in {"pause", "flannel", "flannel-cni-plugin"}
                else image.alias
            )
            if pull:
                query(guest, ("sudo", "-n", "crictl", "pull", ref), timeout=120)
            actual = _json(query, guest, ("sudo", "-n", "crictl", "inspecti", "-o", "json", ref))
            check_cri_image(actual, image.immutable_ref, image.config_digest)


def _check_installed_pods(query, controller, names, targets, assets):
    controller_name = controller.name.replace("_", "")
    for attempt in range(5):
        try:
            pods = _json(query, controller, (
                "kubectl", "--request-timeout=10s", "get", "pods", "-A", "-o", "json",
            ))
            sandboxes = check_system_pods(pods, names, controller_name, assets)
            for _resource, guest in targets:
                listing = _json(query, guest, ("sudo", "-n", "crictl", "pods", "-o", "json"))
                expected = sandboxes[guest.name.replace("_", "")]
                for sandbox in ready_sandbox_ids(listing, expected):
                    actual = _json(query, guest, (
                        "sudo", "-n", "ctr", "-n", "k8s.io", "containers", "info", sandbox,
                    ))
                    check_pause_container(actual, assets.image("pause").immutable_ref)
            return
        except ValueError:
            if attempt == 4:
                raise
            time.sleep(5)


def execute_software(
    experiment, plan, guests, runner, *, ssh_key, known_hosts, invocation_dir,
    staged_images=(), forwards=None, flannel_source=None,
):
    """Run scoped software actions after the caller verifies exact guest identity and trust."""
    if "software" not in plan.targets or plan.targets != experiment.run.targets:
        raise ValueError("software phase is not selected by the resolved plan")
    if not all(Path(path).is_absolute() for path in (ssh_key, known_hosts, invocation_dir)):
        raise ValueError("scoped software requires absolute trust and invocation paths")
    software_phase = next(phase for phase in plan.phases if phase.phase == "software")
    scoped = _scope_actions(experiment, software_phase, tuple(guests))
    if not scoped:
        return
    kube_assets = {}
    for module, action, targets in scoped:
        if action.playbook == _KUBE_REGISTRY:
            if forwards is None:
                raise ValueError("scoped Kubernetes requires verified registry forwards")
            kube_assets[module.id] = prepare_kubernetes_assets(
                module, targets, software_phase.images, staged_images, forwards, flannel_source,
            )

    def query(guest, arguments, *, timeout=30):
        return _query(runner, guest, ssh_key, known_hosts, arguments, timeout=timeout)

    join_file = f"/run/continuum-kubeadm-{uuid4().hex}.sh"
    with tempfile.TemporaryDirectory(prefix="software-", dir=invocation_dir) as scratch:
        scratch = Path(scratch)
        prepared = [
            (
                module, action, targets,
                *_inventory(
                    module, targets, ssh_key, scratch, join_file, kube_assets.get(module.id)
                ),
            )
            for module, action, targets in scoped
        ]
        for module, action, _targets, _inventory_data, controller, _names in prepared:
            if action.playbook == _KUBE_REGISTRY:
                assets = kube_assets[module.id]
                _preflight_kubeadm(query, controller, module.config["kube_version"], assets)
        for index, (module, action, targets, inventory, controller, names) in enumerate(prepared):
            assets = kube_assets.get(module.id)
            if assets:
                forwards.assert_live()
            path = scratch / f"action-{index}.json"
            write_private_receipt(path, canonical_json(inventory) + b"\n", "Ansible inventory")
            aliases = tuple(f"vm_{vm_id}" for vm_id in action.vm_ids)
            runner.run_scoped_playbook(action.playbook, path, aliases, known_hosts)
            if action.playbook == _KUBE_REGISTRY:
                _check_guest_images(query, targets, assets, pull=True)
            if action.playbook == _KUBE_PLAYBOOK:
                _readiness(runner, controller, names, ssh_key, known_hosts)
                _check_guest_images(query, targets, assets)
                _check_installed_pods(query, controller, names, targets, assets)
