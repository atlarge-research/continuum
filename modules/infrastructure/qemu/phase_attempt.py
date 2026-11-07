"""Single-use phase attempt receipts, published only under the runtime UID guard.

These receipts are historical evidence, never live admission or retry authority.
The started marker remains immutable, including when completion syncing fails.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timezone
import hashlib
import os
from pathlib import Path
import stat
from uuid import uuid4

from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from input.configuration.resolved_lock import PreparedLock
from modules.infrastructure.qemu.deployment_state import DeploymentState


@dataclass(frozen=True)
class PhaseAttempt:
    """Exact predecessor and intended software transition for a held deployment."""

    path: Path
    serialized: bytes
    deployment_id: str
    phase: str
    resume_fingerprint: str
    predecessor: DeploymentState
    prepared: PreparedLock


def _private_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or info.st_size > 16 * 1024 * 1024
        ):
            raise ValueError(f"attempt requires an owner-private regular receipt: {path}")
        return stream.read(16 * 1024 * 1024 + 1)


def _sha(contents: bytes) -> str:
    return "sha256:" + hashlib.sha256(contents).hexdigest()


def _state_bytes(state) -> bytes:
    document = asdict(state)
    document.update(kind="ContinuumState", schema_version=3)
    document["created_at"] = state.created_at.astimezone(timezone.utc).isoformat()
    document["guests"] = [
        {**asdict(guest), "overlay_path": str(guest.overlay_path),
         "cloud_init_path": str(guest.cloud_init_path)}
        for guest in state.guests
    ]
    return canonical_json(document) + b"\n"


def begin_attempt(experiment, prepared, state, directory: Path) -> PhaseAttempt:
    """Preserve predecessors then durably start, before any resumed guest effects.

    The caller holds retained admission. This first slice refuses every existing
    attempt, completed or incomplete; it grants no repeat or recovery authority.
    Same source revision remains an operator precondition, not a hash claim.
    """
    if prepared.experiment is not experiment:
        raise ValueError("attempt requires this experiment's prepared lock")
    phase = {("software",): "software", ("benchmark",): "benchmark"}.get(
        experiment.run.targets,
    )
    predecessor = {"software": "infrastructure", "benchmark": "software"}.get(phase)
    if (
        phase is None or experiment.run.required_prior_phase != predecessor
        or state.phase_completed != predecessor
        or state.resume_fingerprint != prepared.resume_fingerprint
    ):
        raise ValueError("attempt requires an exact infrastructure/software next-phase transition")
    root = Path(experiment.provider.config["base_path"]) / ".continuum"
    stem = "phase_attempt" if phase == "software" else "benchmark_attempt"
    path = root / (stem + ".json")
    if os.path.lexists(path) or os.path.lexists(root / (stem + "_completed.json")):
        raise ValueError("existing phase attempt requires separate recovery or reuse authority")
    lock = _private_bytes(root / "experiment_lock.json")
    state_raw = _private_bytes(root / "state.json")
    if state_raw != _state_bytes(state):
        raise ValueError("attempt predecessor state changed since retained admission")
    write_private_receipt(directory / "predecessor_lock.json", lock, "predecessor lock")
    write_private_receipt(directory / "predecessor_state.json", state_raw, "predecessor state")
    if lock != _private_bytes(root / "experiment_lock.json") or state_raw != _private_bytes(
        root / "state.json"
    ):
        raise ValueError("attempt predecessor changed while preserving evidence")
    raw = canonical_json({
        "kind": "ContinuumPhaseAttempt", "schema_version": 1, "status": "started",
        "attempt_id": str(uuid4()), "deployment_id": state.deployment_id,
        "phase": phase, "resume_fingerprint": prepared.resume_fingerprint,
        "predecessor_lock_sha256": _sha(lock), "predecessor_state_sha256": _sha(state_raw),
        "intended_lock_sha256": _sha(prepared.serialized),
        "same_source_revision": "operator-precondition",
    }) + b"\n"
    write_private_receipt(path, raw, "started phase attempt")
    return PhaseAttempt(path, raw, state.deployment_id, phase,
                        prepared.resume_fingerprint, state, prepared)


def complete_attempt(attempt: PhaseAttempt, prepared, state) -> Path:
    """Publish completion after inner cleanup and final guarded identity checks.

    A completion durability error leaves the immutable started marker intact.
    Neither receipt authorizes another execution of this phase.
    """
    if (
        prepared is not attempt.prepared
        or attempt.phase not in {"software", "benchmark"}
        or state.phase_completed != attempt.phase or state.deployment_id != attempt.deployment_id
        or state.resume_fingerprint != attempt.resume_fingerprint
        or prepared.resume_fingerprint != attempt.resume_fingerprint
        or state.guests != attempt.predecessor.guests
        or state.created_at < attempt.predecessor.created_at
    ):
        raise ValueError("attempt completion requires the matching successful software/benchmark state")
    root = attempt.path.parent
    if _private_bytes(attempt.path) != attempt.serialized:
        raise ValueError("started phase attempt changed")
    lock = _private_bytes(root / "experiment_lock.json")
    state_raw = _private_bytes(root / "state.json")
    if lock != prepared.serialized or state_raw != _state_bytes(state):
        raise ValueError("attempt completion lock or state changed")
    path = root / ("phase_attempt_completed.json" if attempt.phase == "software"
                   else "benchmark_attempt_completed.json")
    if os.path.lexists(path):
        raise ValueError("phase attempt already has a completion receipt")
    write_private_receipt(path, canonical_json({
        "kind": "ContinuumPhaseAttemptCompletion", "schema_version": 1,
        "status": "completed", "started_sha256": _sha(attempt.serialized),
        "deployment_id": attempt.deployment_id, "phase": attempt.phase,
        "resume_fingerprint": attempt.resume_fingerprint,
        "lock_sha256": _sha(lock), "state_sha256": _sha(state_raw),
    }) + b"\n", "completed phase attempt")
    return path
