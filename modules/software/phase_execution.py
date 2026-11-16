"""Execute module-owned software actions on exact admitted QEMU guest identities."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from ipaddress import IPv4Address
from pathlib import Path
import hashlib
import os
import re
import selectors
import shlex
import subprocess
import tempfile
import time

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
    RetainedSoftwareEvidence,
    load_software_runtimes,
    software_action_groups,
)


def retained_query(context, guest, arguments, *, timeout=30, stderr_policy=None):
    """Capture one module-owned query with finite raw streams and exact SSH scope."""
    assigned = getattr(context, "assigned_guests", ()) or tuple(
        binding for _resource, binding in context.targets
    )
    if guest not in assigned:
        raise ValueError("retained query is outside the exact software assignment")
    if not 0 < timeout <= 120 or not arguments or any(
        not isinstance(arg, str) or "\0" in arg for arg in arguments
    ):
        raise ValueError("invalid retained query budget or argv")
    argv = ["/usr/bin/ssh", *scoped_ssh_options(context.known_hosts), "-i", str(context.ssh_key),
            "--", f"{guest_login_name(guest.name)}@{guest.ip}", shlex.join(arguments)]
    ordinal = len(tuple(context.evidence_root.glob("query-*.json")))
    prefix = f"query-{ordinal}"
    outputs = [bytearray(), bytearray()]
    limit, partial, failure, child = 2 * 1024 * 1024, False, None, None
    started = time.monotonic()
    try:
        child = subprocess.Popen(  # pylint: disable=consider-using-with
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env={}, close_fds=True,
        )
        with selectors.DefaultSelector() as selector:
            for index, stream in enumerate((child.stdout, child.stderr)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, index)
            while selector.get_map():
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError("retained software query timed out")
                for key, _events in selector.select(min(.1, remaining)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    room = limit - len(outputs[key.data])
                    outputs[key.data].extend(chunk[:room])
                    if len(chunk) > room:
                        partial = True
                        raise ValueError("retained software query output exceeded its bound")
            child.wait(timeout=max(.001, timeout - (time.monotonic() - started)))
    except BaseException as exc:
        failure = exc
    finally:
        if child is not None:
            try:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)
            except BaseException as cleanup_failure:
                if failure is None:
                    failure = cleanup_failure
                else:
                    failure.add_note(f"Retained query child cleanup failed: {cleanup_failure!r}")
            finally:
                child.stdout.close()
                child.stderr.close()
    try:
        for name, raw in zip(("stdout", "stderr"), outputs):
            write_private_receipt(context.evidence_root / f"{prefix}.{name}", bytes(raw),
                                  "retained query stream")
        write_private_receipt(context.evidence_root / f"{prefix}.json", canonical_json({
            "argv": argv, "returncode": child.returncode if child is not None else None,
            "partial": partial or failure is not None,
            "failure": type(failure).__name__ if failure else None,
            "start_monotonic": started, "end_monotonic": time.monotonic(),
            "captured_sha256": [hashlib.sha256(raw).hexdigest() for raw in outputs],
        }) + b"\n", "retained query")
    except BaseException as evidence_failure:
        if failure is None:
            raise
        failure.add_note(f"Retained query evidence failed: {evidence_failure!r}")
    if failure is not None:
        raise failure
    if child.returncode != 0 or (outputs[1] and not (
        stderr_policy is not None and stderr_policy(bytes(outputs[1])) is True
    )):
        raise ValueError(f"VM {guest.vm_id}: retained software query failed")
    return bytes(outputs[0]).decode("utf-8").splitlines()


def retained_runtimes(experiment, plan, *, repo_root):
    """Admit every selected verifier before any retained software query."""
    runtimes = load_software_runtimes(experiment, plan, repo_root=repo_root)
    for owner, runtime in runtimes.items():
        if runtime.verify_retained is None:
            raise ValueError(f"{owner.id}: retained software verification is unsupported")
    return runtimes


def verify_retained_software(experiment, plan, guests, runner, *, ssh_key, known_hosts,
                             invocation_dir, prior_evidence, runtimes, flannel_source=None):
    """Verify installed owners without their preparation, playbooks, pulls or forwards."""
    if not isinstance(prior_evidence, RetainedSoftwareEvidence):
        raise ValueError("retained software requires typed predecessor evidence")
    groups = software_action_groups(experiment, plan)
    if set(groups) != set(runtimes) or any(r.verify_retained is None for r in runtimes.values()):
        raise ValueError("retained software verifiers do not cover the selected owners")
    resources, bindings = _admit_guests(experiment, tuple(guests))
    if tuple(sorted(guests, key=lambda guest: guest.vm_id)) != prior_evidence.state.guests:
        raise ValueError("retained software predecessor guests differ")
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    root = Path(invocation_dir) / "software"
    root.mkdir(mode=0o700)
    with _software_scratch(invocation_dir) as scratch:
        for index, selection in enumerate(experiment.software):
            owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
            module_scratch, evidence = scratch / f"module-{index}", root / f"module-{index}"
            module_scratch.mkdir(mode=0o700)
            evidence.mkdir(mode=0o700)
            ids = sorted({vm_id for entry in groups[owner] for vm_id in entry.action.vm_ids})
            context = SoftwareContext(
                selection, groups[owner], tuple((resources[i], bindings[i]) for i in ids),
                runner, Path(ssh_key), Path(known_hosts), module_scratch, phase.images,
                (), None, flannel_source, evidence,
                tuple(bindings[vm_id] for vm_id in selection.assigned_vm_ids),
            )
            if runtimes[owner].verify_retained(context, prior_evidence) is not None:
                raise ValueError(f"{selection.id}: retained verification must return None")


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
                         guest_login_name(bindings[vm_id].name),
                         experiment.provider.config.get("guest_release", "20.04")),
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
                tuple(bindings[vm_id] for vm_id in module.assigned_vm_ids),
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
