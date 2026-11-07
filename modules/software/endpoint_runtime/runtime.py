"""Own the existing endpoint Docker/Mosquitto software recipe and exact inventory."""

from ipaddress import IPv4Address
import re

from infrastructure.orchestration_schema import guest_login_name
from infrastructure.qemu.qemu import BaseRecipe
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime


_PLAYBOOK = "playbooks/resource_manager/endpoint_install.yml"


def preflight(experiment, plan, selection, actions):
    """Validate the exact endpoint subset and the single module-owned playbook action."""
    expected = tuple(
        vm.vm_id for vm in experiment.infrastructure.resources
        if vm.vm_id in selection.assigned_vm_ids and vm.tier == "endpoint"
    )
    if len(actions) != 1:
        raise ValueError("scoped software plan must include every selected module action")
    action = actions[0].action
    if (not expected or action.playbook != _PLAYBOOK or action.vm_ids != expected
        or action.extra_vars != {}):
        raise ValueError(f"{selection.id}: action must target its exact assigned guests")
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    if any(image.owner == f"software.module:{selection.id}" for image in phase.images):
        raise ValueError("endpoint runtime does not declare workload image obligations")


def base_recipe(_selection, _registry_authority):
    """Return the existing qualified endpoint base installer without new variables."""
    return BaseRecipe((
        "playbooks/resource_manager/endpoint_base_install.yml",
        "playbooks/infrastructure/common_base_install.yml",
    ), {})


def prepare(context):
    """Prepare only exact endpoint inventory fields without guest commands."""
    hosts, names = {}, set()
    for resource, guest in context.targets:
        hostname = guest.name.replace("_", "")
        if (resource.tier != "endpoint"
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", hostname)
            or hostname in names or str(IPv4Address(guest.ip)) != guest.ip):
            raise ValueError(f"invalid or duplicate endpoint identity for VM {guest.vm_id}")
        names.add(hostname)
        hosts[f"vm_{guest.vm_id}"] = {
            "ansible_host": guest.ip, "ansible_user": guest_login_name(guest.name),
            "ansible_ssh_private_key_file": str(context.ssh_key),
        }
    inventory = {"all": {"children": {"endpoints": {"hosts": hosts}}, "vars": {}}}

    def after_action(_index):
        return None

    return PreparedSoftware((inventory,), after_action)


RUNTIME = SoftwareRuntime("endpoint_runtime", preflight, base_recipe, prepare)
