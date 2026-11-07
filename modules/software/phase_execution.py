"""Execute module-owned software actions on exact admitted QEMU guest identities."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from ipaddress import IPv4Address
from pathlib import Path
import re
import tempfile

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.infrastructure.qemu.python_bootstrap import PythonTarget, validate_installation
from modules.runtime_dispatch import (
    PreparedSoftware,
    SoftwareContext,
    SoftwareRuntime,
    load_software_runtimes,
    software_action_groups,
)


def _admit_guests(experiment, guests):
    if any(not isinstance(guest, GuestBinding) for guest in guests):
        raise ValueError("software requires exact admitted guest bindings")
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
    for guest in guests:
        if str(IPv4Address(guest.ip)) != guest.ip:
            raise ValueError(f"invalid admitted guest address for VM {guest.vm_id}")
    return resources, bindings


def _check_variables(variables, depth=0):
    if depth > 32:
        raise ValueError("software inventory variables exceed the supported nesting limit")
    if isinstance(variables, Mapping):
        for key, value in variables.items():
            if not isinstance(key, str) or key.startswith("ansible_"):
                raise ValueError("software inventory contains a reserved transport variable")
            _check_variables(value, depth + 1)
    elif isinstance(variables, (tuple, list)):
        for value in variables:
            _check_variables(value, depth + 1)


def _admit_inventory(inventory, action, bindings, ssh_key):
    """Validate the module's original nested static inventory before adding core fields."""
    if not isinstance(inventory, Mapping) or set(inventory) != {"all"}:
        raise ValueError("software inventory must contain exactly the static all group")
    expected = {
        f"vm_{vm_id}": {
            "ansible_host": bindings[vm_id].ip,
            "ansible_user": guest_login_name(bindings[vm_id].name),
            "ansible_ssh_private_key_file": str(ssh_key),
        } for vm_id in action.vm_ids
    }
    aliases = set()
    groups = {"all"}

    def group(node, depth=0):
        if (depth > 32 or not isinstance(node, Mapping)
            or not set(node) <= {"hosts", "children", "vars"}):
            raise ValueError("software inventory has an invalid nested group")
        variables = node.get("vars", {})
        if not isinstance(variables, Mapping):
            raise ValueError("software inventory group variables must be a mapping")
        _check_variables(variables)
        hosts = node.get("hosts", {})
        if not isinstance(hosts, Mapping):
            raise ValueError("software inventory hosts must be a mapping")
        for alias, fields in hosts.items():
            if alias in aliases or alias not in expected or fields != expected[alias]:
                raise ValueError("software inventory host differs from its exact admitted action")
            aliases.add(alias)
        children = node.get("children", {})
        if not isinstance(children, Mapping):
            raise ValueError("software inventory children must be a mapping")
        for name, child in children.items():
            if (not isinstance(name, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None
                or name in groups or name in expected):
                raise ValueError("software inventory has an invalid or duplicate group")
            groups.add(name)
            group(child, depth + 1)

    group(inventory["all"])
    if aliases != set(expected):
        raise ValueError("software inventory does not cover its exact action guests")


def _inventory_bytes(inventory, interpreters):
    """Copy an admitted original inventory and add the core interpreter per exact alias."""
    def snapshot(value):
        if isinstance(value, Mapping):
            return {key: snapshot(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [snapshot(item) for item in value]
        return value

    result = snapshot(inventory)

    def inject(group):
        for alias, fields in group.get("hosts", {}).items():
            fields["ansible_python_interpreter"] = interpreters[int(alias[3:])]
        for child in group.get("children", {}).values():
            inject(child)

    inject(result["all"])
    return canonical_json(result) + b"\n"


@contextmanager
def _software_scratch(invocation_dir):
    """Clean temporary inputs while keeping the original module failure primary."""
    temporary = tempfile.TemporaryDirectory(prefix="software-", dir=invocation_dir)
    try:
        yield Path(temporary.name)
    except BaseException as primary:
        try:
            temporary.cleanup()
        except BaseException as failure:
            primary.add_note(f"Software scratch cleanup failed at {temporary.name} with {failure!r}")
        raise
    else:
        temporary.cleanup()


def execute_software(
    experiment, plan, guests, runner, *, ssh_key, known_hosts, invocation_dir,
    python_installations, staged_images=(), forwards=None, flannel_source=None,
):
    """Prepare all selected owners before dispatching their original ordered scoped actions."""
    # One lifetime retains all module preparations and snapshots through every scoped action.
    # pylint: disable=too-many-locals
    if "software" not in plan.targets:
        raise ValueError("software phase is not selected by the resolved plan")
    if not all(Path(path).is_absolute() for path in (ssh_key, known_hosts, invocation_dir)):
        raise ValueError("scoped software requires absolute trust and invocation paths")
    scoped_ssh_options(known_hosts)
    groups = software_action_groups(experiment, plan)
    resources, bindings = _admit_guests(experiment, tuple(guests))
    selected = {vm_id for actions in groups.values() for entry in actions
                for vm_id in entry.action.vm_ids}
    if (
        not isinstance(python_installations, Mapping)
        or any(not is_int(vm_id) for vm_id in python_installations)
        or set(python_installations) != selected
    ):
        raise ValueError("guest Python installations must cover the exact software action VM IDs")
    interpreters = {
        vm_id: validate_installation(
            python_installations[vm_id],
            PythonTarget(bindings[vm_id].name, bindings[vm_id].ip,
                         guest_login_name(bindings[vm_id].name)),
        ) for vm_id in sorted(selected)
    }
    runtimes = load_software_runtimes(
        experiment, plan, repo_root=Path(__file__).resolve().parents[2],
    )
    if set(runtimes) != set(groups):
        raise ValueError("software runtimes differ from exact selected owners")
    if not groups:
        return
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    evidence_root = Path(invocation_dir) / "software"
    evidence_root.mkdir(mode=0o700)
    with _software_scratch(invocation_dir) as scratch:
        prepared = {}
        for index, module in enumerate(experiment.software):
            owner = ModuleIdentity(ModuleKind.SOFTWARE, module.id)
            runtime = runtimes[owner]
            if (not isinstance(runtime, SoftwareRuntime)
                or runtime.module_type != module.descriptor.name):
                raise ValueError(f"{module.id}: invalid selected software runtime")
            actions = groups[owner]
            vm_ids = sorted({vm_id for entry in actions for vm_id in entry.action.vm_ids})
            module_scratch = scratch / f"module-{index}"
            module_scratch.mkdir(mode=0o700)
            module_evidence = evidence_root / f"module-{index}"
            module_evidence.mkdir(mode=0o700)
            context = SoftwareContext(
                module, actions, tuple((resources[vm_id], bindings[vm_id]) for vm_id in vm_ids),
                runner, Path(ssh_key), Path(known_hosts), module_scratch, phase.images,
                tuple(staged_images), forwards, flannel_source, module_evidence,
            )
            prepared[owner] = runtime.prepare(context)
        # Every module's read-only preparation and every inventory admission precedes playbooks.
        for owner, result in prepared.items():
            if (not isinstance(result, PreparedSoftware)
                or len(result.inventories) != len(groups[owner])):
                raise ValueError("prepared software inventory/action cardinality differs")
            for inventory, entry in zip(result.inventories, groups[owner]):
                _admit_inventory(inventory, entry.action, bindings, ssh_key)
        snapshots = {
            owner: tuple(_inventory_bytes(inventory, interpreters)
                         for inventory in result.inventories)
            for owner, result in prepared.items()
        }
        indices = dict.fromkeys(groups, 0)
        for index, entry in enumerate(phase.actions):
            owner = entry.owner
            ordinal = indices[owner]
            path = scratch / f"action-{index}.json"
            write_private_receipt(path, snapshots[owner][ordinal], "Ansible inventory")
            aliases = tuple(f"vm_{vm_id}" for vm_id in entry.action.vm_ids)
            if forwards is not None:
                forwards.assert_live()
            runner.run_scoped_playbook(entry.action.playbook, path, aliases, known_hosts)
            prepared[owner].after_action(ordinal)
            indices[owner] += 1
