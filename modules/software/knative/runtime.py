"""Prepare immutable Knative installation inputs offline for a later runtime adapter.

Normal dispatch remains blocked. This module performs no installation, acquisition,
readiness query or Guest operation and deliberately exports no SoftwareRuntime.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
from ipaddress import IPv4Address
import re
from uuid import UUID

from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import ImageDeclaration, verified_image_ref
from input.configuration.resolved_experiment import ModuleIdentity
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import SoftwareContext
from modules.software.knative.descriptor import validate_binding
from modules.software.knative import runtime_assets as assets
from resource_manager.owned_plan import OwnedAction, PlaybookAction

_PLAYBOOK = "modules/software/knative/install.yml"
_NODE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class KnativeInstallation:
    """Prepared bytes and admitted identities. Runtime qualification remains separate."""

    manifests: tuple
    inventory: tuple
    sources: tuple
    images: tuple
    guests: tuple[GuestBinding, ...]
    controller_vm_ids: tuple[int, ...]
    worker_vm_ids: tuple[int, ...]
    registry_identity: tuple


def _selection(context, experiment):
    candidates = tuple(module for module in experiment.software
                       if module.id == context.selection.id)
    if (len(candidates) != 1 or candidates[0] != context.selection
        or context.selection.descriptor.name != "knative"
        or context.selection.descriptor.kind != ModuleKind.SOFTWARE):
        raise ValueError("Knative preparation requires the canonical selected owner")
    selection, = candidates
    validate_binding(experiment, selection)
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    controllers, workers = assets.resource_groups(selection, resources)
    owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
    if len(context.actions) != 1:
        raise ValueError("Knative preparation requires one controller-only owned action")
    entry, = context.actions
    if (not isinstance(entry, OwnedAction) or entry.owner != owner
        or entry.owner_type != "knative" or not isinstance(entry.action, PlaybookAction)
        or entry.action.playbook != _PLAYBOOK or entry.action.vm_ids != controllers
        or entry.action.extra_vars):
        raise ValueError("Knative preparation requires its exact controller-only action")
    return selection, resources, controllers, workers


def _guests(context, resources, controllers):
    forwards = context.forwards
    if not isinstance(forwards, RegistryForwards):
        raise ValueError("Knative requires typed active registry forwards")
    registry = forwards.registry
    if (not isinstance(registry, OwnedRegistry) or registry.listener_nonce is None
        or registry.loopback != registry.guest_authority):
        raise ValueError("Knative requires its owned forwarded loopback registry")
    if any(not isinstance(guest, GuestBinding) for guest in forwards.guests):
        raise ValueError("Knative requires typed admitted forwarded guests")
    forwarded = {guest.vm_id: guest for guest in forwards.guests}
    ids = tuple(sorted(vm.vm_id for vm in resources))
    if len(forwarded) != len(forwards.guests) or not set(ids) <= set(forwarded):
        raise ValueError("Knative forwards do not cover the complete selected provider")
    expected = tuple((vm, forwarded[vm.vm_id]) for vm in resources if vm.vm_id in controllers)
    if context.targets != expected:
        raise ValueError("Knative controller action differs from its admitted forward binding")
    guests = tuple(forwarded[vm_id] for vm_id in ids)
    names, addresses, uuids = set(), set(), set()
    for guest in guests:
        name = guest.name.replace("_", "")
        if (_NODE.fullmatch(name) is None or str(IPv4Address(guest.ip)) != guest.ip
            or str(UUID(guest.uuid)) != guest.uuid or name in names
            or guest.ip in addresses or guest.uuid in uuids):
            raise ValueError("Knative guest names, addresses or UUIDs are ambiguous")
        names.add(name)
        addresses.add(guest.ip)
        uuids.add(guest.uuid)
    forwards.assert_live()
    return guests, registry


def _images(context, selection, resources, registry):
    owner = "software.module:" + selection.id
    if any(not isinstance(image, ImageDeclaration) for image in context.images):
        raise ValueError("Invalid phase image declaration")
    selected = tuple(image for image in context.images if image.owner == owner)
    expected = assets.image_declarations(selection, owner, resources, context.actions)
    if (len(selected) != len(expected)
        or sorted(selected, key=lambda image: image.role) != list(expected)):
        raise ValueError("Knative requires its exact seven declared image obligations")
    aliases = {image.local_name: image for image in selected}
    staged = {}
    for image in context.staged_images:
        if not isinstance(image, StagedImage):
            raise ValueError("Invalid phase staged image")
        claims = tuple(role for binding_owner, role in image.bindings if binding_owner == owner)
        if not claims and image.local_name not in aliases:
            continue
        declaration = aliases.get(image.local_name)
        if (declaration is None or claims != (declaration.role,)
            or image.local_name in staged
            or image.identity.platform != declaration.platform
            or image.identity.manifest_digest != declaration.source_manifest_digest
            or image.identity.config_digest != declaration.expected_config_digest):
            raise ValueError("Unverified or impersonated Knative staged image binding")
        staged[image.local_name] = image
    if set(staged) != set(aliases):
        raise ValueError("Knative staged images do not cover every declared role")
    verified = {alias: image.immutable_ref for alias, image in staged.items()}
    images = tuple((declaration.role, verified_image_ref(
        selected, verified, registry.loopback, owner, declaration.role),
        declaration.expected_config_digest, declaration.target_vm_ids)
        for declaration in expected)
    return images


def prepare_installation(context, *, experiment, source_files):
    """Bind exact source bytes to admitted owner, provider, guests and staged images.

    The caller supplies the same resolved experiment and verified source members.
    Current action targets contain only the controller. Phase image inputs and the
    live forwarding set may also contain legitimate other owners and participants.
    """
    if not isinstance(context, SoftwareContext):
        raise ValueError("Knative preparation requires a software context")
    if not isinstance(source_files, Mapping) or set(source_files) != set(assets.SOURCE["files"]):
        raise ValueError("Knative requires its exact source member set")
    source_files = {name: source_files[name] for name in sorted(assets.SOURCE["files"])}
    selection, resources, controllers, workers = _selection(context, experiment)
    guests, registry = _guests(context, resources, controllers)
    images = _images(context, selection, resources, registry)
    placement = {
        "controllers": tuple(guest.name.replace("_", "") for guest in guests
                             if guest.vm_id in controllers),
        "workers": tuple(guest.name.replace("_", "") for guest in guests
                         if guest.vm_id in workers),
    }
    placement["platform_nodes"] = placement["controllers"]
    rendered, inventory = assets.render_manifests(
        source_files, {role: ref for role, ref, _config, _targets in images}, placement,
        selection.config["image_pins"],
    )
    sources = tuple((name, len(raw), hashlib.sha256(raw).hexdigest())
                    for name, raw in sorted(source_files.items()))
    context.forwards.assert_live()
    return KnativeInstallation(tuple(sorted(rendered.items())), inventory, sources, images,
        guests, controllers, workers, (registry.loopback, registry.guest_authority,
                                      registry.daemon_id, registry.listener_nonce))
