"""Own the existing endpoint Docker/Mosquitto software recipe and exact inventory."""

from ipaddress import IPv4Address
import json
import re

from infrastructure.orchestration_schema import guest_login_name
from infrastructure.qemu.qemu import BaseRecipe
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.software.phase_execution import retained_query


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
    inventory = {"all": {"children": {"endpoints": {"hosts": hosts}}, "vars": {
        "rm_docker_setup_username": "{{ ansible_user }}",
        "rm_endpoint_runtime_username": "{{ ansible_user }}",
    }}}

    def after_action(_index):
        return None

    return PreparedSoftware((inventory,), after_action)


_DOCKER_INFO = r'''
import json,os,subprocess,tempfile
with tempfile.TemporaryDirectory(prefix="continuum-docker-check-") as private:
    os.chmod(private,0o700)
    result=subprocess.run(["/usr/bin/docker","--host=unix:///var/run/docker.sock",
        "--config",private,"info","--format","{{json .}}"],
        env={"PATH":"/usr/bin:/bin","HOME":private,"DOCKER_CONFIG":private},
        timeout=15,check=False)
    raise SystemExit(result.returncode)
'''


def verify_retained(context, prior_evidence):
    """Check the endpoint's installed service contract without repairing it."""
    release = prior_evidence.prior.experiment.provider.config.get("guest_release", "20.04")
    expected_mosquitto = "2.0.11-1ubuntu1.2" if release == "22.04" else "1.6.9-1"
    for resource, guest in context.targets:
        if resource.tier != "endpoint":
            raise ValueError("retained endpoint verification requires assigned endpoints")
        for service in ("docker", "mosquitto"):
            for verb, expected in (("is-active", "active"), ("is-enabled", "enabled")):
                if retained_query(context, guest, ("systemctl", verb, service),
                                  timeout=10) != [expected]:
                    raise ValueError(f"VM {guest.vm_id}: retained {service} service differs")
        version = retained_query(context, guest, (
            "dpkg-query", "--show", "--showformat=${Version}", "mosquitto",
        ), timeout=10)
        if version != [expected_mosquitto]:
            raise ValueError(f"VM {guest.vm_id}: retained Mosquitto package differs")
        info = json.loads("\n".join(retained_query(
            context, guest, ("/usr/bin/python3", "-I", "-B", "-c", _DOCKER_INFO), timeout=20,
        )))
        if (not isinstance(info.get("ID"), str) or not info["ID"]
            or info.get("OSType") != "linux" or info.get("Architecture") not in {"x86_64", "amd64"}
            or info.get("Name") != guest.name.replace("_", "")):
            raise ValueError(f"VM {guest.vm_id}: retained Docker daemon identity differs")


RUNTIME = SoftwareRuntime("endpoint_runtime", preflight, base_recipe, prepare, verify_retained)
