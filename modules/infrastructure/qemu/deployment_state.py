"""Persist historical QEMU guest bindings after a successful deployment phase."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from ipaddress import IPv4Address
from pathlib import Path
import re
from uuid import UUID

from input.configuration.resolved_experiment import Phase, ResolvedExperiment
from input.configuration.resolved_lock import PreparedLock
from input.configuration.runtime_receipt import (
    canonical_json,
    read_json_object,
    write_private_receipt,
)
from input.configuration.validation_utils import is_int

_KIND = "ContinuumState"
_VERSION = 3
_PHASES = ("infrastructure", "software", "benchmark")


@dataclass(frozen=True)
class OwnerWorkspace:
    """Current admitted owner and workspace, supplied by the runtime."""

    owner_id: str
    login: str
    workspace: Path


@dataclass(frozen=True)
class GuestAllocation:
    """Expected VM identity from placement and address allocation."""

    vm_id: int
    owner_id: str
    name: str
    ip: str


@dataclass(frozen=True)
class GuestBinding:
    """Exact observed identity and disk sources for one canonical VM."""

    vm_id: int
    owner_id: str
    owner_login: str
    name: str
    uuid: str
    ip: str
    overlay_path: Path
    cloud_init_path: Path


@dataclass(frozen=True)
class DeploymentState:
    """Last successful phase and historical guest evidence for one deployment."""

    deployment_id: str
    phase_completed: Phase
    created_at: datetime
    resume_fingerprint: str
    guests: tuple[GuestBinding, ...]


def state_file_path(experiment: ResolvedExperiment) -> Path:
    """Return the existing state receipt location in the resolved controller base."""
    if experiment.provider.descriptor.name != "qemu":
        raise ValueError("deployment state requires the QEMU provider")
    return Path(experiment.provider.config["base_path"]) / ".continuum/state.json"


def _require_prepared(experiment: ResolvedExperiment, prepared: PreparedLock) -> None:
    if prepared.experiment is not experiment:
        raise ValueError("prepared lock must come from this resolved experiment")


def _require_uuid(value, label: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a canonical UUID")
    try:
        identity = UUID(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be a canonical UUID") from exc
    if not identity.int or str(identity) != value:
        raise ValueError(f"{label} must be a canonical UUID")


def _timestamp(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("state completion timestamp must include a timezone")
    return value.astimezone(timezone.utc)


def _owner_workspaces(owners: tuple[OwnerWorkspace, ...]) -> dict[str, OwnerWorkspace]:
    indexed = {}
    for owner in owners:
        if (
            not isinstance(owner.owner_id, str) or not owner.owner_id.strip()
            or not isinstance(owner.login, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", owner.login)
            or not isinstance(owner.workspace, Path) or owner.workspace.anchor != "/"
            or ".." in owner.workspace.parts or "\x00" in str(owner.workspace)
        ):
            raise ValueError(f"invalid admitted QEMU owner workspace {owner!r}")
        if owner.owner_id in indexed:
            raise ValueError(f"duplicate admitted QEMU owner {owner.owner_id!r}")
        indexed[owner.owner_id] = owner
    return indexed


def _validate_guest_records(guests: tuple[GuestBinding, ...]) -> None:
    if not isinstance(guests, tuple) or not all(
        isinstance(guest, GuestBinding) for guest in guests
    ):
        raise ValueError("state guests must be immutable guest bindings")
    ids = [guest.vm_id for guest in guests]
    if (
        not all(is_int(vm_id) and vm_id > 0 for vm_id in ids)
        or len(ids) != len(set(ids))
    ):
        raise ValueError("state VM IDs must be unique positive integers")

    recorded_owners = {}
    for guest in guests:
        if (
            not isinstance(guest.owner_id, str) or not guest.owner_id.strip()
            or not isinstance(guest.owner_login, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", guest.owner_login)
        ):
            raise ValueError(f"VM {guest.vm_id}: invalid recorded owner or login")
        if not isinstance(guest.name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", guest.name):
            raise ValueError(f"VM {guest.vm_id}: invalid QEMU domain name")
        _require_uuid(guest.uuid, f"VM {guest.vm_id} domain UUID")
        try:
            valid_ip = isinstance(guest.ip, str) and str(IPv4Address(guest.ip)) == guest.ip
        except ValueError:
            valid_ip = False
        if not valid_ip:
            raise ValueError(f"VM {guest.vm_id}: address must be canonical IPv4")
        overlay = guest.overlay_path
        if not isinstance(overlay, Path) or overlay.anchor != "/" or ".." in overlay.parts:
            raise ValueError(f"VM {guest.vm_id}: invalid recorded overlay path")
        images = overlay.parent
        if (
            images.name != "images" or images.parent.name != ".continuum"
            or "\x00" in str(images)
            or overlay != images / f"{guest.name}.qcow2"
            or guest.cloud_init_path != images / f"user_data_{guest.name}.img"
        ):
            raise ValueError(f"VM {guest.vm_id}: invalid recorded disk pair")
        owner = guest.owner_login, images
        if recorded_owners.setdefault(guest.owner_id, owner) != owner:
            raise ValueError(f"VM {guest.vm_id}: inconsistent recorded owner workspace")

    for key in ("name", "uuid", "ip"):
        if len({getattr(guest, key) for guest in guests}) != len(guests):
            raise ValueError(f"duplicate QEMU guest {key}")


def _validate_guests(
    guests: tuple[GuestBinding, ...],
    experiment: ResolvedExperiment,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
) -> None:
    _validate_guest_records(guests)
    known = _owner_workspaces(owners)
    expected_ids = {vm.vm_id for vm in experiment.infrastructure.resources}
    allocated = {}
    for allocation in allocations:
        vm_id = allocation.vm_id
        if not is_int(vm_id) or vm_id in allocated:
            raise ValueError("expected allocation must contain unique integer VM IDs")
        allocated[vm_id] = allocation
    if set(allocated) != expected_ids or {guest.vm_id for guest in guests} != expected_ids:
        raise ValueError("state and allocation VM IDs must match the resolved topology exactly")
    for guest in guests:
        expected = allocated[guest.vm_id]
        if expected != GuestAllocation(guest.vm_id, guest.owner_id, guest.name, guest.ip):
            raise ValueError(f"VM {guest.vm_id}: recorded identity does not match allocation")
        owner = known.get(guest.owner_id)
        if owner is None or guest.owner_login != owner.login:
            raise ValueError(f"VM {guest.vm_id}: recorded owner does not match an admitted owner")
        if guest.overlay_path.parent != owner.workspace / ".continuum/images":
            raise ValueError(f"VM {guest.vm_id}: disk pair does not match the admitted workspace")


def _validate_metadata(state: DeploymentState) -> None:
    if state.phase_completed not in _PHASES:
        raise ValueError(f"invalid state phase_completed {state.phase_completed!r}")
    if not isinstance(state.resume_fingerprint, str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", state.resume_fingerprint
    ):
        raise ValueError("state must carry a canonical resume fingerprint")
    _require_uuid(state.deployment_id, "deployment ID")
    _timestamp(state.created_at)


def _validate_state(
    state: DeploymentState,
    experiment: ResolvedExperiment,
    prepared: PreparedLock,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
) -> None:
    _require_prepared(experiment, prepared)
    if experiment.provider.descriptor.name != "qemu":
        raise ValueError("deployment state requires the QEMU provider")
    if state.resume_fingerprint != prepared.resume_fingerprint:
        raise ValueError("state resume fingerprint does not match the resolved deployment")
    _validate_metadata(state)
    _validate_guests(state.guests, experiment, owners, allocations)


def record_infrastructure(
    experiment: ResolvedExperiment,
    prepared: PreparedLock,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
    deployment_id: str,
    guests: tuple[GuestBinding, ...],
    now: datetime,
) -> DeploymentState:
    """Record verified infrastructure completion from the runtime's guest observations."""
    if "infrastructure" not in experiment.run.targets:
        raise ValueError("infrastructure phase is not selected")
    state = DeploymentState(
        deployment_id, "infrastructure", _timestamp(now), prepared.resume_fingerprint, guests
    )
    _validate_state(state, experiment, prepared, owners, allocations)
    return replace(state, guests=tuple(sorted(state.guests, key=lambda guest: guest.vm_id)))


def advance_state(
    state: DeploymentState,
    experiment: ResolvedExperiment,
    prepared: PreparedLock,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
    phase: Phase,
    now: datetime,
) -> DeploymentState:
    """Record a successfully completed next phase, preserving all guest evidence."""
    _validate_state(state, experiment, prepared, owners, allocations)
    _require_next(state.phase_completed, phase)
    if phase not in experiment.run.targets:
        raise ValueError(f"{phase!r} is not the next selected deployment phase")
    completed_at = _timestamp(now)
    if completed_at < state.created_at:
        raise ValueError("completion timestamp predates the previous phase")
    return replace(state, phase_completed=phase, created_at=completed_at)


def _require_next(previous: Phase, phase: Phase) -> None:
    index = _PHASES.index(previous) + 1
    if index >= len(_PHASES) or phase != _PHASES[index]:
        raise ValueError(f"{phase!r} is not the next deployment phase after {previous!r}")


def _guest_snapshot(guest: GuestBinding) -> dict:
    row = asdict(guest)
    row["overlay_path"] = str(guest.overlay_path)
    row["cloud_init_path"] = str(guest.cloud_init_path)
    return row


def state_bytes(state: DeploymentState) -> bytes:
    """Serialize a snapshot without changing the order of its guest bindings."""
    document = {
        "kind": _KIND,
        "schema_version": _VERSION,
        "deployment_id": state.deployment_id,
        "phase_completed": state.phase_completed,
        "created_at": _timestamp(state.created_at).isoformat(),
        "resume_fingerprint": state.resume_fingerprint,
        "guests": [_guest_snapshot(guest) for guest in state.guests],
    }
    return canonical_json(document) + b"\n"


def write_state(
    experiment: ResolvedExperiment,
    prepared: PreparedLock,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
    state: DeploymentState,
) -> Path:
    """Publish the next receipt while the caller holds the runtime account guard.

    A fresh deployment starts at infrastructure. Existing invalid state needs explicit
    recovery. Repeat and sweep transitions require separate qualification.
    """
    _validate_state(state, experiment, prepared, owners, allocations)
    if state.phase_completed not in experiment.run.targets:
        raise ValueError("completed state phase is not selected by the experiment")
    path = state_file_path(experiment)
    _validate_publication(path, state, experiment, prepared, owners, allocations)
    ordered = replace(state, guests=tuple(sorted(state.guests, key=lambda guest: guest.vm_id)))
    write_private_receipt(path, state_bytes(ordered), "state")
    return path


def _validate_publication(
    path: Path,
    state: DeploymentState,
    experiment: ResolvedExperiment,
    prepared: PreparedLock,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
) -> None:
    try:
        document = read_json_object(path, "deployment state")
    except FileNotFoundError:
        previous = None
    else:
        try:
            previous = _decode_state(document)
            _validate_metadata(previous)
            _validate_guest_records(previous.guests)
        except ValueError as exc:
            raise ValueError(f"{path}: invalid previous state: {exc}") from exc

    if previous is None or previous.deployment_id != state.deployment_id:
        if state.phase_completed != "infrastructure":
            raise ValueError("a fresh deployment must publish infrastructure first")
    else:
        _validate_state(previous, experiment, prepared, owners, allocations)
        _require_next(previous.phase_completed, state.phase_completed)
        by_id = lambda guest: guest.vm_id
        if sorted(previous.guests, key=by_id) != sorted(state.guests, key=by_id):
            raise ValueError("same-deployment publication cannot change guest bindings")
    if previous is not None and state.created_at < previous.created_at:
        raise ValueError("publication timestamp predates the previous state")


def _decode_guest(row) -> GuestBinding:
    if not isinstance(row, dict) or set(row) != {field.name for field in fields(GuestBinding)}:
        raise ValueError("invalid state guest fields")
    row = dict(row)
    for key in ("overlay_path", "cloud_init_path"):
        value = row[key]
        if not isinstance(value, str) or str(Path(value)) != value:
            raise ValueError(f"state guest {key} must be a canonical disk path")
        row[key] = Path(value)
    return GuestBinding(**row)


def _decode_state(document: dict) -> DeploymentState:
    version = document.get("schema_version")
    if not is_int(version) or version != _VERSION:
        raise ValueError(f"unsupported state schema_version; expected {_VERSION}")
    if document.get("kind") != _KIND:
        raise ValueError(f"state kind must be {_KIND}")
    keys = {field.name for field in fields(DeploymentState)} | {"kind", "schema_version"}
    if set(document) != keys or not isinstance(document["guests"], list):
        raise ValueError("invalid deployment state fields")
    try:
        created_at = datetime.fromisoformat(document["created_at"])
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid state completion timestamp") from exc
    return DeploymentState(
        document["deployment_id"],
        document["phase_completed"],
        _timestamp(created_at),
        document["resume_fingerprint"],
        tuple(_decode_guest(row) for row in document["guests"]),
    )


def load_resume_state(
    experiment: ResolvedExperiment,
    prepared: PreparedLock,
    owners: tuple[OwnerWorkspace, ...],
    allocations: tuple[GuestAllocation, ...],
) -> DeploymentState:
    """Read historical evidence for the immediate next phase before live checks.

    This receipt does not authorize retries of a completed or partially attempted phase.
    The caller checks runtime recovery or failure markers separately.
    """
    required = experiment.run.required_prior_phase
    if required is None:
        raise ValueError("the experiment does not select retained QEMU resume")
    _require_prepared(experiment, prepared)
    path = state_file_path(experiment)
    document = read_json_object(path, "deployment state")
    try:
        state = _decode_state(document)
        _validate_state(state, experiment, prepared, owners, allocations)
        if state.phase_completed != required:
            raise ValueError(
                f"state phase must be {required!r} for this resume leg, "
                f"found {state.phase_completed!r}"
            )
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return replace(state, guests=tuple(sorted(state.guests, key=lambda guest: guest.vm_id)))
